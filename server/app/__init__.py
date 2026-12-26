import os
from pathlib import Path

import click
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from flask_migrate import Migrate, stamp
from dotenv import load_dotenv
from sqlalchemy import func
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from werkzeug.exceptions import InternalServerError
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import configure_app, db
from .extensions import limiter
from .schema_sync import register_schema_sync

migrate = Migrate()

# Absolute so `flask db upgrade` and the automatic schema sync work from any cwd.
MIGRATIONS_DIR = str(Path(__file__).resolve().parent.parent / "migrations")


# Render puts Cloudflare and its own router in front of the app, so the customer's
# address is the second-to-last X-Forwarded-For entry.
RENDER_PROXY_HOPS = 2


def _trust_proxy_headers(app: Flask) -> None:
    """Read the real client IP and scheme from the hosting proxy's headers.

    Without this every visitor shares the proxy's address (and its rate limits),
    and URLs built from the request are http://. Off by default outside Render,
    where nothing strips forged X-Forwarded-* headers.
    """
    default_hops = RENDER_PROXY_HOPS if os.getenv("RENDER") else 0
    raw = (os.getenv("TRUSTED_PROXY_HOPS") or "").strip()
    try:
        hops = int(raw) if raw else default_hops
    except ValueError:
        app.logger.warning("Invalid TRUSTED_PROXY_HOPS=%r; using %s.", raw, default_hops)
        hops = default_hops
    if hops > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=1, x_host=0)


def _register_failure_handlers(app: Flask) -> None:
    """Answer /api failures with JSON the client can show, never an HTML error page."""

    def _database_unavailable(error):
        app.logger.error("Database unavailable while serving %s: %s", request.path, error)
        db.session.rollback()
        response = jsonify(
            {
                "error": "Our booking system is temporarily unavailable. Please try again in a few minutes.",
                "code": "service_unavailable",
            }
        )
        response.status_code = 503
        response.headers["Retry-After"] = "60"
        return response

    for exception in (OperationalError, InterfaceError, PoolTimeoutError):
        app.register_error_handler(exception, _database_unavailable)

    @app.errorhandler(InternalServerError)
    def _internal_error(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Something went wrong. Please try again.", "code": "internal_error"}), 500
        return error


def create_app():
    load_dotenv()
    client_dist = Path(__file__).resolve().parent.parent.parent / "client" / "dist"
    static_folder = str(client_dist)

    app = Flask(
        __name__,
        static_url_path="",
        static_folder=static_folder,
        template_folder=static_folder,
    )
    app.config["CLIENT_DIST_PATH"] = static_folder
    app.config["CLIENT_BUILD_PRESENT"] = client_dist.exists()
    if not client_dist.exists():
        app.logger.warning(
            "Client build directory %s not found. API will work but SPA routes will 404 until built.",
            static_folder,
        )

    configure_app(app)
    _trust_proxy_headers(app)
    _register_failure_handlers(app)
    app.config.setdefault("RATELIMIT_STORAGE_URI", os.getenv("RATELIMIT_STORAGE_URI", "memory://"))
    limiter.init_app(app)
    migrate.init_app(app, db, directory=MIGRATIONS_DIR)

    from .routes import api_bp

    CORS(
        app,
        resources={
            r"/api/*": {
                "origins": [
                    "http://127.0.0.1:5173",
                    "http://localhost:5173",
                ]
            }
        },
        supports_credentials=True,
    )

    if os.getenv("FLASK_RUN_CREATE_ALL", "").lower() in {"1", "true", "yes"}:
        with app.app_context():
            db.create_all()

    # A deploy whose start command skips `flask db upgrade` must not leave the
    # schema behind the code: pending migrations are applied before the first request.
    register_schema_sync(app, MIGRATIONS_DIR)

    app.register_blueprint(api_bp)

    @app.after_request
    def _cache_hashed_assets(response):
        # Vite puts a content hash in every /assets/ filename: a new build means a
        # new URL, so these can be cached forever. index.html must stay uncached.
        if request.path.startswith("/assets/") and response.status_code in {200, 304}:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    def _serve_client_asset(path: str):
        static_dir = app.static_folder
        if not static_dir:
            app.logger.error("CLIENT_DIST_PATH is not configured; failing over with 404")
            return None

        build_path = Path(static_dir)
        if not build_path.exists():
            app.logger.warning("Client build folder %s missing; cannot serve %s", static_dir, path)
            return None

        normalized_path = path.strip("/")
        if normalized_path:
            candidate = build_path / normalized_path
            if candidate.exists() and candidate.is_file():
                return send_from_directory(static_dir, normalized_path)
            # If the requested path looks like a direct asset (contains a dot) we should not
            # fall back to index.html because browsers expect an actual file for such requests.
            if "." in Path(normalized_path).name:
                return None

        index_file = build_path / "index.html"
        if not index_file.exists():
            app.logger.error("index.html not found in %s; cannot serve SPA shell for %s", static_dir, path)
            return None

        return send_from_directory(static_dir, "index.html")

    @app.route("/.well-known/apple-developer-merchantid-domain-association")
    def _apple_pay_domain_association():
        association_dir = Path(__file__).resolve().parent / "static" / ".well-known"
        association_file = association_dir / "apple-developer-merchantid-domain-association"
        if not association_file.exists():
            app.logger.warning("Apple Pay domain association file %s missing", association_file)
            return {"error": "domain_association_missing"}, 404
        return send_from_directory(str(association_dir), association_file.name)

    @app.route("/", defaults={"path": ""})
    @app.route("/<path:path>")
    def _spa_fallback(path: str):
        if path.startswith("api/"):
            return {"error": "Not Found"}, 404

        response = _serve_client_asset(path)
        if response is not None:
            return response
        return {"error": "client_build_missing"}, 404

    @app.errorhandler(404)
    def _spa_handle_404(error):
        if request.path.startswith("/api/") or request.path == "/api":
            return error
        # Preserve 404s for HTTP methods other than safe navigations.
        if request.method not in {"GET", "HEAD"}:
            return error

        response = _serve_client_asset(request.path)
        if response is not None:
            # On HEAD requests Flask expects an empty response body, so we mutate the response.
            if request.method == "HEAD":
                response.set_data(b"")
            return response

        return error

    @app.cli.command("init-db")
    def init_db():
        """Create every table in an empty database and mark all migrations as applied.

        The migrations start from tables that already exist, so they cannot build a
        database from nothing.
        """
        if sa_inspect(db.engine).get_table_names():
            raise click.ClickException("The database already has tables. Run `flask --app wsgi db upgrade` instead.")
        db.create_all()
        stamp(directory=MIGRATIONS_DIR)
        click.echo("Created all tables.")

    @app.cli.command("set-admin-password")
    @click.argument("email")
    @click.password_option()
    def set_admin_password(email: str, password: str):
        """Change an admin's password. It is asked for, so it never lands in shell history."""
        from .models import AdminAccount
        from .routes.base import PASSWORD_MIN_LENGTH

        if len(password) < PASSWORD_MIN_LENGTH:
            raise click.ClickException(f"Use at least {PASSWORD_MIN_LENGTH} characters.")
        admin = AdminAccount.query.filter(func.lower(AdminAccount.email) == email.strip().lower()).first()
        if not admin:
            raise click.ClickException("No admin has that email.")
        admin.set_password(password)
        db.session.commit()
        click.echo("Password changed.")

    @app.cli.command("optimize-uploads")
    @click.option("--max-edge", default=1600, show_default=True, type=int, help="Maximum image edge (px) when optimizing.")
    def optimize_uploads(max_edge: int):
        """
        Compress and downscale stored uploads in-place (database + local upload folder).
        Useful to shrink legacy assets after deploying image optimization.
        """
        from .models import StoredUpload
        from .routes.media import _get_upload_root, _optimize_image_bytes

        upload_dir = _get_upload_root()
        optimized = 0
        skipped = 0
        failed = 0

        for upload in StoredUpload.query.yield_per(50):
            original_bytes = upload.data or b""
            optimized_bytes, content_type = _optimize_image_bytes(
                original_bytes,
                upload.filename,
                upload.content_type,
                max_edge=max_edge,
            )
            if optimized_bytes is None:
                failed += 1
                continue
            if optimized_bytes != original_bytes or (content_type and content_type != upload.content_type):
                upload.data = optimized_bytes
                if content_type:
                    upload.content_type = content_type
                optimized += 1
                file_path = upload_dir / upload.filename
                try:
                    file_path.write_bytes(optimized_bytes)
                except OSError:
                    failed += 1
            else:
                skipped += 1

        db.session.commit()
        click.echo(f"Optimized: {optimized}, unchanged: {skipped}, failed: {failed}")

    return app


# Expose a module-level Flask application so Gunicorn can import `app:app`
# even when the Procfile or hosting platform still references that target.
app = create_app()
