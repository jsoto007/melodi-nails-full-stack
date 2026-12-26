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
