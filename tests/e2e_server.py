"""The real app on a throwaway database, with Stripe and email replaced by fakes.

Started by client/playwright.config.js. Never touches a real service.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "tests")]
import conftest  # noqa: E402,F401  (blanks every key that could reach a real service)

folder = tempfile.mkdtemp(prefix="melodi-e2e-")
PORT = int(os.environ.get("E2E_PORT", "5055"))
os.environ.update(
    DATABASE_URI=f"sqlite+pysqlite:///{folder}/e2e.db",
    SECRET_KEY="e2e-secret",
    STRIPE_SECRET_KEY="sk_test_e2e",
    STRIPE_PUBLISHABLE_KEY="pk_test_e2e",
    RATELIMIT_ENABLED="0",
    AUTO_MIGRATE="0",
    CLIENT_BASE_URL=f"http://127.0.0.1:{PORT}",
)

import stripe  # noqa: E402
from helpers import make_admin, make_appointment, make_client, make_service  # noqa: E402

import app.emails as emails  # noqa: E402
from app import create_app  # noqa: E402
from app.config import db  # noqa: E402
from app.extensions import limiter  # noqa: E402
from app.models import AppointmentAsset  # noqa: E402

sessions: dict[str, dict] = {}
outbox: list[dict] = []


def _create(**kwargs):
    session_id = f"cs_test_{len(sessions) + 1}"
    sessions[session_id] = {
        "id": session_id,
        "client_secret": f"{session_id}_secret",
        "status": "open",
        "payment_status": "unpaid",
        "amount_total": kwargs["line_items"][0]["price_data"]["unit_amount"],
        "currency": "usd",
        "metadata": kwargs["metadata"],
    }
    return sessions[session_id]


def _expire(session_id):
    if sessions[session_id]["status"] != "open":
        raise stripe.error.InvalidRequestError("Only open sessions can be expired.", None)
    sessions[session_id]["status"] = "expired"


stripe.checkout.Session.create = _create
stripe.checkout.Session.expire = _expire
stripe.checkout.Session.retrieve = lambda session_id: sessions[session_id]
for module in vars(emails).values():
    if hasattr(module, "mailgun_send"):
        module.mailgun_send = lambda **message: outbox.append(message) or True

limiter.enabled = False
app = create_app()
limiter.enabled = False


@app.post("/api/_e2e/pay/<session_id>")
def pay(session_id):
    sessions[session_id].update(status="complete", payment_status="paid")
    return {}


@app.get("/api/_e2e/outbox")
def read_outbox():
    return [{"to": str(message.get("to")), "subject": message["subject"], "text": message["text"]} for message in outbox]


from app.routes.base import CSRF_EXEMPT_ENDPOINTS  # noqa: E402

CSRF_EXEMPT_ENDPOINTS.add("pay")

with app.app_context():
    db.create_all()
    make_admin("admin@e2e.test", "admin-password")
    ana = make_client("ana@e2e.test", "client-password", last_name="Diaz")
    # Booked long ago for today, then more than one page of later bookings.
    today = datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None, hour=20, minute=0, second=0, microsecond=0)
    make_appointment(today, guest_name="Early Bird", created_at=today - timedelta(days=200))
    for days in range(30):
        make_appointment(today - timedelta(days=400 + days))
    visit = make_appointment(today - timedelta(days=500), client_id=ana.id, created_at=today - timedelta(days=510))
    db.session.add(AppointmentAsset(appointment_id=visit.id, kind="note", note_text="Almond shape, short"))
    db.session.commit()
    make_service(name="Classic manicure", category="Manicure", price_cents=5000)
    make_service(name="Gel pedicure", category="Pedicure", price_cents=6000)
    make_service(name="Nail art", category="Add-ons", duration_minutes=60, price_cents=2000)

app.run(port=PORT, threaded=True)
