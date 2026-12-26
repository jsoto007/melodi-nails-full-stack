"""Keep every test off real services.

Importing the ``app`` package builds an app and loads ``.env``, which only fills
variables that are not set yet. So every variable that could reach a real
database, mailbox, bucket or Stripe account is pinned here, before any import.
"""
import os
import tempfile

os.environ["DATABASE_URI"] = "sqlite+pysqlite:///:memory:"
for _name in (
    "DATABASE_URL",
    "RENDER",
    "FLASK_ENV",
    "CLIENT_BASE_URL",
    "TRUSTED_PROXY_HOPS",
    "MAILGUN_DOMAIN",
    "MAILGUN_API_KEY",
    "R2_BUCKET",
    "R2_ENDPOINT_URL",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_PUBLIC_BASE_URL",
    "UPLOADS_S3_BUCKET",
    "UPLOADS_S3_ENDPOINT_URL",
    "UPLOADS_PUBLIC_BASE_URL",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "STRIPE_SECRET_KEY",
    "STRIPE_PUBLISHABLE_KEY",
    "STRIPE_WEBHOOK_SECRET",
):
    os.environ[_name] = ""
os.environ["UPLOAD_FOLDER"] = tempfile.mkdtemp(prefix="melodi-test-uploads-")

import pytest  # noqa: E402
from sqlalchemy import event  # noqa: E402

POSTGRES_URI = os.getenv("TEST_POSTGRES_URI")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not POSTGRES_URI, reason="set TEST_POSTGRES_URI to a LOCAL scratch database"))])
def api_app(request, monkeypatch):
    """The app on an empty database, with payments on and foreign keys enforced."""
    from app import create_app
    from app.config import db
    from app.extensions import limiter

    if request.param == "postgres":
        assert any(host in POSTGRES_URI for host in ("@localhost", "@127.0.0.1")), "refusing a remote database"
        monkeypatch.setenv("DATABASE_URI", POSTGRES_URI)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("AUTO_MIGRATE", "0")
    monkeypatch.setattr(limiter, "enabled", False)  # its counts would carry over between tests
    app = create_app()
    app.config.update(TESTING=True)
    monkeypatch.setattr(limiter, "enabled", False)
    with app.app_context():
        if request.param == "sqlite":
            event.listen(db.engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        db.drop_all()
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


@pytest.fixture()
def outbox(monkeypatch):
    """Every email the app tries to send, instead of sending it."""
    import app.emails as emails

    sent = []
    for module in vars(emails).values():
        if hasattr(module, "mailgun_send"):
            monkeypatch.setattr(module, "mailgun_send", lambda **message: sent.append(message) or True)
    return sent
