"""Admin appointments and their assets."""

from datetime import date, datetime, time, timedelta

import stripe
from flask import current_app, g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from ..config import db
from ..emails import send_appointment_status_update_email
from ..models import AdminAccount, AppointmentAsset, BookingDraft, ClientAccount, TattooAppointment, UserNotification
from ..status_helpers import format_status_label
from .base import _parse_pagination, admin_required, api_bp, log_admin_activity, parse_bool
from .checkout import (
    SLOT_CHECK_FAILED_MESSAGE,
    StripePaymentError,
    _close_lapsed_checkouts,
    generate_reference_code,
)
from .media import _normalize_private_upload_url
from .scheduling import (
    DEFAULT_SLOT_INTERVAL_MINUTES,
    INDEX_TO_DAY,
    MINIMUM_APPOINTMENT_DURATION_MINUTES,
    _admin_slot_unavailable_message,
    _format_status_schedule_label,
    _lock_booking_day,
    _minimum_duration_for_weekday,
    build_available_slots,
    calculate_suggested_duration_minutes,
    fetch_working_hours_map,
    parse_iso_datetime,
)
from .serializers import _serialize_asset_file_url, serialize_admin, serialize_appointment


# A month view shows six weeks.
MAX_CALENDAR_DAYS = 62


def _lapsed_checkout_problem(start, duration_minutes):
    """Close checkouts that ran out on this time; an error response when it cannot be given away."""
    try:
        with db.session.no_autoflush:
            slot_free = _close_lapsed_checkouts(start, duration_minutes)
    except (stripe.error.StripeError, StripePaymentError):
        db.session.rollback()
        current_app.logger.exception("Unable to close an earlier checkout for this time.")
        return jsonify({"error": SLOT_CHECK_FAILED_MESSAGE}), 503
    if not slot_free:
        return jsonify({"error": "A customer has just paid for this time. Their booking will appear shortly."}), 409
    return None


@api_bp.route("/api/admin/appointments", methods=["POST"])
@admin_required
def admin_create_appointment():
    payload = request.get_json(silent=True) or {}

    client_id = payload.get("client_id")
    guest_name = (payload.get("guest_name") or "").strip()
    guest_email = (payload.get("guest_email") or "").strip()
    guest_phone = (payload.get("guest_phone") or "").strip() or None
    contact_name = (payload.get("contact_name") or "").strip()
    contact_email = (payload.get("contact_email") or "").strip()
    contact_phone = (payload.get("contact_phone") or "").strip() or None
    client_description = (payload.get("client_description") or "").strip() or None
    status = (payload.get("status") or "pending").strip() or "pending"
    tattoo_placement = (payload.get("tattoo_placement") or "").strip()
    tattoo_size = (payload.get("tattoo_size") or "").strip()
    placement_notes = (payload.get("placement_notes") or "").strip()

    scheduled_start_raw = payload.get("scheduled_start")
    scheduled_start = parse_iso_datetime(scheduled_start_raw)
    if scheduled_start_raw and not scheduled_start:
        return jsonify({"error": "Invalid scheduled_start; use ISO 8601."}), 400
    if scheduled_start and (scheduled_start.minute % DEFAULT_SLOT_INTERVAL_MINUTES != 0 or scheduled_start.second or scheduled_start.microsecond):
        return jsonify({"error": "Start time must use 5-minute steps."}), 400

    start_minimum_duration = MINIMUM_APPOINTMENT_DURATION_MINUTES
    start_day_label = None
    start_hours_map = None
    if scheduled_start:
        start_hours_map = fetch_working_hours_map()
        start_weekday = scheduled_start.date().weekday()
        start_minimum_duration = _minimum_duration_for_weekday(start_weekday, hours_map=start_hours_map)
        start_day_label = INDEX_TO_DAY.get(start_weekday, "this day").capitalize()

    duration_minutes = payload.get("duration_minutes")
    if duration_minutes is not None:
        try:
            duration_minutes = int(duration_minutes)
        except (TypeError, ValueError):
            return jsonify({"error": "duration_minutes must be an integer."}), 400

    suggested_duration = calculate_suggested_duration_minutes(tattoo_placement, tattoo_size) if (tattoo_placement or tattoo_size) else None
    if duration_minutes is None and suggested_duration is not None:
        duration_minutes = suggested_duration

    assigned_admin_id = payload.get("assigned_admin_id")
    assigned_admin = None
    if assigned_admin_id is not None:
        if assigned_admin_id == "":
            assigned_admin_id = None
        if assigned_admin_id is not None:
            assigned_admin = AdminAccount.query.get(assigned_admin_id)
            if not assigned_admin:
                return jsonify({"error": "Assigned admin not found."}), 404

    client_account = None
    if client_id:
        client_account = ClientAccount.query.get(client_id)
        if not client_account:
            return jsonify({"error": "Client not found."}), 404

    if duration_minutes is not None:
        if duration_minutes < start_minimum_duration:
            label = f" on {start_day_label}" if start_day_label else ""
            hours_label = start_minimum_duration / 60
            hours_display = (
                f"{int(hours_label)} hour{'s' if hours_label != 1 else ''}"
                if hours_label.is_integer()
                else f"{hours_label:.1f} hours"
            )
            return (
                jsonify(
                    {
                        "error": f"Minimum session length{label} is {hours_display}.",
                    }
                ),
                400,
            )
        if duration_minutes % DEFAULT_SLOT_INTERVAL_MINUTES != 0:
            return jsonify({"error": "Duration must use 5-minute steps."}), 400

    if scheduled_start and duration_minutes:
        _lock_booking_day(scheduled_start.date())
        available_slots, _window = build_available_slots(
            scheduled_start.date(),
            duration_minutes,
            minimum_duration_minutes=start_minimum_duration,
            hours_map=start_hours_map,
        )
        slot_available = any(
            abs(int((slot["start"] - scheduled_start).total_seconds())) < 60 for slot in available_slots
        )
        if not slot_available:
            return jsonify({"error": _admin_slot_unavailable_message(scheduled_start, duration_minutes)}), 409

    if not client_account:
        if not guest_name and not contact_name:
            return jsonify({"error": "Provide either client_id or guest contact."}), 400
        if not guest_email and not contact_email:
            return jsonify({"error": "Guest email is required."}), 400

    if client_account:
        if not contact_name:
            contact_name = client_account.display_name
        if not contact_email:
            contact_email = client_account.email or guest_email
        if not contact_phone:
            contact_phone = client_account.phone or guest_phone
    else:
        if not contact_name:
            contact_name = guest_name
        if not contact_email:
            contact_email = guest_email
        if not contact_phone:
            contact_phone = guest_phone

    if not client_account:
        if not guest_name:
            guest_name = contact_name
        if not guest_email:
            guest_email = contact_email
        if not guest_phone:
            guest_phone = contact_phone

    appointment = TattooAppointment(
        reference_code=generate_reference_code(),
        client=client_account,
        guest_name=guest_name or None,
        guest_email=guest_email or None,
        guest_phone=guest_phone,
        client_description=client_description,
        status=status,
        scheduled_start=scheduled_start,
        duration_minutes=duration_minutes,
        assigned_admin=assigned_admin,
        contact_name=contact_name or None,
        contact_email=contact_email or None,
        contact_phone=contact_phone or None,
        tattoo_placement=tattoo_placement or None,
        tattoo_size=tattoo_size or None,
        placement_notes=placement_notes or None,
        suggested_duration_minutes=suggested_duration,
    )

    if scheduled_start and duration_minutes:
        # Last, so a request refused above never costs anyone their open checkout.
        problem = _lapsed_checkout_problem(scheduled_start, duration_minutes)
        if problem:
            return problem

    db.session.add(appointment)

    admin: AdminAccount = g.current_admin

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create appointment."}), 500

    appointment = (
        TattooAppointment.query.options(
            joinedload(TattooAppointment.client),
            joinedload(TattooAppointment.assigned_admin),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
            joinedload(TattooAppointment.payments),
        )
        .get(appointment.id)
    )

    try:
        log_admin_activity(
            admin,
            "appointment_create",
            details=f"Created appointment {appointment.reference_code or appointment.id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()

    return jsonify(serialize_appointment(appointment, for_admin=True)), 201


@api_bp.route("/api/admin/appointments/<int:appointment_id>", methods=["DELETE"])
@admin_required
def admin_delete_appointment(appointment_id):
    appointment = TattooAppointment.query.get_or_404(appointment_id)
    reference_code = appointment.reference_code or str(appointment.id)

    # Its checkout goes too, or a repeated Stripe event would book it again.
    for draft in BookingDraft.query.filter_by(fulfilled_appointment_id=appointment.id):
        db.session.delete(draft)
    db.session.flush()
    db.session.delete(appointment)
    admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            admin,
            "appointment_delete",
            details=f"Deleted appointment {reference_code}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to delete appointment."}), 500

    return jsonify({"status": "deleted"})


@api_bp.route("/api/admin/appointments", methods=["GET"])
@admin_required
def admin_list_appointments():
    status = request.args.get("status", type=str)
    client_id = request.args.get("client_id", type=int)
    include_assets = request.args.get("include_assets") == "1"
    page, per_page = _parse_pagination(default_per_page=25)

    query = TattooAppointment.query
    if status:
        query = query.filter(TattooAppointment.status == status)
    if client_id is not None:
        query = query.filter(TattooAppointment.client_id == client_id)

    if "from" in request.args or "to" in request.args:
        # The calendar asks for the days on screen and must get every one of their
        # appointments, so this answer is not paged.
        try:
            first_day = date.fromisoformat(request.args.get("from", ""))
            last_day = date.fromisoformat(request.args.get("to", ""))
        except ValueError:
            return jsonify({"error": "from and to must be dates (YYYY-MM-DD)."}), 400
        if not 0 <= (last_day - first_day).days <= MAX_CALENDAR_DAYS:
            return jsonify({"error": f"Ask for at most {MAX_CALENDAR_DAYS} days."}), 400
        found = (
            query.options(joinedload(TattooAppointment.client), joinedload(TattooAppointment.assigned_admin))
            .filter(
                TattooAppointment.scheduled_start >= datetime.combine(first_day, time.min),
                TattooAppointment.scheduled_start < datetime.combine(last_day + timedelta(days=1), time.min),
            )
            .order_by(TattooAppointment.scheduled_start)
            .all()
        )
        return jsonify(
            {"items": [serialize_appointment(entry, include_assets=include_assets, for_admin=True) for entry in found]}
        )

    total = query.count()
    appointments = (
        query.options(
            joinedload(TattooAppointment.client),
            joinedload(TattooAppointment.assigned_admin),
        )
        .order_by(TattooAppointment.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return jsonify(
        {
            "items": [serialize_appointment(appointment, include_assets=include_assets, for_admin=True) for appointment in appointments],
            "meta": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": max(1, -(-total // per_page)),
            },
        }
    )


@api_bp.route("/api/admin/appointments/<int:appointment_id>", methods=["GET"])
@admin_required
def admin_get_appointment(appointment_id):
    appointment = (
        TattooAppointment.query.options(
            joinedload(TattooAppointment.client),
            joinedload(TattooAppointment.assigned_admin),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
            joinedload(TattooAppointment.payments),
            joinedload(TattooAppointment.session_option_items),
        )
        .get_or_404(appointment_id)
    )
    return jsonify(serialize_appointment(appointment, for_admin=True))


@api_bp.route("/api/admin/appointments/<int:appointment_id>", methods=["PATCH"])
@admin_required
def admin_update_appointment(appointment_id):
    appointment = TattooAppointment.query.get_or_404(appointment_id)
    payload = request.get_json(silent=True) or {}

    previous_status = appointment.status
    previous_status_key = (previous_status or "").strip().lower()
    status_changed = False
    updated_status_label = None

    new_start = appointment.scheduled_start
    new_duration = appointment.duration_minutes
    new_placement = appointment.tattoo_placement
    new_size = appointment.tattoo_size
    new_notes = appointment.placement_notes
    requested_schedule_payload = "scheduled_start" in payload or "duration_minutes" in payload
    requested_start_change = "scheduled_start" in payload
    requested_duration_change = "duration_minutes" in payload

    if "status" in payload:
        status = (payload.get("status") or "").strip()
        if not status:
            return jsonify({"error": "Status cannot be empty."}), 400
        normalized_status = status.lower()
        if normalized_status != previous_status_key:
            status_changed = True
            updated_status_label = format_status_label(status)
        appointment.status = status

    if "scheduled_start" in payload:
        scheduled_start_raw = payload.get("scheduled_start")
        if scheduled_start_raw:
            parsed = parse_iso_datetime(scheduled_start_raw)
            if not parsed:
                return jsonify({"error": "Invalid datetime format (use ISO 8601)."}), 400
            if parsed.minute % DEFAULT_SLOT_INTERVAL_MINUTES != 0 or parsed.second or parsed.microsecond:
                return jsonify({"error": "Start time must use 5-minute steps."}), 400
            new_start = parsed
        else:
            new_start = None

    reference_start = new_start if new_start is not None else appointment.scheduled_start
    schedule_hours_map = None
    schedule_minimum_duration = MINIMUM_APPOINTMENT_DURATION_MINUTES
    schedule_day_label = None
    if reference_start:
        schedule_hours_map = fetch_working_hours_map()
        schedule_weekday = reference_start.date().weekday()
        schedule_minimum_duration = _minimum_duration_for_weekday(schedule_weekday, hours_map=schedule_hours_map)
        schedule_day_label = INDEX_TO_DAY.get(schedule_weekday, "this day").capitalize()

    if "duration_minutes" in payload:
        duration = payload.get("duration_minutes")
        if duration is None:
            new_duration = None
        else:
            try:
                new_duration = int(duration)
            except (TypeError, ValueError):
                return jsonify({"error": "Duration must be an integer."}), 400
            if new_duration < schedule_minimum_duration:
                hours_value = schedule_minimum_duration / 60
                duration_desc = (
                    f"{int(hours_value)} hour{'s' if hours_value != 1 else ''}"
                    if hours_value.is_integer()
                    else f"{hours_value:.1f} hours"
                )
                return jsonify(
                    {
                        "error": f"Minimum session length on {schedule_day_label or 'this day'} is {duration_desc}."
                    }
                ), 400
            if new_duration % DEFAULT_SLOT_INTERVAL_MINUTES != 0:
                return jsonify({"error": "Duration must use 5-minute steps."}), 400

    if "assigned_admin_id" in payload:
        admin_id = payload.get("assigned_admin_id")
        if admin_id is None:
            appointment.assigned_admin = None
        else:
            assigned_admin = AdminAccount.query.get(admin_id)
            if not assigned_admin:
                return jsonify({"error": "Admin not found."}), 404
            appointment.assigned_admin = assigned_admin

    if "client_description" in payload:
        appointment.client_description = (payload.get("client_description") or "").strip() or None

    if "contact_name" in payload:
        appointment.contact_name = (payload.get("contact_name") or "").strip() or None
    if "contact_email" in payload:
        appointment.contact_email = (payload.get("contact_email") or "").strip() or None
    if "contact_phone" in payload:
        appointment.contact_phone = (payload.get("contact_phone") or "").strip() or None

    if "tattoo_placement" in payload:
        new_placement = (payload.get("tattoo_placement") or "").strip() or None
    if "tattoo_size" in payload:
        new_size = (payload.get("tattoo_size") or "").strip() or None
    if "placement_notes" in payload:
        new_notes = (payload.get("placement_notes") or "").strip() or None

    if "suggested_duration_minutes" in payload:
        suggested_value = payload.get("suggested_duration_minutes")
        if suggested_value is None:
            appointment.suggested_duration_minutes = None
        else:
            try:
                appointment.suggested_duration_minutes = int(suggested_value)
            except (TypeError, ValueError):
                return jsonify({"error": "Suggested duration must be an integer."}), 400

    existing_start_normalized = (
        appointment.scheduled_start.replace(second=0, microsecond=0) if appointment.scheduled_start else None
    )
    new_start_normalized = new_start.replace(second=0, microsecond=0) if new_start else None
    slot_start = new_start_normalized if new_start_normalized is not None else existing_start_normalized
    slot_duration = new_duration if new_duration is not None else appointment.duration_minutes
    schedule_changed = (
        requested_schedule_payload
        and slot_start is not None
        and slot_duration is not None
        and (
            (requested_start_change and new_start_normalized != existing_start_normalized)
            or (requested_duration_change and slot_duration != appointment.duration_minutes)
        )
    )

    if schedule_changed and slot_start and slot_duration:
        _lock_booking_day(slot_start.date())
        available_slots, _window = build_available_slots(
            slot_start.date(),
            slot_duration,
            ignore_appointment_id=appointment.id,
            minimum_duration_minutes=schedule_minimum_duration,
            hours_map=schedule_hours_map,
        )
        slot_available = any(abs(int((slot["start"] - slot_start).total_seconds())) < 60 for slot in available_slots)
        if not slot_available:
            return jsonify({"error": _admin_slot_unavailable_message(slot_start, slot_duration)}), 409
        problem = _lapsed_checkout_problem(slot_start, slot_duration)
        if problem:
            return problem

    appointment.scheduled_start = new_start
    appointment.duration_minutes = new_duration
    appointment.tattoo_placement = new_placement
    appointment.tattoo_size = new_size
    appointment.placement_notes = new_notes

    if (
        "suggested_duration_minutes" not in payload
        and (appointment.suggested_duration_minutes is None or "tattoo_placement" in payload or "tattoo_size" in payload)
    ):
        if new_placement or new_size:
            appointment.suggested_duration_minutes = calculate_suggested_duration_minutes(new_placement, new_size)

    if status_changed and appointment.client:
        reference_label = appointment.reference_code or f"Appointment #{appointment.id}"
        schedule_label = _format_status_schedule_label(appointment.scheduled_start)
        notification_parts = [f"{reference_label} is now {updated_status_label.lower()}."]
        if schedule_label:
            notification_parts.append(f"Scheduled for {schedule_label}.")
        notification_parts.append("Check your portal for the latest details.")
        notification = UserNotification(
            user=appointment.client,
            title=f"Appointment {updated_status_label}",
            body=" ".join(notification_parts),
            category="appointments",
        )
        db.session.add(notification)

    acting_admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            acting_admin,
            "appointment_update",
            details=f"Updated appointment {appointment.id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update appointment."}), 500

    appointment = TattooAppointment.query.options(
        joinedload(TattooAppointment.client),
        joinedload(TattooAppointment.assigned_admin),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
        joinedload(TattooAppointment.payments),
        joinedload(TattooAppointment.session_option_items),
    ).get(appointment.id)

    if status_changed:
        sent = send_appointment_status_update_email(
            appointment,
            status_label=updated_status_label,
        )
        if not sent:
            current_app.logger.debug(
                "Appointment status update email not sent for appointment %s; recipient missing or delivery failed.",
                appointment.id,
            )

    return jsonify(serialize_appointment(appointment, for_admin=True))


@api_bp.route("/api/admin/appointments/<int:appointment_id>/assets", methods=["POST"])
@admin_required
def admin_create_appointment_asset(appointment_id):
    appointment = TattooAppointment.query.get_or_404(appointment_id)
    payload = request.get_json(silent=True) or {}

    kind = (payload.get("kind") or "").strip()
    file_url = (payload.get("file_url") or "").strip() or None
    note_text = (payload.get("note_text") or "").strip() or None
    is_visible = parse_bool(payload.get("is_visible_to_client"), default=True)
    uploaded_by_admin_id = payload.get("uploaded_by_admin_id")
    uploaded_by_client_id = payload.get("uploaded_by_client_id")

    if not kind:
        return jsonify({"error": "Kind is required."}), 400

    if not file_url and not note_text:
        return jsonify({"error": "Provide a file URL or note text."}), 400

    admin_uploader = None
    client_uploader = None

    if uploaded_by_admin_id:
        admin_uploader = AdminAccount.query.get(uploaded_by_admin_id)
        if not admin_uploader:
            return jsonify({"error": "Admin uploader not found."}), 404

    if uploaded_by_client_id:
        client_uploader = ClientAccount.query.get(uploaded_by_client_id)
        if not client_uploader:
            return jsonify({"error": "Client uploader not found."}), 404

    asset = AppointmentAsset(
        appointment=appointment,
        admin_uploader=admin_uploader,
        client_uploader=client_uploader,
        kind=kind,
        file_url=_normalize_private_upload_url(file_url) if file_url else None,
        note_text=note_text,
        is_visible_to_client=is_visible,
    )

    db.session.add(asset)
    acting_admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            acting_admin,
            "asset_create",
            details=f"Added asset {kind} to appointment {appointment_id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create asset."}), 500

    asset = AppointmentAsset.query.options(
        joinedload(AppointmentAsset.admin_uploader),
        joinedload(AppointmentAsset.client_uploader),
    ).get(asset.id)

    return jsonify(
        {
            "id": asset.id,
            "kind": asset.kind,
            "file_url": _serialize_asset_file_url(asset),
            "note_text": asset.note_text,
            "is_visible_to_client": asset.is_visible_to_client,
            "created_at": asset.created_at.isoformat() if asset.created_at else None,
            "uploaded_by_admin": serialize_admin(asset.admin_uploader) if asset.admin_uploader else None,
            "uploaded_by_client": {
                "id": asset.client_uploader.id,
                "display_name": asset.client_uploader.display_name,
                "email": asset.client_uploader.email,
            }
            if asset.client_uploader
            else None,
        }
    ), 201


@api_bp.route("/api/admin/appointments/<int:appointment_id>/assets/<int:asset_id>", methods=["PATCH"])
@admin_required
def admin_update_appointment_asset(appointment_id, asset_id):
    asset = (
        AppointmentAsset.query.options(
            joinedload(AppointmentAsset.admin_uploader),
            joinedload(AppointmentAsset.client_uploader),
        )
        .filter_by(appointment_id=appointment_id, id=asset_id)
        .first()
    )

    if not asset:
        return jsonify({"error": "Asset not found."}), 404

    payload = request.get_json(silent=True) or {}

    if "kind" in payload:
        kind = (payload.get("kind") or "").strip()
        if not kind:
            return jsonify({"error": "Kind cannot be empty."}), 400
        asset.kind = kind

    if "file_url" in payload:
        asset.file_url = _normalize_private_upload_url((payload.get("file_url") or "").strip()) or None

    if "note_text" in payload:
        asset.note_text = (payload.get("note_text") or "").strip() or None

    if "is_visible_to_client" in payload:
        asset.is_visible_to_client = parse_bool(payload.get("is_visible_to_client"), default=asset.is_visible_to_client)

    if "uploaded_by_admin_id" in payload:
        admin_id = payload.get("uploaded_by_admin_id")
        if admin_id is None:
            asset.admin_uploader = None
        else:
            admin_uploader = AdminAccount.query.get(admin_id)
            if not admin_uploader:
                return jsonify({"error": "Admin uploader not found."}), 404
            asset.admin_uploader = admin_uploader

    if "uploaded_by_client_id" in payload:
        client_id = payload.get("uploaded_by_client_id")
        if client_id is None:
            asset.client_uploader = None
        else:
            client_uploader = ClientAccount.query.get(client_id)
            if not client_uploader:
                return jsonify({"error": "Client uploader not found."}), 404
            asset.client_uploader = client_uploader

    acting_admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            acting_admin,
            "asset_update",
            details=f"Updated asset {asset.id} on appointment {appointment_id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update asset."}), 500

    return jsonify(
        {
            "id": asset.id,
            "kind": asset.kind,
            "file_url": _serialize_asset_file_url(asset),
            "note_text": asset.note_text,
            "is_visible_to_client": asset.is_visible_to_client,
            "created_at": asset.created_at.isoformat() if asset.created_at else None,
            "uploaded_by_admin": serialize_admin(asset.admin_uploader) if asset.admin_uploader else None,
            "uploaded_by_client": {
                "id": asset.client_uploader.id,
                "display_name": asset.client_uploader.display_name,
                "email": asset.client_uploader.email,
            }
            if asset.client_uploader
            else None,
        }
    )


@api_bp.route("/api/admin/appointments/<int:appointment_id>/assets/<int:asset_id>", methods=["DELETE"])
@admin_required
def admin_delete_appointment_asset(appointment_id, asset_id):
    asset = AppointmentAsset.query.filter_by(appointment_id=appointment_id, id=asset_id).first()
    if not asset:
        return jsonify({"error": "Asset not found."}), 404

    db.session.delete(asset)
    acting_admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            acting_admin,
            "asset_delete",
            details=f"Removed asset {asset.id} from appointment {appointment_id}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to delete asset."}), 500

    return jsonify({"status": "deleted"})
