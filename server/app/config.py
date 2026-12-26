import os
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict

from flask import Flask
from flask_sqlalchemy import SQLAlchemy

_DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "melodi_nails_dev.db"
_DEFAULT_POOL_RECYCLE_SECONDS = 600
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 10

# Publicly known (it is in the repository), so it may never sign real sessions.
DEFAULT_DEV_SECRET_KEY = "dev-secret-key"

db = SQLAlchemy()


def _int_from_env(name: str, default: int) -> int:
    """Attempt to parse an integer environment variable."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _engine_defaults(app: Flask) -> Dict[str, Any]:
    """Return the engine option defaults aligned with deployment repo."""
    # Flask-SQLAlchemy only sets `engine_options` after the extension initialises,
    # so default to an empty mapping when the attribute is absent during startup.
    options = dict(getattr(db, "engine_options", {}) or {})
    options.update(app.config.get("SQLALCHEMY_ENGINE_OPTIONS", {}))

    if not options.get("pool_pre_ping"):
        options["pool_pre_ping"] = True
    if "pool_recycle" not in options:
        options["pool_recycle"] = _int_from_env("SQLALCHEMY_POOL_RECYCLE", _DEFAULT_POOL_RECYCLE_SECONDS)
    if "pool_timeout" not in options:
        timeout = os.getenv("SQLALCHEMY_POOL_TIMEOUT")
        if timeout:
            try:
                options["pool_timeout"] = int(timeout)
            except ValueError:
                app.logger.warning(
                    "Invalid SQLALCHEMY_POOL_TIMEOUT=%r. Falling back to driver default.",
                    timeout,
                )
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("postgres"):
        # Without a limit, an unreachable database ties up every worker until the
        # TCP timeout and takes the static pages down with it.
        connect_args = dict(options.get("connect_args") or {})
        connect_args.setdefault(
            "connect_timeout", _int_from_env("DATABASE_CONNECT_TIMEOUT", _DEFAULT_CONNECT_TIMEOUT_SECONDS)
        )
        options["connect_args"] = connect_args
    return options


def is_deployed(app: Flask) -> bool:
    """True on a real deployment: Render sets RENDER; FLASK_ENV may be left unset there."""
    return bool(os.getenv("RENDER")) or app.config.get("FLASK_ENV") == "production"


def _resolve_database_uri(app: Flask) -> str:
    """Determine the database URI, preferring DATABASE_URI and warning on legacy vars."""
    uri = os.getenv("DATABASE_URI")
    if uri:
        return uri

    legacy_uri = os.getenv("DATABASE_URL")
    if legacy_uri:
        app.logger.warning(
            "DATABASE_URL is deprecated; rename this variable to DATABASE_URI."
        )
        return legacy_uri

    # Local SQLite only when development is set explicitly (an unset FLASK_ENV does
    # not count) and never on Render, where the file would vanish on redeploy.
    flask_env = (os.getenv("FLASK_ENV") or "").strip().lower()
    if flask_env == "development" and not os.getenv("RENDER"):
        app.logger.warning(
            "DATABASE_URI is not set; FLASK_ENV=development so using local SQLite at %s.",
            _DEFAULT_DB_PATH,
        )
        return f"sqlite:///{_DEFAULT_DB_PATH}"

    # Anywhere else a missing variable must stop startup instead of silently
    # pointing the app at some other database.
    raise RuntimeError(
        "DATABASE_URI is not set. Set DATABASE_URI (or the legacy DATABASE_URL) to the "
        "app's database URL. A local SQLite fallback is only used when "
        "FLASK_ENV=development is set explicitly and the app is not running on Render."
    )


def configure_app(app: Flask) -> SQLAlchemy:
    """
    Apply database settings, ensure SQLAlchemy engine defaults, and initialise the extension.
    Mirrors the bootstrap pattern used in the t3-full-stack-deployed project.
    """
    app.config["SQLALCHEMY_DATABASE_URI"] = _resolve_database_uri(app)
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config.setdefault("JSON_SORT_KEYS", False)
    app.config["FLASK_ENV"] = os.getenv("FLASK_ENV", "development")
    app.config["SECRET_KEY"] = (os.getenv("SECRET_KEY") or "").strip() or DEFAULT_DEV_SECRET_KEY
    app.config["IDENTITY_ENCRYPTION_KEY"] = os.getenv("IDENTITY_ENCRYPTION_KEY")
    app.secret_key = app.config["SECRET_KEY"]

    if is_deployed(app) and app.config["SECRET_KEY"] == DEFAULT_DEV_SECRET_KEY:
        raise RuntimeError(
            "SECRET_KEY must be configured on deployed environments: the default is public, "
            "so anyone could forge an admin session."
        )

    # Assign rather than setdefault(): Flask already defines these keys, so
    # setdefault() silently keeps Flask's own (weaker) defaults.
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    secure_env = os.getenv("SESSION_COOKIE_SECURE")
    if secure_env is None:
        secure_cookie = is_deployed(app)
    else:
        secure_cookie = secure_env.lower() in {"1", "true", "yes"}
    app.config["SESSION_COOKIE_SECURE"] = secure_cookie

    # Lax, not Strict: customers come back from Stripe and from email links.
    app.config["SESSION_COOKIE_SAMESITE"] = os.getenv("SESSION_COOKIE_SAMESITE") or "Lax"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=_int_from_env("SESSION_LIFETIME_DAYS", 7))

    engine_options = _engine_defaults(app)
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options

    uploads_dir = Path(os.getenv("UPLOAD_FOLDER", Path(__file__).resolve().parent.parent / "uploads"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    app.config["UPLOAD_FOLDER"] = str(uploads_dir)

    # Upload size ceiling — can be overridden via .env
    max_upload_bytes = _int_from_env("R2_UPLOAD_MAX_BYTES", 10 * 1024 * 1024)
    # Booking photos travel as base64 inside JSON, a third larger than the file, so
    # the request ceiling leaves room for that plus the rest of the form.
    app.config["MAX_CONTENT_LENGTH"] = max_upload_bytes * 4 // 3 + 1024 * 1024

    # Cloudflare R2 / S3-compatible storage
    # R2_* vars take precedence; UPLOADS_S3_* are kept for backwards compatibility.
    app.config["UPLOADS_S3_BUCKET"] = os.getenv("R2_BUCKET") or os.getenv("UPLOADS_S3_BUCKET")
    app.config["UPLOADS_S3_REGION"] = os.getenv("R2_REGION") or os.getenv("UPLOADS_S3_REGION") or "auto"
    app.config["UPLOADS_S3_PREFIX"] = os.getenv("UPLOADS_S3_PREFIX", "uploads")
    # R2 endpoint URL (e.g. https://<account_id>.r2.cloudflarestorage.com)
    app.config["UPLOADS_S3_ENDPOINT_URL"] = os.getenv("R2_ENDPOINT_URL") or os.getenv("UPLOADS_S3_ENDPOINT_URL")
    # R2 credentials (separate from general AWS creds so they don't conflict)
    app.config["UPLOADS_S3_ACCESS_KEY_ID"] = os.getenv("R2_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID")
    app.config["UPLOADS_S3_SECRET_ACCESS_KEY"] = os.getenv("R2_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY")
    # Public base URL for gallery images (publicly readable objects only).
    # Private appointment assets are served through the Flask proxy — leave this blank for them.
    app.config["UPLOADS_PUBLIC_BASE_URL"] = os.getenv("R2_PUBLIC_BASE_URL") or os.getenv("UPLOADS_PUBLIC_BASE_URL")
    # R2 does NOT support ACLs — keep this empty so boto3 doesn't send the ACL header.
    app.config["UPLOADS_S3_ACL"] = os.getenv("UPLOADS_S3_ACL", "")
    # Presigned URL TTL in seconds (used for admin download links to private objects)
    app.config["UPLOADS_SIGNED_URL_TTL"] = _int_from_env("R2_SIGNED_URL_TTL_SECONDS", 900)

    app.config["STRIPE_SECRET_KEY"] = os.getenv("STRIPE_SECRET_KEY")
    app.config["STRIPE_PUBLISHABLE_KEY"] = os.getenv("STRIPE_PUBLISHABLE_KEY")
    app.config["STRIPE_WEBHOOK_SECRET"] = os.getenv("STRIPE_WEBHOOK_SECRET")
    app.config["STRIPE_CURRENCY"] = (os.getenv("STRIPE_CURRENCY") or "USD").upper()
    app.config["STRIPE_COUNTRY_CODE"] = (os.getenv("STRIPE_COUNTRY_CODE") or "US").upper()
    if app.config["FLASK_ENV"] == "production":
        app.config["STRIPE_FAKE_PAYMENTS"] = False
    else:
        fake_flag = os.getenv("STRIPE_FAKE_PAYMENTS")
        if fake_flag is None:
            app.config["STRIPE_FAKE_PAYMENTS"] = True
        else:
            app.config["STRIPE_FAKE_PAYMENTS"] = fake_flag.strip().lower() in {"1", "true", "yes", "y"}

    app.config["MAILGUN_DOMAIN"] = os.getenv("MAILGUN_DOMAIN")
    app.config["MAILGUN_API_KEY"] = os.getenv("MAILGUN_API_KEY")
    app.config["MAILGUN_FROM"] = os.getenv("MAILGUN_FROM") or os.getenv("MAILGUN_FROM_EMAIL")
    app.config["INTERNAL_BOOKING_NOTIFICATION_EMAIL"] = os.getenv(
        "INTERNAL_BOOKING_NOTIFICATION_EMAIL", "nailsmelodi@gmail.com"
    )
    app.config["CLIENT_BASE_URL"] = os.getenv("CLIENT_BASE_URL")
    app.config["BRAND_NAME"] = os.getenv("BRAND_NAME", "Melodi Nails")
    app.config["EMAIL_LOGO_URL"] = os.getenv("EMAIL_LOGO_URL")
    app.config["BOOKING_LOCATION_NAME"] = os.getenv("BOOKING_LOCATION_NAME") or app.config["BRAND_NAME"]

    db.init_app(app)

    return db
