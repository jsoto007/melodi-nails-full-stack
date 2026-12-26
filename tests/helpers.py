"""Shared pieces for the API tests."""
from datetime import datetime, timedelta
from uuid import uuid4

from app.config import db
from app.models import AdminAccount, ClientAccount, SessionOption, TattooAppointment

CSRF = {"X-CSRF-Token": "csrf-token"}


class Api:
    """A browser with a valid CSRF token, optionally signed in."""

    def __init__(self, app, **session_values):
        self.browser = app.test_client()
        with self.browser.session_transaction() as state:
            state["csrf_token"] = "csrf-token"
            state.update(session_values)

    def __getattr__(self, method):
        def send(url, **kwargs):
            # Signing in replaces the token, so read the current one like the site does.
            with self.browser.session_transaction() as state:
                headers = {"X-CSRF-Token": state.get("csrf_token", "")}
            return getattr(self.browser, method)(url, headers={**headers, **kwargs.pop("headers", {})}, **kwargs)

        return send


def make_admin(email="admin@example.com", password="admin-password"):
    admin = AdminAccount(name="Mel", email=email)
    admin.set_password(password)
    db.session.add(admin)
    db.session.commit()
    return admin


def make_client(email="ana@example.com", password="client-password", **values):
    account = ClientAccount(**{"first_name": "Ana", "last_name": "Diaz", "email": email, "phone": "555", "role": "user", **values})
    if password:
        account.set_password(password)
    db.session.add(account)
    db.session.commit()
    return account


def make_service(**values):
    option = SessionOption(**{"name": "Manicure", "category": "Hands", "duration_minutes": 60, "price_cents": 5000, **values})
    db.session.add(option)
    db.session.commit()
    return option


def open_day(hour=11, days=2):
    """A future time on a day the studio opens (it is closed on Sundays by default)."""
    day = datetime.utcnow() + timedelta(days=days)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


def make_appointment(start, **values):
    appointment = TattooAppointment(**{
        "reference_code": f"REF-{uuid4().hex[:8]}", "status": "confirmed", "guest_name": "Guest",
        "guest_email": "guest@example.com", "duration_minutes": 60, "scheduled_start": start, **values,
    })
    db.session.add(appointment)
    db.session.commit()
    return appointment
