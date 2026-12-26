"""Admin overview and session."""

from flask import g, jsonify
from sqlalchemy import case, func, select
from sqlalchemy.orm import joinedload

from ..config import db
from ..models import (
    AdminAccount,
    AdminActivityLog,
    ClientAccount,
    GalleryItem,
    SystemSetting,
    TattooAppointment,
    TattooCategory,
)
from .base import CLIENT_ROLES, admin_required, api_bp, get_current_admin
from .serializers import (
    serialize_activity,
    serialize_admin,
    serialize_category,
    serialize_gallery_item,
    serialize_setting,
    serialize_user_profile,
)


@api_bp.route("/api/admin/session", methods=["GET"])
@admin_required
def admin_session():
    admin = get_current_admin()
    return jsonify({"role": "admin", "account": serialize_admin(admin)})


@api_bp.route("/api/dashboard/admin", methods=["GET"])
@admin_required
def admin_dashboard():
    admin: AdminAccount = g.current_admin

    client_totals = db.session.execute(
        select(
            func.count(ClientAccount.id),
            func.coalesce(
                func.sum(
                    case((ClientAccount.is_guest.is_(True), 1), else_=0)
                ),
                0,
            ),
        )
    ).one()
    total_users = int(client_totals[0] or 0)
    total_guests = int(client_totals[1] or 0)

    total_admins = int(db.session.execute(select(func.count(AdminAccount.id))).scalar_one() or 0)

    appointment_totals = db.session.execute(
        select(
            func.count(TattooAppointment.id),
            func.coalesce(
                func.sum(case((TattooAppointment.status == "pending", 1), else_=0)),
                0,
            ),
        )
    ).one()
    total_appointments = int(appointment_totals[0] or 0)
    pending_appointments = int(appointment_totals[1] or 0)

    published_gallery = int(
        db.session.execute(select(func.count(GalleryItem.id)).where(GalleryItem.is_published.is_(True))).scalar_one() or 0
    )

    recent_activity = (
        AdminActivityLog.query.options(joinedload(AdminActivityLog.admin))
        .order_by(AdminActivityLog.created_at.desc())
        .limit(10)
        .all()
    )

    recent_users = (
        ClientAccount.query.order_by(ClientAccount.created_at.desc()).limit(10).all()
    )

    settings = SystemSetting.query.order_by(SystemSetting.key.asc()).all()

    appointment_status_rows = db.session.execute(
        select(TattooAppointment.status, func.count(TattooAppointment.id)).group_by(TattooAppointment.status)
    ).all()

    gallery_by_category_rows = db.session.execute(
        select(TattooCategory.name, func.count(GalleryItem.id))
        .join(GalleryItem, GalleryItem.category_id == TattooCategory.id, isouter=True)
        .group_by(TattooCategory.id)
    ).all()

    gallery_preview = (
        GalleryItem.query.options(joinedload(GalleryItem.category), joinedload(GalleryItem.uploaded_by))
        .order_by(GalleryItem.created_at.desc())
        .limit(20)
        .all()
    )

    return jsonify(
        {
            "admin": serialize_admin(admin),
            "overview": {
                "total_users": total_users,
                "total_guests": total_guests,
                "total_admins": total_admins,
                "total_appointments": total_appointments,
                "pending_appointments": pending_appointments,
                "published_gallery_items": published_gallery,
            },
            "user_management": {
                "recent_users": [serialize_user_profile(user) for user in recent_users],
                "available_roles": list(CLIENT_ROLES),
            },
            "activity_tracking": [serialize_activity(entry) for entry in recent_activity],
            "analytics": {
                "appointments_by_status": {status or "unspecified": int(count or 0) for status, count in appointment_status_rows},
                "gallery_items_by_category": {
                    name or "Uncategorized": int(count or 0) for name, count in gallery_by_category_rows
                },
            },
            "content_control": {
                "categories": [serialize_category(category) for category in TattooCategory.query.all()],
                "gallery_items": [serialize_gallery_item(item) for item in gallery_preview],
            },
            "system_settings": [serialize_setting(setting) for setting in settings],
        }
    )
