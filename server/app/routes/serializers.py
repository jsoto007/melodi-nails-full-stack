"""JSON shapes returned by the API."""

from sqlalchemy.orm import joinedload

from ..models import AppointmentAsset, ClientAccount, ClientDocument, TattooAppointment
from .base import _payment_currency, load_json_setting, upsert_json_setting
from .catalog import (
    _serialize_session_option_snapshot,
    _session_options_label,
    _session_options_total_duration,
    _session_options_total_price,
    calculate_session_price_cents,
    load_booking_fee_percent,
    load_hourly_rate_cents,
)
from .media import _normalize_private_upload_url, decrypt_identity_value


def serialize_admin(admin):
    if not admin:
        return None
    return {
        "id": admin.id,
        "name": admin.name,
        "email": admin.email,
        "last_login_at": admin.last_login_at.isoformat() if admin.last_login_at else None,
    }


def serialize_admin_contact(admin):
    """What customers may see about the staff member handling their booking."""
    if not admin:
        return None
    return {"id": admin.id, "name": admin.name, "email": admin.email}


def serialize_category(category):
    return {
        "id": category.id,
        "name": category.name,
        "description": category.description,
        "is_active": category.is_active,
        "created_at": category.created_at.isoformat() if category.created_at else None,
        "updated_at": category.updated_at.isoformat() if category.updated_at else None,
    }


def serialize_public_gallery_item(item):
    return {key: value for key, value in serialize_gallery_item(item).items() if key != "uploaded_by"}


def serialize_gallery_item(item):
    return {
        "id": item.id,
        "image_url": item.image_url,
        "alt": item.alt,
        "caption": item.caption,
        "is_published": item.is_published,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "category": serialize_category(item.category) if item.category else None,
        "uploaded_by": serialize_admin(item.uploaded_by) if item.uploaded_by else None,
    }


def serialize_notification(notification):
    return {
        "id": notification.id,
        "title": notification.title,
        "body": notification.body,
        "category": notification.category,
        "is_read": notification.is_read,
        "created_at": notification.created_at.isoformat() if notification.created_at else None,
    }


DEFAULT_PREFERENCES = {
    "email_reminders": True,
    "sms_reminders": False,
    "aftercare_emails": True,
}


def _client_preferences_key(user_id: int) -> str:
    return f"client_preferences:{user_id}"


def _load_client_preferences(user: ClientAccount) -> dict:
    if not user:
        return DEFAULT_PREFERENCES.copy()
    stored = load_json_setting(_client_preferences_key(user.id), {})
    return {
        key: bool(stored.get(key, DEFAULT_PREFERENCES.get(key, False)))
        for key in DEFAULT_PREFERENCES.keys()
    }


def _save_client_preferences(user: ClientAccount, updates: dict) -> dict:
    if not user:
        return DEFAULT_PREFERENCES.copy()
    key = _client_preferences_key(user.id)
    current = _load_client_preferences(user)
    merged = {**current, **{k: bool(v) for k, v in updates.items() if k in DEFAULT_PREFERENCES}}
    upsert_json_setting(
        key,
        merged,
        description=f"Client preferences for user {user.id}",
    )
    return merged


def serialize_activity(log):
    return {
        "id": log.id,
        "action": log.action,
        "details": log.details,
        "ip_address": log.ip_address,
        "created_at": log.created_at.isoformat() if log.created_at else None,
        "admin": serialize_admin(log.admin),
    }


def serialize_setting(setting):
    return {
        "id": setting.id,
        "key": setting.key,
        "value": setting.value,
        "description": setting.description,
        "is_editable": setting.is_editable,
        "updated_at": setting.updated_at.isoformat() if setting.updated_at else None,
    }


def serialize_session_option(option):
    if not option:
        return None
    return {
        "id": option.id,
        "name": option.name,
        "tagline": option.tagline,
        "description": option.description,
        "category": option.category,
        "duration_minutes": option.duration_minutes,
        "price_cents": option.price_cents,
        "is_active": bool(option.is_active),
        "created_at": option.created_at.isoformat() if option.created_at else None,
        "updated_at": option.updated_at.isoformat() if option.updated_at else None,
    }


def _serialize_asset_file_url(asset: AppointmentAsset):
    raw_url = decrypt_identity_value(asset.file_url) if asset.kind in {"id_front", "id_back"} else asset.file_url
    owner_id = asset.uploaded_by_client_id or (asset.appointment.client_id if asset.appointment else None)
    if owner_id:
        url = _normalize_private_upload_url(raw_url)
        if url and not url.startswith("data:"):
            return f"{url}?asset={asset.id}"
        return url
    return raw_url


def serialize_appointment(appointment, *, include_assets=True, for_admin=False):
    """Hides what the studio marked private unless ``for_admin`` is set."""
    admin_json = serialize_admin if for_admin else serialize_admin_contact
    client = appointment.client
    assigned_admin = appointment.assigned_admin
    session_option_data = serialize_session_option(appointment.session_option) if appointment.session_option else None
    session_option_items = list(getattr(appointment, "session_option_items", None) or [])
    session_option_snapshots = [
        _serialize_session_option_snapshot(item)
        for item in session_option_items
    ]
    session_option_snapshots = [item for item in session_option_snapshots if item]
    if not session_option_snapshots and session_option_data:
        session_option_snapshots = [session_option_data]
    service_name = _session_options_label(session_option_items, fallback=session_option_data["name"] if session_option_data else None)
    pricing_duration_minutes = (
        _session_options_total_duration(session_option_items)
        if session_option_items
        else (
            appointment.session_option.duration_minutes
            if appointment.session_option
            else (appointment.suggested_duration_minutes or appointment.duration_minutes)
        )
    )
    session_price_cents = (
        _session_options_total_price(session_option_items)
        if session_option_items
        else (
            appointment.session_option.price_cents
            if appointment.session_option
            else calculate_session_price_cents(pricing_duration_minutes)
        )
    )
    # None, not []: the caller did not ask, which is different from there being none.
    assets = None
    if include_assets:
        assets = [
            {
                "id": asset.id,
                "kind": asset.kind,
                "file_url": _serialize_asset_file_url(asset),
                "note_text": asset.note_text,
                "is_visible_to_client": asset.is_visible_to_client,
                "created_at": asset.created_at.isoformat() if asset.created_at else None,
                "uploaded_by_admin": admin_json(asset.admin_uploader),
                "uploaded_by_client": {
                    "id": asset.client_uploader.id,
                    "display_name": asset.client_uploader.display_name,
                    "email": asset.client_uploader.email,
                }
                if asset.client_uploader
                else None,
            }
            for asset in appointment.assets
            if for_admin or asset.is_visible_to_client or asset.uploaded_by_client_id
        ]
    return {
        "id": appointment.id,
        "reference_code": appointment.reference_code,
        "status": appointment.status,
        "created_at": appointment.created_at.isoformat() if appointment.created_at else None,
        "updated_at": appointment.updated_at.isoformat() if appointment.updated_at else None,
        "scheduled_start": appointment.scheduled_start.isoformat() if appointment.scheduled_start else None,
        "scheduled_end": appointment.scheduled_end.isoformat() if appointment.scheduled_end else None,
        "duration_minutes": appointment.duration_minutes,
        "suggested_duration_minutes": appointment.suggested_duration_minutes,
        "client_description": appointment.client_description,
        "contact_name": appointment.contact_name,
        "contact_email": appointment.contact_email,
        "contact_phone": appointment.contact_phone,
        "tattoo_placement": appointment.tattoo_placement,
        "tattoo_size": appointment.tattoo_size,
        "placement_notes": appointment.placement_notes,
        "terms_agreed_at": appointment.terms_agreed_at.isoformat() if appointment.terms_agreed_at else None,
        "contact": {
            "name": appointment.display_contact_name,
            "email": appointment.display_contact_email,
            "phone": appointment.display_contact_phone,
        },
        "tattoo": {
            "placement": appointment.tattoo_placement,
            "size": appointment.tattoo_size,
            "notes": appointment.placement_notes,
        },
        "service": {
            "name": service_name,
            "notes": appointment.client_description,
        },
        "product": session_option_data,
        "session_option": session_option_data,
        "session_options": session_option_snapshots,
        "session_price_cents": session_price_cents,
        "client": {
            "id": client.id,
            "display_name": client.display_name,
            "email": client.email,
            "phone": client.phone,
            "is_guest": client.is_guest,
            "role": client.role,
        }
        if client
        else {
            "display_name": appointment.guest_name,
            "email": appointment.guest_email,
            "phone": appointment.guest_phone,
            "is_guest": True,
        },
        "assigned_admin": admin_json(assigned_admin),
        "assets": assets,
        "pricing": {
            "hourly_rate_cents": load_hourly_rate_cents(),
            "total_cents": session_price_cents,
            "currency": _payment_currency(),
            "booking_fee_percent": load_booking_fee_percent(),
        },
        "has_identity_documents": appointment.has_identity_documents(),
        "payments": [
            {
                "id": payment.id,
                "provider": payment.provider,
                "status": payment.status,
                "amount_cents": payment.amount_cents,
                "currency": payment.currency,
                "receipt_url": payment.receipt_url,
                "note": payment.note,
                "created_at": payment.created_at.isoformat() if payment.created_at else None,
            }
            for payment in appointment.payments
        ],
    }


def serialize_user_profile(user: ClientAccount):
    return {
        "id": user.id,
        "display_name": user.display_name,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role,
        "email_verified": bool(user.email_verified_at),
        "email_verified_at": user.email_verified_at.isoformat() if user.email_verified_at else None,
        "has_identity_documents": user.has_identity_documents() if hasattr(user, "has_identity_documents") else False,
        "last_password_change_at": user.last_password_change_at.isoformat() if user.last_password_change_at else None,
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "preferences": _load_client_preferences(user),
    }


def serialize_client_document(document: ClientDocument):
    file_url = _normalize_private_upload_url(document.file_url)
    return {
        "id": f"document-{document.id}",
        "kind": document.kind,
        "title": document.title or document.kind.replace("_", " ").title(),
        "notes": document.notes,
        "file_url": file_url,
        "created_at": document.created_at.isoformat() if document.created_at else None,
        "source": "you",
    }


def serialize_visible_asset(asset: AppointmentAsset):
    appointment_ref = asset.appointment.reference_code or f"#{asset.appointment.id}" if asset.appointment else None
    file_url = _serialize_asset_file_url(asset)
    return {
        "id": f"asset-{asset.id}",
        "kind": asset.kind,
        "title": asset.note_text or asset.kind.replace("_", " ").title(),
        "file_url": file_url,
        "notes": asset.note_text,
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
        "source": "studio",
        "appointment_reference": appointment_ref,
        "uploaded_by_admin": serialize_admin_contact(asset.admin_uploader),
    }


def _documents_for_user(user: ClientAccount):
    client_documents = user.documents.order_by(ClientDocument.created_at.desc()).all()
    shared_assets = (
        AppointmentAsset.query.options(
            joinedload(AppointmentAsset.admin_uploader),
            joinedload(AppointmentAsset.appointment),
        )
        .join(TattooAppointment)
        .filter(
            TattooAppointment.client_id == user.id,
            AppointmentAsset.is_visible_to_client.is_(True),
            AppointmentAsset.file_url.isnot(None),
        )
        .order_by(AppointmentAsset.created_at.desc())
        .all()
    )
    return (
        [serialize_client_document(doc) for doc in client_documents],
        [serialize_visible_asset(asset) for asset in shared_assets],
    )
