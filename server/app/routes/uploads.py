"""Serving and receiving uploaded files."""

import mimetypes
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from flask import current_app, g, jsonify, request, send_file, send_from_directory, session
from flask_limiter.util import get_remote_address
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.utils import secure_filename

from ..config import db
from ..extensions import limiter
from ..models import AdminAccount, StoredUpload
from .base import (
    UPLOAD_RATE_LIMIT_MESSAGE,
    _admin_upload_limit_key,
    admin_required,
    api_bp,
    log_admin_activity,
)
from .media import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_UPLOAD_EXTENSIONS,
    MediaStorageError,
    _cleanup_upload_target,
    _get_upload_root,
    _persist_upload_record,
    _resolve_upload_access_control,
    _use_s3_uploads,
    _with_cache_headers,
    _with_private_headers,
    allowed_file,
    is_valid_image_file,
    store_uploaded_media,
)


@api_bp.route("/api/uploads/<path:filename>", methods=["GET"])
def serve_uploaded_file(filename):
    upload_dir = _get_upload_root()
    safe_name = secure_filename(filename)
    if not safe_name:
        return jsonify({"error": "File not found."}), 404

    access = _resolve_upload_access_control(safe_name)
    with_headers = _with_cache_headers if access and access.get("public") else _with_private_headers
    if access:
        role = session.get("role")
        requester_id = session.get("user_id")
        if access.get("public"):
            pass
        elif access.get("admin_only"):
            if role != "admin":
                return jsonify({"error": "File not found."}), 404
        else:
            owner_client_id = access.get("client_id")
            if not (
                role == "admin"
                or (role == "user" and requester_id == owner_client_id)
            ):
                return jsonify({"error": "File not found."}), 404

    stored = StoredUpload.query.filter_by(filename=safe_name).one_or_none()
    if stored:
        return with_headers(
            send_file(
                BytesIO(stored.data),
                mimetype=stored.content_type or "application/octet-stream",
                download_name=safe_name,
                as_attachment=False,
            )
        )

    target = upload_dir / safe_name
    try:
        target_resolved = target.resolve(strict=True)
    except OSError:
        return jsonify({"error": "File not found."}), 404
    if target_resolved.parent != upload_dir:
        return jsonify({"error": "File not found."}), 404
    if not target_resolved.is_file():
        return jsonify({"error": "File not found."}), 404

    # Backfill locally stored uploads into the database so future deployments keep them.
    try:
        payload = target_resolved.read_bytes()
        guessed_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        if _persist_upload_record(safe_name, payload, guessed_type):
            db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.warning("Unable to persist upload %s into database cache.", safe_name)
    except OSError:
        current_app.logger.warning("Unable to read upload %s for persistence.", safe_name)

    return with_headers(send_from_directory(str(upload_dir), safe_name, as_attachment=False))


@api_bp.route("/api/admin/uploads/<path:filename>/download", methods=["GET"])
@admin_required
def admin_download_file(filename):
    """Force-download a private upload for authenticated admins.

    This endpoint is used by the admin portal's download button so that
    images / documents are saved to disk rather than opened inline in the
    browser.  It always requires an active admin session.
    """
    upload_dir = _get_upload_root()
    safe_name = secure_filename(filename)
    if not safe_name:
        return jsonify({"error": "File not found."}), 404

    # Serve from the DB blob cache first (works across dynos / redeploys).
    stored = StoredUpload.query.filter_by(filename=safe_name).one_or_none()
    if stored:
        return send_file(
            BytesIO(stored.data),
            mimetype=stored.content_type or "application/octet-stream",
            download_name=safe_name,
            as_attachment=True,
        )

    # Fall back to local filesystem.
    target = upload_dir / safe_name
    try:
        target_resolved = target.resolve(strict=True)
    except OSError:
        return jsonify({"error": "File not found."}), 404
    if target_resolved.parent != upload_dir or not target_resolved.is_file():
        return jsonify({"error": "File not found."}), 404

    return send_from_directory(str(upload_dir), safe_name, as_attachment=True)


@api_bp.route("/api/admin/uploads", methods=["POST"])
@admin_required
@limiter.limit("10 per minute", key_func=get_remote_address, error_message=UPLOAD_RATE_LIMIT_MESSAGE)
@limiter.limit("60 per hour", key_func=_admin_upload_limit_key, error_message=UPLOAD_RATE_LIMIT_MESSAGE)
def admin_upload_media():
    if "file" not in request.files:
        return jsonify({"error": "No file provided."}), 400

    file = request.files["file"]
    if not file or file.filename == "":
        return jsonify({"error": "Empty file."}), 400

    if not allowed_file(file.filename, allowed_extensions=ALLOWED_UPLOAD_EXTENSIONS):
        return jsonify({"error": "Unsupported file type."}), 415

    extension = Path(file.filename).suffix.lower().lstrip('.')
    if not extension:
        return jsonify({"error": "Unsupported file type."}), 415

    if extension in ALLOWED_IMAGE_EXTENSIONS and not is_valid_image_file(file):
        return jsonify({"error": "Unsupported file type."}), 415
    unique_name = f"{uuid4().hex}.{extension}"
    safe_name = secure_filename(unique_name)

    cleanup_target = None
    try:
        stored_name, file_url = store_uploaded_media(file, safe_name)
        if _use_s3_uploads():
            cleanup_target = {"mode": "s3", "key": stored_name}
        else:
            cleanup_target = {"mode": "local", "path": Path(current_app.config["UPLOAD_FOLDER"]) / stored_name}
    except MediaStorageError as exc:
        current_app.logger.error("Upload failed: %s", exc)
        return jsonify({"error": "Unable to store upload."}), 500

    admin: AdminAccount = g.current_admin
    try:
        log_admin_activity(
            admin,
            "upload_create",
            details=f"Uploaded media {stored_name}",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        _cleanup_upload_target(cleanup_target)
        return jsonify({"error": "Unable to store upload."}), 500

    return jsonify({"filename": stored_name, "url": file_url}), 201
