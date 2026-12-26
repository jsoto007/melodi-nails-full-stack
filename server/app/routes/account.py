"""The signed-in customer's own profile, preferences and documents."""

from pathlib import Path
from uuid import uuid4

from flask import current_app, g, jsonify, request
from flask_limiter.util import get_remote_address
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename

from ..config import db
from ..emails import send_password_changed_email
from ..extensions import limiter
from ..models import (
    AdminAccount,
    AppointmentAsset,
    ClientAccount,
    ClientDocument,
    TattooAppointment,
    UserNotification,
)
from .base import (
    PASSWORD_MIN_LENGTH,
    UPLOAD_RATE_LIMIT_MESSAGE,
    _client_upload_limit_key,
    api_bp,
    clear_session,
    user_required,
)
from .media import (
    ALLOWED_IMAGE_EXTENSIONS,
    MediaStorageError,
    _cleanup_upload_target,
    _use_s3_uploads,
    allowed_file,
    is_valid_image_file,
    store_uploaded_media,
)
from .serializers import (
    DEFAULT_PREFERENCES,
    _documents_for_user,
    _load_client_preferences,
    _save_client_preferences,
    serialize_appointment,
    serialize_client_document,
    serialize_notification,
    serialize_user_profile,
)


@api_bp.route("/api/account/password", methods=["POST"])
@user_required
@limiter.limit("5 per hour")
def update_account_password():
    payload = request.get_json(silent=True) or {}
    current_password = (payload.get("current_password") or "").strip()
    new_password = (payload.get("new_password") or "").strip()

    if not current_password or not g.current_user.check_password(current_password):
        return jsonify({"error": "Current password is invalid."}), 403
    if len(new_password) < PASSWORD_MIN_LENGTH:
        return jsonify({"error": f"Password must be at least {PASSWORD_MIN_LENGTH} characters."}), 400
    if new_password == current_password:
        return jsonify({"error": "New password must differ from the current password."}), 400

    user = g.current_user
    user.set_password(new_password)

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update password right now."}), 500

    send_password_changed_email(user)
    return jsonify({"status": "updated"}), 200


@api_bp.route("/api/dashboard/user", methods=["GET"])
@user_required
def user_dashboard():
    user: ClientAccount = g.current_user

    notifications = (
        user.notifications.order_by(UserNotification.created_at.desc()).limit(10).all()
        if hasattr(user, "notifications")
        else []
    )

    appointments = (
        user.appointments.options(
            joinedload(TattooAppointment.assigned_admin),
            joinedload(TattooAppointment.assets),
            joinedload(TattooAppointment.payments),
        )
        .order_by(TattooAppointment.created_at.desc())
        .limit(10)
        .all()
    )

    unread_count = sum(1 for note in notifications if not note.is_read)
    documents, shared_documents = _documents_for_user(user)

    return jsonify(
        {
            "profile": serialize_user_profile(user),
            "notifications": {
                "items": [serialize_notification(note) for note in notifications],
                "unread_count": unread_count,
            },
            "appointments": [serialize_appointment(appointment) for appointment in appointments],
            "documents": documents,
            "shared_documents": shared_documents,
            "recent_actions": [
                {
                    "label": "Update profile",
                    "path": "/account/profile",
                },
                {
                    "label": "Upload inspiration",
                    "path": "/account/inspiration",
                },
                {
                    "label": "View documents",
                    "path": "/account/documents",
                },
            ],
        }
    )


@api_bp.route("/api/account/profile", methods=["PATCH"])
@user_required
def update_account_profile():
    user = g.current_user
    payload = request.get_json(silent=True) or {}

    if "first_name" in payload:
        first_name = (payload.get("first_name") or "").strip()
        user.first_name = first_name or None
    if "last_name" in payload:
        last_name = (payload.get("last_name") or "").strip()
        user.last_name = last_name or None
    if "phone" in payload:
        phone = (payload.get("phone") or "").strip()
        user.phone = phone or None
    if "email" in payload:
        email_value = (payload.get("email") or "").strip().lower()
        if not email_value:
            # They sign in with it, and reminders and password resets go there.
            return jsonify({"error": "Email is required."}), 400
        if email_value != (user.email or "").lower():
            conflict = (
                ClientAccount.query.filter(func.lower(ClientAccount.email) == email_value)
                .filter(ClientAccount.id != user.id)
                .first()
                or AdminAccount.query.filter(func.lower(AdminAccount.email) == email_value).first()
            )
            if conflict:
                return jsonify({"error": "Email already in use.", "code": "email_in_use"}), 400
            user.email = email_value
            user.email_verified_at = None  # only the old address was verified

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update profile."}), 500

    return jsonify(serialize_user_profile(user))


@api_bp.route("/api/account", methods=["DELETE"])
@user_required
def delete_account():
    user = g.current_user

    try:
        AppointmentAsset.query.filter_by(uploaded_by_client_id=user.id).update(
            {"uploaded_by_client_id": None}, synchronize_session=False
        )
        TattooAppointment.query.filter_by(client_id=user.id).update(
            {"client_id": None}, synchronize_session=False
        )
        UserNotification.query.filter_by(user_id=user.id).delete(synchronize_session=False)

        db.session.delete(user)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to delete account."}), 500

    clear_session()
    return jsonify({"status": "deleted"})


@api_bp.route("/api/account/preferences", methods=["GET", "PATCH"])
@user_required
def account_preferences():
    user = g.current_user
    if request.method == "GET":
        return jsonify(_load_client_preferences(user))

    payload = request.get_json(silent=True) or {}
    updates = {
        key: payload[key]
        for key in DEFAULT_PREFERENCES.keys()
        if key in payload
    }
    if not updates:
        return jsonify(_load_client_preferences(user))

    try:
        preferences = _save_client_preferences(user, updates)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to save preferences."}), 500

    return jsonify(preferences)


@api_bp.route("/api/account/documents", methods=["GET"])
@user_required
def account_documents():
    user = g.current_user
    documents, shared_documents = _documents_for_user(user)
    return jsonify({"documents": documents, "shared_documents": shared_documents})


@api_bp.route("/api/account/documents", methods=["POST"])
@user_required
@limiter.limit("10 per minute", key_func=get_remote_address, error_message=UPLOAD_RATE_LIMIT_MESSAGE)
@limiter.limit("30 per hour", key_func=_client_upload_limit_key, error_message=UPLOAD_RATE_LIMIT_MESSAGE)
def upload_account_document():
    user = g.current_user

    if "file" not in request.files:
        return jsonify({"error": "Choose a file to upload."}), 400

    file = request.files["file"]
    if not file or not file.filename:
        return jsonify({"error": "Choose a file to upload."}), 400

    if not allowed_file(file.filename):
        return jsonify({"error": "Unsupported file type."}), 415

    extension = Path(file.filename).suffix.lower().lstrip('.')
    if not extension:
        return jsonify({"error": "Unsupported file type."}), 415
    if extension in ALLOWED_IMAGE_EXTENSIONS and not is_valid_image_file(file):
        return jsonify({"error": "Unsupported file type."}), 415
    kind = (request.form.get("kind") or "inspiration").strip().lower()
    if kind not in {"inspiration", "document"}:
        kind = "document"

    title = (request.form.get("title") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    unique_name = f"{uuid4().hex}.{extension}"
    safe_name = secure_filename(unique_name)

    cleanup_target = None
    try:
        stored_name, _stored_url = store_uploaded_media(file, safe_name)
        file_url = f"/api/uploads/{safe_name}"
        if _use_s3_uploads():
            cleanup_target = {"mode": "s3", "key": stored_name}
        else:
            cleanup_target = {
                "mode": "local",
                "path": Path(current_app.config["UPLOAD_FOLDER"]) / stored_name,
            }
    except MediaStorageError:
        return jsonify({"error": "Unable to store upload."}), 500

    document = ClientDocument(
        client=user,
        file_url=file_url,
        kind=kind,
        title=title,
        notes=notes,
    )
    db.session.add(document)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        _cleanup_upload_target(cleanup_target)
        return jsonify({"error": "Unable to save inspiration."}), 500

    return jsonify(serialize_client_document(document)), 201
