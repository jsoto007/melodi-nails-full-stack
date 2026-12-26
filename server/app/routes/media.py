"""Upload storage, image optimisation, private-file access and identity encryption."""

import base64
import hashlib
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from PIL import Image, UnidentifiedImageError
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, request
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from werkzeug.utils import secure_filename

from ..config import DEFAULT_DEV_SECRET_KEY, db
from ..models import AppointmentAsset, ClientAccount, ClientDocument, GalleryItem, StoredUpload


ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
ALLOWED_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}
ALLOWED_UPLOAD_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS | {"pdf", "txt", "doc", "docx"}


class MediaStorageError(Exception):
    pass


def _use_s3_uploads() -> bool:
    return bool(current_app.config.get("UPLOADS_S3_BUCKET"))


def _build_s3_key(filename: str) -> str:
    prefix = (current_app.config.get("UPLOADS_S3_PREFIX") or "").strip().strip("/")
    if prefix:
        return f"{prefix.rstrip('/')}/{filename}"
    return filename


def _make_s3_client():
    """Build a boto3 S3 client wired for Cloudflare R2 (or plain AWS S3).

    R2 requires an explicit endpoint_url and uses Access Key / Secret Key
    stored in the R2_* env vars (mapped to UPLOADS_S3_* in config.py).
    """
    kwargs: dict = {
        "region_name": current_app.config.get("UPLOADS_S3_REGION") or None,
    }
    endpoint_url = current_app.config.get("UPLOADS_S3_ENDPOINT_URL")
    if endpoint_url:
        kwargs["endpoint_url"] = endpoint_url
    access_key = current_app.config.get("UPLOADS_S3_ACCESS_KEY_ID")
    secret_key = current_app.config.get("UPLOADS_S3_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key
    return boto3.client("s3", **kwargs)


def _get_upload_root() -> Path:
    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    upload_dir.mkdir(parents=True, exist_ok=True)
    return upload_dir.resolve()


def _persist_upload_record(safe_name: str, content: bytes, content_type: str) -> bool:
    """Persist the upload bytes in the database so redeploys remain intact."""
    existing = StoredUpload.query.filter_by(filename=safe_name).one_or_none()
    if existing:
        if existing.data == content and existing.content_type == content_type:
            return False
        existing.data = content
        existing.content_type = content_type
        return True
    db.session.add(
        StoredUpload(
            filename=safe_name,
            content_type=content_type,
            data=content,
        )
    )
    return True


def _with_private_headers(response):
    """Keep customer files out of shared caches and off disk after logout."""
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _with_cache_headers(response, *, seconds: int = 31536000, immutable: bool = True):
    """
    Attach aggressive cache headers for static-ish assets (e.g., uploads).
    Uses long-lived public cache with optional immutable flag so browsers and CDNs
    avoid re-fetching unchanged resources.
    """
    if not response:
        return response
    directives = [f"max-age={int(seconds)}", "public"]
    if immutable:
        directives.append("immutable")
    response.headers["Cache-Control"] = ", ".join(directives)
    return response


def _optimize_image_bytes(raw_bytes: bytes, filename: str, content_type: str | None, *, max_edge: int = 1600):
    """
    Compress and downscale image bytes while keeping quality acceptable.
    - Downscale to a max edge size.
    - Re-encode with sane quality/optimization flags.
    Falls back to original payload on failure.
    """
    if not raw_bytes:
        return raw_bytes, content_type
    try:
        with Image.open(BytesIO(raw_bytes)) as image:
            image_format = (image.format or "").upper()
            target_format = "JPEG" if image_format in {"JPEG", "JPG", "JPE"} else image_format or "JPEG"
            # Ensure RGB for formats that do not support alpha cleanly.
            if target_format == "JPEG":
                if image.mode in {"RGBA", "P", "LA"}:
                    background = Image.new("RGB", image.size, (255, 255, 255))
                    background.paste(image.convert("RGBA"), mask=image.convert("RGBA").split()[-1])
                    image = background
                elif image.mode != "RGB":
                    image = image.convert("RGB")
            else:
                if image.mode not in {"RGB", "RGBA"}:
                    image = image.convert("RGBA")

            image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            buffer = BytesIO()
            save_kwargs = {}
            new_content_type = content_type or "application/octet-stream"

            if target_format == "JPEG":
                save_kwargs = {"format": "JPEG", "optimize": True, "progressive": True, "quality": 82}
                new_content_type = "image/jpeg"
            elif target_format == "WEBP":
                save_kwargs = {"format": "WEBP", "quality": 80, "method": 6}
                new_content_type = "image/webp"
            elif target_format == "PNG":
                save_kwargs = {"format": "PNG", "optimize": True}
                new_content_type = "image/png"
            else:
                # Unsupported/unknown format; return as-is.
                return raw_bytes, content_type

            image.save(buffer, **save_kwargs)
            optimized = buffer.getvalue()
            # Keep the smaller of the two to avoid regressions.
            if len(optimized) < len(raw_bytes):
                return optimized, new_content_type
            return raw_bytes, content_type
    except (UnidentifiedImageError, OSError):
        return raw_bytes, content_type


def _prepare_upload_payload(file_storage, safe_name: str) -> tuple[bytes, str]:
    file_storage.stream.seek(0)
    raw_payload = file_storage.read()
    file_storage.stream.seek(0)
    content_type = file_storage.mimetype or "application/octet-stream"
    extension = Path(safe_name).suffix.lower().lstrip(".")
    if extension in ALLOWED_IMAGE_EXTENSIONS:
        optimized, new_content_type = _optimize_image_bytes(raw_payload, safe_name, content_type)
        return optimized, new_content_type or content_type
    return raw_payload, content_type


def _store_media_locally(file_storage, safe_name: str):
    upload_dir = _get_upload_root()
    destination = upload_dir / safe_name
    payload, content_type = _prepare_upload_payload(file_storage, safe_name)
    destination.write_bytes(payload)
    _persist_upload_record(safe_name, payload, content_type)
    return safe_name, f"/api/uploads/{safe_name}"


def _public_s3_url(bucket: str, key: str) -> str:
    explicit_base = current_app.config.get("UPLOADS_PUBLIC_BASE_URL")
    if explicit_base:
        return f"{explicit_base.rstrip('/')}/{key}"
    region = current_app.config.get("UPLOADS_S3_REGION") or ""
    if region and region.lower() != "us-east-1":
        return f"https://{bucket}.s3.{region}.amazonaws.com/{key}"
    return f"https://{bucket}.s3.amazonaws.com/{key}"


def _store_media_s3(file_storage, safe_name: str):
    bucket = current_app.config.get("UPLOADS_S3_BUCKET")
    if not bucket:
        raise MediaStorageError("S3 bucket not configured.")
    key = _build_s3_key(safe_name)
    payload, content_type = _prepare_upload_payload(file_storage, safe_name)
    extra_args = {"ContentType": content_type or "application/octet-stream"}
    # R2 does not support ACLs — only set ACL when explicitly configured.
    acl = current_app.config.get("UPLOADS_S3_ACL") or ""
    if acl:
        extra_args["ACL"] = acl
    s3_client = _make_s3_client()
    try:
        s3_client.upload_fileobj(BytesIO(payload), bucket, key, ExtraArgs=extra_args)
    except (BotoCoreError, ClientError) as exc:
        raise MediaStorageError(str(exc)) from exc
    # Always persist a DB record so the Flask proxy can serve private files
    # without streaming from R2 on every request (avoids public bucket URLs).
    _persist_upload_record(safe_name, payload, content_type or "application/octet-stream")
    # Return the /api/uploads/ proxy URL — private assets must never expose a
    # direct R2 URL; the serve_uploaded_file route enforces access control.
    return key, f"/api/uploads/{safe_name}"


def store_uploaded_media(file_storage, safe_name: str):
    if _use_s3_uploads():
        return _store_media_s3(file_storage, safe_name)
    return _store_media_locally(file_storage, safe_name)


def _cleanup_upload_target(target):
    if not target:
        return
    mode = target.get("mode")
    if mode == "local":
        path = target.get("path")
        if path:
            Path(path).unlink(missing_ok=True)
    elif mode == "s3":
        bucket = current_app.config.get("UPLOADS_S3_BUCKET")
        key = target.get("key")
        if not bucket or not key:
            return
        try:
            _make_s3_client().delete_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError):
            current_app.logger.warning("Unable to delete orphaned upload %s from bucket %s", key, bucket)


IDENTITY_ENCRYPTION_PREFIX = "enc::"


def _fernet_from_secret(secret: str) -> Fernet:
    digest = hashlib.sha256(str(secret).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _identity_cipher():
    cached = getattr(current_app, "_identity_cipher", None)
    if cached is False:
        return None
    if cached:
        return cached
    secret = current_app.config.get("IDENTITY_ENCRYPTION_KEY") or current_app.config.get("SECRET_KEY")
    if not secret:
        current_app._identity_cipher = False
        return None
    try:
        cipher = _fernet_from_secret(secret)
    except (ValueError, TypeError):
        current_app._identity_cipher = False
        return None
    current_app._identity_cipher = cipher
    return cipher


def encrypt_identity_value(value: str | None) -> str | None:
    if not value:
        return value
    cipher = _identity_cipher()
    if not cipher:
        return value
    if value.startswith(IDENTITY_ENCRYPTION_PREFIX):
        return value
    token = cipher.encrypt(value.encode("utf-8"))
    return f"{IDENTITY_ENCRYPTION_PREFIX}{token.decode('utf-8')}"


def decrypt_identity_value(value: str | None) -> str | None:
    if not value:
        return value
    if not value.startswith(IDENTITY_ENCRYPTION_PREFIX):
        return value
    cipher = _identity_cipher()
    if not cipher:
        return None
    token = value[len(IDENTITY_ENCRYPTION_PREFIX):].encode("utf-8")
    # Values written before SECRET_KEY was set in production used the default key.
    for candidate in (cipher, _fernet_from_secret(DEFAULT_DEV_SECRET_KEY)):
        try:
            return candidate.decrypt(token).decode("utf-8")
        except InvalidToken:
            continue
    current_app.logger.warning("Unable to decrypt identity asset with configured key.")
    return None


def _latest_identity_assets_for_client(client: ClientAccount):
    if not client or not hasattr(client, "appointment_assets"):
        return {}
    query = client.appointment_assets
    if hasattr(query, "filter"):
        candidates = (
            query.filter(
                AppointmentAsset.kind.in_(["id_front", "id_back"]),
                AppointmentAsset.file_url.isnot(None),
            )
            .order_by(AppointmentAsset.created_at.desc())
            .all()
        )
    else:
        candidates = [
            asset
            for asset in query
            if asset.kind in {"id_front", "id_back"} and getattr(asset, "file_url", None)
        ]
        candidates.sort(key=lambda asset: asset.created_at or datetime.min, reverse=True)
    found = {}
    for asset in candidates:
        if asset.kind not in found:
            found[asset.kind] = asset.file_url
        if len(found) == 2:
            break
    return found


def allowed_file(filename: str, *, allowed_extensions: set[str] | None = None) -> bool:
    if not filename:
        return False
    base_name = Path(filename).name
    if not base_name or "." not in base_name:
        return False
    extension = base_name.rsplit(".", 1)[1].lower()
    permitted = allowed_extensions if allowed_extensions is not None else ALLOWED_UPLOAD_EXTENSIONS
    return extension in permitted


def is_valid_image_file(file_storage) -> bool:
    stream = getattr(file_storage, "stream", file_storage)
    try:
        stream.seek(0)
    except (AttributeError, OSError):
        pass
    try:
        with Image.open(stream) as image:
            image.verify()
            mime = Image.MIME.get(image.format)
            if not mime:
                return False
            return mime.lower() in ALLOWED_IMAGE_MIME_TYPES
    except (UnidentifiedImageError, OSError):
        return False
    finally:
        try:
            stream.seek(0)
        except (AttributeError, OSError):
            pass


def _extract_upload_filename(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        parsed = None
    path = (parsed.path if parsed else value) or value
    candidate = path.rsplit("/", 1)[-1] if "/" in path else path
    sanitized = secure_filename(candidate)
    return sanitized or None


def _normalize_private_upload_url(value: str | None) -> str | None:
    if not value or value.startswith("data:") or value.startswith(IDENTITY_ENCRYPTION_PREFIX):
        return value
    filename = _extract_upload_filename(value)
    if not filename:
        return value
    return f"/api/uploads/{filename}"


def _resolve_upload_access_control(filename: str | None) -> dict | None:
    """
    Determine who may fetch an uploaded file.
    Returns:
        {"public": True} for public files (e.g., published gallery items)
        {"admin_only": True} for files that should only be visible to admins
        {"client_id": <id>} when a specific client owns the file
    """
    safe_name = secure_filename(filename or "")
    if not safe_name:
        return None
    path_variants = {safe_name, f"/api/uploads/{safe_name}"}
    like_pattern = f"%/{safe_name}"

    try:
        gallery_item = GalleryItem.query.filter(
            or_(GalleryItem.image_url.in_(path_variants), GalleryItem.image_url.like(like_pattern))
        ).first()
    except SQLAlchemyError:
        gallery_item = None
    if gallery_item:
        if gallery_item.is_published:
            return {"public": True}
        return {"admin_only": True}

    try:
        document = ClientDocument.query.filter(
            or_(ClientDocument.file_url.in_(path_variants), ClientDocument.file_url.like(like_pattern))
        ).first()
    except SQLAlchemyError:
        document = None
    if document:
        return {"client_id": document.client_id}

    asset_id = request.args.get("asset", type=int) if request else None

    asset = None
    if asset_id:
        asset = AppointmentAsset.query.options(joinedload(AppointmentAsset.appointment)).get(asset_id)
        # The id only identifies the owner if that asset really is this file.
        # Otherwise a customer could pass their own asset id to open someone else's.
        if asset and _extract_upload_filename(decrypt_identity_value(asset.file_url)) != safe_name:
            asset = None
    if not asset:
        asset = (
            AppointmentAsset.query.options(joinedload(AppointmentAsset.appointment))
            .filter(
                or_(
                    AppointmentAsset.file_url.in_(path_variants),
                    AppointmentAsset.file_url.like(like_pattern),
                )
            )
            .first()
        )

    if asset:
        # Use the correct column name from the AppointmentAsset model.
        owner_id = asset.uploaded_by_client_id or (asset.appointment.client_id if asset.appointment else None)
        if owner_id:
            return {"client_id": owner_id}
        return {"admin_only": True}
    return None
