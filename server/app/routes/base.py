"""Blueprint, sessions, CSRF, access decorators and small request helpers."""

import hmac
import json
import re
import secrets
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, request, session
from flask_limiter.errors import RateLimitExceeded
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import RequestEntityTooLarge

from ..config import db
from ..models import AdminAccount, AdminActivityLog, ClientAccount, SystemSetting


api_bp = Blueprint("api", __name__)
UPLOAD_RATE_LIMIT_MESSAGE = "Too many uploads. Please wait a moment and try again."
PASSWORD_MIN_LENGTH = 8
CLIENT_ROLES = ("user", "staff", "vip")
MAX_INSPIRATION_IMAGES = 10
INSPIRATION_IMAGE_PATTERN = re.compile(r"data:image/(png|jpe?g|webp|heic|heif);base64,", re.IGNORECASE)
CSRF_EXEMPT_ENDPOINTS = {
    "api.auth_login",
    "api.auth_register",
    "api.auth_csrf",
    "api.stripe_webhook",
}


def _stripe_payments_active() -> bool:
    return bool(current_app.config.get("STRIPE_SECRET_KEY"))


def _stripe_public_enabled() -> bool:
    return bool(current_app.config.get("STRIPE_PUBLISHABLE_KEY"))


def _payment_currency() -> str:
    return (current_app.config.get("STRIPE_CURRENCY") or "USD").upper()


def _payment_country_code() -> str:
    return (current_app.config.get("STRIPE_COUNTRY_CODE") or "US").upper()


def parse_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y"}


def _clean_inspiration_images(values) -> tuple[list[str], str | None]:
    """The photos sent with a booking, or an error message.

    Only embedded images: a link could point at another customer's private file, or
    make the studio's browser open a page of the sender's choice.
    """
    if not values:
        return [], None
    if not isinstance(values, list):
        return [], "Inspiration URLs must be a list."
    images = [value.strip() for value in values if isinstance(value, str) and value.strip()]
    if len(images) > MAX_INSPIRATION_IMAGES:
        return [], f"Attach at most {MAX_INSPIRATION_IMAGES} images."
    if not all(INSPIRATION_IMAGE_PATTERN.match(value) for value in images):
        return [], "Inspiration images must be PNG, JPG, WEBP, HEIC or HEIF files."
    return images, None


def set_session(role: str, identifier: int):
    session["role"] = role
    session["user_id"] = identifier
    session.permanent = True
    issue_csrf_token()


def clear_session():
    session.pop("role", None)
    session.pop("user_id", None)
    session.pop("csrf_token", None)


def issue_csrf_token():
    token = secrets.token_urlsafe(32)
    session["csrf_token"] = token
    return token


def get_csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = issue_csrf_token()
    return token


def get_current_admin():
    if session.get("role") != "admin":
        return None
    admin_id = session.get("user_id")
    if not admin_id:
        return None
    return AdminAccount.query.get(admin_id)


def get_current_user():
    role = session.get("role")
    identifier = session.get("user_id")
    if role == "admin":
        return AdminAccount.query.get(identifier)
    if role == "user":
        return ClientAccount.query.get(identifier)
    return None


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        admin = get_current_admin()
        if not admin:
            return jsonify({"error": "Unauthorized"}), 401
        g.current_admin = admin
        try:
            return fn(*args, **kwargs)
        finally:
            g.pop("current_admin", None)

    return wrapper


def user_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user or session.get("role") != "user":
            return jsonify({"error": "Unauthorized"}), 401
        g.current_user = user
        try:
            return fn(*args, **kwargs)
        finally:
            g.pop("current_user", None)

    return wrapper


def _admin_upload_limit_key():
    admin = getattr(g, "current_admin", None)
    if admin and getattr(admin, "id", None):
        return f"admin:{admin.id}"
    return get_remote_address()


def _client_upload_limit_key():
    user = getattr(g, "current_user", None)
    if user and getattr(user, "id", None):
        return f"user:{user.id}"
    return get_remote_address()


def log_admin_activity(admin: AdminAccount, action: str, details: str | None = None, ip_address: str | None = None):
    if not admin:
        return
    log = AdminActivityLog(admin=admin, action=action, details=details, ip_address=ip_address)
    db.session.add(log)


@api_bp.before_app_request
def enforce_csrf_protection():
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    endpoint = request.endpoint or ""
    if endpoint in CSRF_EXEMPT_ENDPOINTS:
        return
    token = session.get("csrf_token")
    header_token = request.headers.get("X-CSRF-Token")
    if not token or not header_token or not hmac.compare_digest(token, header_token):
        return jsonify({"error": "Invalid or missing CSRF token."}), 400


@api_bp.before_app_request
def require_json_object():
    """Every endpoint reads fields from an object; a bare list or string would crash it."""
    if request.endpoint == "api.stripe_webhook" or not request.is_json:
        return
    payload = request.get_json(silent=True)
    if payload is not None and not isinstance(payload, dict):
        return jsonify({"error": "The request body must be a JSON object."}), 400


@api_bp.errorhandler(RequestEntityTooLarge)
def handle_large_upload(_: RequestEntityTooLarge):
    return jsonify({"error": "Image is too large. Max size is 10MB."}), 413


@api_bp.errorhandler(RateLimitExceeded)
def handle_rate_limit(exc: RateLimitExceeded):
    message = exc.description or UPLOAD_RATE_LIMIT_MESSAGE
    return jsonify({"error": message}), 429


def load_json_setting(key: str, default):
    setting = SystemSetting.query.filter_by(key=key).first()
    if not setting or setting.value is None:
        return default
    try:
        return json.loads(setting.value)
    except (TypeError, json.JSONDecodeError):
        return default


def upsert_json_setting(key: str, value, *, description: str | None = None) -> SystemSetting:
    setting = SystemSetting.query.filter_by(key=key).first()
    if not setting:
        setting = SystemSetting(key=key, description=description, value=json.dumps(value))
        db.session.add(setting)
    else:
        setting.value = json.dumps(value)
        if description and description != setting.description and not setting.description:
            setting.description = description
    return setting


def _parse_pagination(default_per_page: int = 24):
    page = request.args.get("page", type=int) or 1
    per_page = request.args.get("per_page", type=int) or default_per_page
    page = page if page > 0 else 1
    per_page = max(1, min(per_page, 100))
    return page, per_page
