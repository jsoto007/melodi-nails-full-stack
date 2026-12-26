"""Outage handling, session secrets, account safety and checkout slot holds."""
import os
import threading
from datetime import datetime, timedelta

import pytest
import stripe
from sqlalchemy import text
from sqlalchemy.exc import OperationalError


from app import create_app, schema_sync
from app.config import DEFAULT_DEV_SECRET_KEY, db
from app.extensions import limiter
from app.models import (
    AdminAccount,
    AppointmentAsset,
    BookingDraft,
    ClientAccount,
    GalleryItem,
    SessionOption,
    StoredUpload,
    TattooAppointment,
    TattooCategory,
)

CSRF = {"X-CSRF-Token": "csrf-token"}


def _env(monkeypatch, uri="sqlite+pysqlite:///:memory:"):
    monkeypatch.setenv("DATABASE_URI", uri)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_123")
    monkeypatch.setenv("MAILGUN_API_KEY", "")
    monkeypatch.setenv("RATELIMIT_ENABLED", "0")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    for name in ("RENDER", "FLASK_ENV", "TRUSTED_PROXY_HOPS", "CLIENT_BASE_URL"):
        monkeypatch.setenv(name, "")


@pytest.fixture()
def app(monkeypatch):
    _env(monkeypatch)
    app = create_app()
    app.config.update(TESTING=True)
    monkeypatch.setattr(limiter, "enabled", False)  # its counts would carry over between tests
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return _browser(app)


def _browser(app, **session_values):
    browser = app.test_client()
    with browser.session_transaction() as state:
        state["csrf_token"] = "csrf-token"
        state.update(session_values)
    return browser


def _db_down(*args, **kwargs):
    raise OperationalError("SELECT 1", {}, Exception('connection to "secret-host.example" (10.1.2.3) failed'))


# --- outage behaviour -------------------------------------------------------


def test_api_returns_json_503_when_database_is_down(client, monkeypatch):
    monkeypatch.setattr("sqlalchemy.orm.Session.execute", _db_down)
    response = client.get("/api/testimonials")
    assert response.status_code == 503
    assert response.get_json()["code"] == "service_unavailable"
    assert response.headers["Retry-After"]
    assert "secret-host" not in response.get_data(as_text=True)


def test_health_reports_outage_without_leaking_driver_messages(client, monkeypatch):
    monkeypatch.setattr("sqlalchemy.orm.Session.execute", _db_down)
    response = client.get("/api/payments/health")
    assert response.status_code == 503
    assert response.get_json()["database_reachable"] is False
    body = response.get_data(as_text=True)
    assert "secret-host" not in body and "10.1.2.3" not in body


def test_schema_sync_retries_after_a_failure(app, monkeypatch):
    results = iter([False, True])
    calls = []
    monkeypatch.setattr(schema_sync, "sync_schema", lambda *a: calls.append(1) or next(results))
    clock = {"now": 1000.0}
    monkeypatch.setattr(schema_sync.time, "monotonic", lambda: clock["now"])
    client = app.test_client()

    client.get("/")  # static pages never wait for the database
    assert len(calls) == 0
    client.get("/api/payments/config")
    client.get("/api/payments/config")
    assert len(calls) == 1  # backing off
    clock["now"] += schema_sync.RETRY_SECONDS
    client.get("/api/payments/config")
    client.get("/api/payments/config")
    assert len(calls) == 2  # succeeded, never runs again


# --- secrets, cookies, proxy ------------------------------------------------


@pytest.mark.parametrize("name,value", [("RENDER", "true"), ("FLASK_ENV", "production")])
@pytest.mark.parametrize("secret", ["", DEFAULT_DEV_SECRET_KEY])
def test_deployed_app_refuses_the_public_secret_key(monkeypatch, name, value, secret):
    _env(monkeypatch)
    monkeypatch.setenv(name, value)
    monkeypatch.setenv("SECRET_KEY", secret)
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app()


def test_render_uses_secure_cookies_real_client_ip_and_https_urls(monkeypatch):
    from flask import request

    from app.emails.base import client_base_url
    from app.routes.checkout import _public_client_base_url

    _env(monkeypatch)
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("SECRET_KEY", "a-real-secret")
    app = create_app()
    assert app.config["SESSION_COOKIE_SECURE"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"

    @app.get("/api/_probe")
    def _probe():
        return {"ip": request.remote_addr, "stripe": _public_client_base_url(), "email": client_base_url()}

    body = app.test_client().get(
        "/api/_probe",
        headers={"Host": "melodinails.com", "X-Forwarded-For": "6.6.6.6, 203.0.113.9, 10.0.0.1"},
    ).get_json()
    assert body == {"ip": "203.0.113.9", "stripe": "https://melodinails.com", "email": "https://melodinails.com"}


def test_request_limit_fits_a_full_size_booking_photo(app, client):
    assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(days=7)
    limit = app.config["MAX_CONTENT_LENGTH"]
    assert limit > 8 * 1024 * 1024 * 4 / 3 + 10_000  # the wizard allows 8 MB images
    response = client.post(
        "/api/payments/stripe/initiate", data=b"x" * (limit + 1), content_type="application/json", headers=CSRF
    )
    assert response.status_code == 413


def test_forwarded_headers_are_ignored_off_render(app):
    from flask import request

    @app.get("/api/_probe")
    def _probe():
        return {"ip": request.remote_addr}

    response = app.test_client().get("/api/_probe", headers={"X-Forwarded-For": "6.6.6.6"})
    assert response.get_json()["ip"] == "127.0.0.1"


def test_identity_values_survive_the_secret_key_rotation(app):
    from app.routes.media import IDENTITY_ENCRYPTION_PREFIX, _fernet_from_secret, decrypt_identity_value

    token = _fernet_from_secret(DEFAULT_DEV_SECRET_KEY).encrypt(b"/api/uploads/id.png").decode()
    app.config["SECRET_KEY"] = "rotated"
    assert decrypt_identity_value(IDENTITY_ENCRYPTION_PREFIX + token) == "/api/uploads/id.png"


# --- accounts and private files ---------------------------------------------


def _free_service():
    option = SessionOption(name="Consultation", category="Free", duration_minutes=60, price_cents=0)
    db.session.add(option)
    db.session.commit()
    return option.id


def _start(days=1, hour=11):
    day = datetime.utcnow() + timedelta(days=days)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


def _victim():
    victim = ClientAccount(first_name="Vic", last_name="Tim", email="vic@example.com", phone="1", role="user")
    victim.set_password("original-password")
    db.session.add(victim)
    db.session.commit()
    return victim.id


def _booking(option_id, **extra):
    return {
        "first_name": "Eve",
        "last_name": "Il",
        "email": "vic@example.com",
        "phone": "555",
        "session_option_id": option_id,
        "scheduled_start": _start().isoformat(),
        **extra,
    }


def test_booking_cannot_reset_an_existing_accounts_password(client):
    victim_id, option_id = _victim(), _free_service()
    response = client.post(
        "/api/appointments",
        json=_booking(option_id, create_account=True, password="attacker-password"),
        headers=CSRF,
    )
    assert response.status_code == 201, response.get_json()
    victim = db.session.get(ClientAccount, victim_id)
    assert victim.check_password("original-password")
    assert not victim.check_password("attacker-password")


def test_booking_rejects_someone_elses_account_id(app, client):
    victim_id, option_id = _victim(), _free_service()
    payload = _booking(option_id, client_account_id=victim_id)
    assert client.post("/api/appointments", json=payload, headers=CSRF).status_code == 400
    owner = _browser(app, role="user", user_id=victim_id)
    assert owner.post("/api/appointments", json=payload, headers=CSRF).status_code == 201


def test_uploads_check_the_asset_belongs_to_the_file(app):
    victim_id = _victim()
    eve = ClientAccount(first_name="Eve", email="eve@example.com", role="user")
    db.session.add(eve)
    db.session.flush()
    mine = AppointmentAsset(kind="inspiration_image", file_url="/api/uploads/eve.png", uploaded_by_client_id=eve.id)
    theirs = AppointmentAsset(kind="inspiration_image", file_url="/api/uploads/vic.png", uploaded_by_client_id=victim_id)
    for asset in (mine, theirs):
        asset.appointment = TattooAppointment(reference_code=asset.file_url[-7:], client_id=asset.uploaded_by_client_id, status="pending")
    db.session.add_all([mine, theirs, *(
        StoredUpload(filename=n, data=b"x", content_type="image/png") for n in ("eve.png", "vic.png")
    )])
    db.session.commit()

    browser = _browser(app, role="user", user_id=eve.id)
    assert browser.get(f"/api/uploads/vic.png?asset={mine.id}").status_code == 404
    own = browser.get(f"/api/uploads/eve.png?asset={mine.id}")
    assert own.status_code == 200
    assert own.headers["Cache-Control"] == "private, no-store"


def test_unpublished_gallery_items_are_admin_only(app, client):
    category = TattooCategory(name="Nails")
    admin = AdminAccount(name="A", email="a@example.com")
    admin.set_password("admin-password")
    db.session.add_all([admin, GalleryItem(category=category, image_url="/x.png", alt="x", is_published=False, uploaded_by=admin)])
    db.session.commit()
    url = "/api/gallery?include_unpublished=true"
    assert client.get(url).get_json()["meta"]["total"] == 0
    assert _browser(app, role="admin", user_id=admin.id).get(url).get_json()["meta"]["total"] == 1


# --- payments ---------------------------------------------------------------


@pytest.fixture()
def fake_stripe(monkeypatch):
    state = {"created": [], "expired": [], "lock": threading.Lock()}

    def create(**kwargs):
        with state["lock"]:
            state["created"].append(kwargs)
            number = len(state["created"])
        return {"id": f"cs_{number}", "client_secret": f"secret_{number}"}

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.create", create)
    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.expire", lambda sid: state["expired"].append(sid))
    return state


def _paid_service():
    option = SessionOption(name="Manicure", category="Hands", duration_minutes=60, price_cents=5000)
    db.session.add(option)
    db.session.commit()
    return option.id


def _initiate(browser, option_id, email, start, **extra):
    return browser.post(
        "/api/payments/stripe/initiate",
        json={
            "first_name": "T", "last_name": "C", "email": email, "phone": "555",
            "session_option_ids": [option_id], "scheduled_start": start.isoformat(), **extra,
        },
        headers=CSRF,
    )


def _slots(browser, option_id, start):
    url = f"/api/availability?date={start.date().isoformat()}&session_option_ids={option_id}"
    return {slot["start"] for slot in browser.get(url).get_json()["slots"]}


def test_webhook_without_a_secret_is_refused(app, client):
    app.config["STRIPE_WEBHOOK_SECRET"] = ""
    response = client.post("/api/payments/stripe/webhook", json={"type": "checkout.session.completed"})
    assert response.status_code == 503


def test_checkout_holds_the_slot_for_everyone_else(app, fake_stripe):
    option_id, start = _paid_service(), _start()
    ana, bea = _browser(app), _browser(app)
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == 200

    assert start.isoformat() not in _slots(bea, option_id, start)
    assert start.isoformat() in _slots(ana, option_id, start)  # going back still shows the choice
    blocked = _initiate(bea, option_id, "bea@example.com", start)
    assert blocked.status_code == 400
    assert blocked.get_json()["errors"][0]["field"] == "scheduled_start"

    held_for = BookingDraft.query.one().expires_at - datetime.utcnow()
    assert timedelta(minutes=9) < held_for <= timedelta(minutes=10)
    _lapse_holds()
    assert start.isoformat() in _slots(bea, option_id, start)
    assert _initiate(bea, option_id, "bea@example.com", start).status_code == 200
    assert fake_stripe["expired"] == ["cs_1"]  # Ana's page can no longer be paid


def _lapse_holds():
    BookingDraft.query.update({
        BookingDraft.created_at: datetime.utcnow() - timedelta(minutes=11),
        BookingDraft.expires_at: datetime.utcnow() - timedelta(minutes=1),
    })
    db.session.commit()


def _admin_browser(app):
    admin = AdminAccount(name="A", email="a@example.com")
    admin.set_password("admin-password")
    db.session.add(admin)
    db.session.commit()
    return _browser(app, role="admin", user_id=admin.id)


def _take_slot(how, app, start):
    """Someone else takes the time, through each of the ways to book one."""
    if how == "checkout":
        return _initiate(_browser(app), _paid_service(), "bea@example.com", start)
    if how == "free":
        return _browser(app).post(
            "/api/appointments", json=_booking(_free_service(), email="bea@example.com"), headers=CSRF
        )
    admin = _admin_browser(app)
    guest = {"guest_name": "Bea", "guest_email": "bea@example.com", "duration_minutes": 60}
    if how == "admin_create":
        return admin.post("/api/admin/appointments", json={**guest, "scheduled_start": start.isoformat()}, headers=CSRF)
    other = TattooAppointment(reference_code="APT-M", scheduled_start=_start(hour=15), duration_minutes=60, status="confirmed")
    db.session.add(other)
    db.session.commit()
    return admin.patch(f"/api/admin/appointments/{other.id}", json={"scheduled_start": start.isoformat()}, headers=CSRF)


EVERY_BOOKING_PATH = pytest.mark.parametrize("how", ["checkout", "free", "admin_create", "admin_move"])


def _lapsed_checkout(app, start):
    assert _initiate(_browser(app), _paid_service(), "ana@example.com", start).status_code == 200
    _lapse_holds()


@EVERY_BOOKING_PATH
def test_taking_a_lapsed_slot_closes_the_old_checkout_first(app, fake_stripe, how):
    start = _start()
    _lapsed_checkout(app, start)
    assert _take_slot(how, app, start).status_code in (200, 201)
    assert fake_stripe["expired"] == ["cs_1"]


@EVERY_BOOKING_PATH
def test_lapsed_slot_that_was_paid_after_all_is_not_given_away(app, fake_stripe, monkeypatch, how):
    start = _start()
    _lapsed_checkout(app, start)
    _refuse_to_expire(monkeypatch, "complete")
    assert _take_slot(how, app, start).status_code in (400, 409)
    assert BookingDraft.query.count() == 1 and len(fake_stripe["created"]) == 1
    assert TattooAppointment.query.filter_by(scheduled_start=start).count() == 0
    assert start.isoformat() not in _slots(_browser(app), _paid_service(), start)  # reserved again


@EVERY_BOOKING_PATH
def test_lapsed_slot_is_not_given_away_while_stripe_cannot_be_reached(app, fake_stripe, monkeypatch, how):
    start = _start()
    _lapsed_checkout(app, start)

    def unreachable(session_id):
        raise stripe.error.APIConnectionError("down")

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.expire", unreachable)
    assert _take_slot(how, app, start).status_code == 503
    assert TattooAppointment.query.filter_by(scheduled_start=start).count() == 0
    assert BookingDraft.query.count() == 1


def test_closed_checkouts_are_not_asked_about_again(app, fake_stripe):
    start = _start()
    _lapsed_checkout(app, start)
    _take_slot("checkout", app, start)
    newest = BookingDraft.query.filter_by(email="bea@example.com").one()
    newest.created_at = datetime.utcnow() - timedelta(minutes=11)
    newest.expires_at = datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()
    assert _initiate(_browser(app), _paid_service(), "cat@example.com", start).status_code == 200
    assert fake_stripe["expired"] == ["cs_1", "cs_2"]


def test_customer_can_still_pay_after_the_hold_if_nobody_took_the_time(app, fake_stripe, monkeypatch):
    sent = []
    monkeypatch.setattr("app.routes.checkout.send_booking_confirmation_email", lambda *a, **k: True)
    monkeypatch.setattr(
        "app.routes.checkout.send_internal_booking_notification", lambda *a, **k: sent.append(k["schedule_conflict"])
    )
    _lapsed_checkout(app, _start())
    assert _pay(_browser(app), monkeypatch, BookingDraft.query.one()).status_code == 200
    assert sent == [False]


def test_restarting_checkout_closes_the_previous_one(app, fake_stripe):
    option_id, first, second = _paid_service(), _start(hour=11), _start(hour=14)
    ana, bea = _browser(app), _browser(app)
    assert _initiate(ana, option_id, "ana@example.com", first).status_code == 200
    assert _initiate(ana, option_id, "ana@example.com", second).status_code == 200
    assert fake_stripe["expired"] == ["cs_1"]
    slots = _slots(bea, option_id, first)
    assert first.isoformat() in slots and second.isoformat() not in slots


def test_failed_checkout_releases_the_slot_and_hides_stripe_errors(app, client, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start()

    def fail(**kwargs):
        raise stripe.error.AuthenticationError("Invalid API Key provided: sk_live_xx")

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.create", fail)
    response = _initiate(client, option_id, "ana@example.com", start)
    assert response.status_code == 503
    assert "API Key" not in response.get_data(as_text=True)
    assert BookingDraft.query.count() == 0


def _pay(browser, monkeypatch, draft):
    checkout = {
        "id": draft.stripe_session_id, "payment_status": "paid", "status": "complete",
        "amount_total": draft.amount_cents, "currency": "usd", "metadata": {"booking_draft_id": draft.id},
    }
    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.retrieve", lambda sid: checkout)
    return browser.post("/api/payments/stripe/verify-session", json={"session_id": checkout["id"]}, headers=CSRF)


def test_paid_booking_is_kept_and_flagged_when_the_slot_was_taken(app, fake_stripe, monkeypatch):
    sent = []
    monkeypatch.setattr("app.routes.checkout.send_booking_confirmation_email", lambda *a, **k: True)
    monkeypatch.setattr(
        "app.routes.checkout.send_internal_booking_notification", lambda *a, **k: sent.append(k["schedule_conflict"])
    )
    option_id, start = _paid_service(), _start()
    ana, bea = _browser(app), _browser(app)
    _initiate(ana, option_id, "ana@example.com", start)
    first = BookingDraft.query.one()
    # Closed as far as Stripe told us, yet a payment still arrives.
    _lapse_holds()
    _initiate(bea, option_id, "bea@example.com", start)
    second = BookingDraft.query.filter(BookingDraft.email == "bea@example.com").one()

    assert _pay(bea, monkeypatch, second).status_code == 200
    late = _pay(ana, monkeypatch, first)
    assert late.status_code == 200
    assert late.get_json()["payments"][0]["amount_cents"] == 1000  # 20% of $50.00
    assert TattooAppointment.query.count() == 2  # money was taken, so the booking is recorded
    assert sent == [False, True]


def test_conflict_email_tells_the_studio(app, monkeypatch):
    from app.emails import internal_booking_notification as module

    sent = {}
    monkeypatch.setattr(module, "mailgun_send", lambda **kwargs: sent.update(kwargs) or True)
    appointment = TattooAppointment(reference_code="APT-1", scheduled_start=_start(), duration_minutes=60, status="pending")
    with app.test_request_context():
        module.send_internal_booking_notification(
            appointment, charge_amount_cents=1000, session_price_cents=5000,
            booking_fee_percent=20, pay_full_amount=False, schedule_conflict=True,
        )
    assert "TIME CONFLICT" in sent["subject"]
    assert "TIME CONFLICT" in sent["text"] and "TIME CONFLICT" in sent["html"]


def _refuse_to_expire(monkeypatch, status):
    def expire(session_id):
        raise stripe.error.InvalidRequestError("Only open sessions can be expired.", None)

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.expire", expire)
    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.retrieve", lambda sid: {"id": sid, "status": status})


def test_paid_but_unbooked_checkout_is_never_charged_again(app, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start()
    ana = _browser(app)
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == 200
    # Even hours later: an outage can delay the booking well past the hold.
    BookingDraft.query.one().expires_at = datetime.utcnow() - timedelta(hours=5)
    db.session.commit()
    _refuse_to_expire(monkeypatch, "complete")
    again = _initiate(ana, option_id, "ana@example.com", start)
    assert again.status_code == 409
    assert (again.get_json()["code"], again.get_json()["session_id"]) == ("already_paid", "cs_1")
    assert len(fake_stripe["created"]) == 1 and BookingDraft.query.count() == 1

    _refuse_to_expire(monkeypatch, "expired")  # it simply ran out: carry on
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == 200


def test_unknown_previous_payment_stops_a_new_checkout(app, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start()
    ana = _browser(app)
    _initiate(ana, option_id, "ana@example.com", start)

    def unreachable(session_id):
        raise stripe.error.APIConnectionError("down")

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.expire", unreachable)
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == 503
    assert len(fake_stripe["created"]) == 1


def test_matching_email_alone_cannot_close_or_duplicate_a_checkout(app, fake_stripe):
    option_id, start = _paid_service(), _start()
    phone, laptop = _browser(app), _browser(app)
    assert _initiate(phone, option_id, "ana@example.com", start).status_code == 200
    second = _initiate(laptop, option_id, "Ana@example.com", start, phone="999")
    assert second.status_code == 409 and second.get_json()["code"] == "checkout_open"
    assert len(fake_stripe["created"]) == 1 and fake_stripe["expired"] == []


def test_customer_who_lost_the_reply_can_retry(app, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start()
    assert _initiate(_browser(app), option_id, "ana@example.com", start).status_code == 200
    # New browser, no cookie, phone typed differently: still the same person.
    assert _initiate(_browser(app), option_id, "ana@example.com", start, phone="5-5-5").status_code == 200
    assert fake_stripe["expired"] == ["cs_1"]  # the first one can no longer be paid

    _refuse_to_expire(monkeypatch, "complete")
    paid = _initiate(_browser(app), option_id, "ana@example.com", start)
    assert paid.status_code == 409 and paid.get_json()["code"] == "already_paid"
    assert "session_id" not in paid.get_json()
    assert len(fake_stripe["created"]) == 2


def test_checkout_unknown_to_stripe_does_not_lock_the_customer_out(app, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start()
    ana = _browser(app)
    _initiate(ana, option_id, "ana@example.com", start)

    def missing(session_id):
        raise stripe.error.InvalidRequestError("No such checkout.session", None, code="resource_missing")

    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.expire", missing)
    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.retrieve", missing)
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == 200


@pytest.mark.parametrize("intent_status,expected", [("requires_payment_method", 200), ("canceled", 200), ("processing", 409)])
def test_failed_bank_payment_can_be_retried_but_a_pending_one_cannot(
    app, fake_stripe, monkeypatch, intent_status, expected
):
    option_id, start = _paid_service(), _start()
    ana = _browser(app)
    _initiate(ana, option_id, "ana@example.com", start)
    _refuse_to_expire(monkeypatch, "complete")
    monkeypatch.setattr(
        "app.routes.checkout.stripe.checkout.Session.retrieve",
        lambda sid: {"id": sid, "status": "complete", "payment_status": "unpaid", "payment_intent": "pi_1"},
    )
    monkeypatch.setattr("app.routes.checkout.stripe.PaymentIntent.retrieve", lambda pid: {"id": pid, "status": intent_status})
    assert _initiate(ana, option_id, "ana@example.com", start).status_code == expected


def test_pending_bank_payment_keeps_the_slot_until_it_settles(app, client, fake_stripe, monkeypatch):
    option_id, start = _paid_service(), _start(days=3)
    ana, bea = _browser(app), _browser(app)
    _initiate(ana, option_id, "ana@example.com", start)
    draft = BookingDraft.query.one()
    intent = {"status": "processing"}
    checkout = {
        "id": "cs_1", "status": "complete", "payment_status": "unpaid", "payment_intent": "pi_1",
        "metadata": {"booking_draft_id": draft.id},
    }
    monkeypatch.setattr("app.routes.checkout.stripe.PaymentIntent.retrieve", lambda pid: intent)

    def webhook(kind):
        event = {"type": f"checkout.session.{kind}", "data": {"object": checkout}}
        monkeypatch.setattr("app.routes.checkout.stripe.Webhook.construct_event", lambda *a, **k: event)
        response = client.post("/api/payments/stripe/webhook", data=b"{}", headers={"Stripe-Signature": "test"})
        assert response.status_code == 200

    webhook("completed")
    first_expiry = draft.expires_at
    assert first_expiry > datetime.utcnow() + timedelta(days=6)
    webhook("completed")
    assert draft.expires_at == first_expiry  # a repeat does not extend it
    assert start.isoformat() not in _slots(bea, option_id, start)
    assert _initiate(bea, option_id, "bea@example.com", start).status_code == 400

    intent["status"] = "requires_payment_method"
    webhook("async_payment_failed")
    assert start.isoformat() in _slots(bea, option_id, start)
    assert TattooAppointment.query.count() == 0


def test_choosing_a_taken_time_keeps_the_open_checkout(app, fake_stripe):
    option_id, first, taken = _paid_service(), _start(hour=11), _start(hour=14)
    ana, bea = _browser(app), _browser(app)
    _initiate(ana, option_id, "ana@example.com", first)
    _initiate(bea, option_id, "bea@example.com", taken)
    assert _initiate(ana, option_id, "ana@example.com", taken).status_code == 400
    assert fake_stripe["expired"] == []
    assert first.isoformat() not in _slots(bea, option_id, first)


def test_only_successful_checkouts_use_up_the_tight_limit(app, fake_stripe, monkeypatch):
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    option_id, start = _paid_service(), _start()
    ana, bea = _browser(app), _browser(app)
    try:
        assert _initiate(ana, option_id, "ana@example.com", start).status_code == 200
        rejected = {_initiate(bea, option_id, "bea@example.com", start).status_code for _ in range(25)}
        assert rejected == {400}
        accepted = [_initiate(ana, option_id, "ana@example.com", start).status_code for _ in range(20)]
        assert accepted == [200] * 19 + [429]
    finally:
        limiter.reset()


def test_checking_holds_never_loads_customer_photos(app, fake_stripe):
    from sqlalchemy import event

    option_id, start = _paid_service(), _start()
    _initiate(_browser(app), option_id, "ana@example.com", start)
    statements = []
    event.listen(db.engine, "before_cursor_execute", lambda c, cur, sql, *a: statements.append(sql))
    assert start.isoformat() not in _slots(_browser(app), option_id, start)
    assert any("booking_drafts" in sql for sql in statements)
    assert not any("inspiration_data" in sql for sql in statements)


def test_back_to_back_paid_bookings_are_not_a_conflict(app):
    from app.routes.scheduling import _paid_booking_conflicts

    noon = _start(hour=12)
    db.session.add(TattooAppointment(
        reference_code="APT-9", scheduled_start=_start(hour=11), duration_minutes=60, status="confirmed"
    ))
    db.session.commit()
    assert _paid_booking_conflicts(noon, 60) is False
    assert _paid_booking_conflicts(noon - timedelta(minutes=5), 60) is True


def test_studio_is_told_when_a_customer_is_paying_for_the_time(app, fake_stripe):
    from app.routes.scheduling import _admin_slot_unavailable_message

    option_id, start = _paid_service(), _start()
    _initiate(_browser(app), option_id, "ana@example.com", start)
    assert "customer is paying" in _admin_slot_unavailable_message(start, 60)
    assert "unavailable" in _admin_slot_unavailable_message(_start(hour=15), 60)


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URI"), reason="set TEST_POSTGRES_URI to a LOCAL scratch database")
def test_concurrent_checkouts_reserve_a_slot_once(monkeypatch, fake_stripe):
    uri = os.environ["TEST_POSTGRES_URI"]
    assert "@localhost" in uri or "@127.0.0.1" in uri
    _env(monkeypatch, uri)
    monkeypatch.setenv("AUTO_MIGRATE", "0")
    app = create_app()
    monkeypatch.setattr(limiter, "enabled", False)
    with app.app_context():
        db.drop_all()
        db.create_all()
        option_id = _paid_service()
    start, codes, gate = _start(), [], threading.Barrier(8)

    def book(number):
        browser = _browser(app)
        gate.wait()
        codes.append(_initiate(browser, option_id, f"c{number}@example.com", start).status_code)

    threads = [threading.Thread(target=book, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    with app.app_context():
        assert sorted(codes) == [200] + [400] * 7
        assert db.session.execute(text("SELECT count(*) FROM booking_drafts")).scalar() == 1
        db.session.remove()
        db.drop_all()


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URI"), reason="set TEST_POSTGRES_URI to a LOCAL scratch database")
def test_every_booking_path_waits_for_the_day_lock(monkeypatch, fake_stripe):
    """While one booking holds the day, a free booking for that day must wait its turn."""
    uri = os.environ["TEST_POSTGRES_URI"]
    assert "@localhost" in uri or "@127.0.0.1" in uri
    _env(monkeypatch, uri)
    monkeypatch.setenv("AUTO_MIGRATE", "0")
    app = create_app()
    start, done = _start(), []
    monkeypatch.setattr(limiter, "enabled", False)
    with app.app_context():
        db.drop_all()
        db.create_all()
        from app.routes.scheduling import _lock_booking_day

        option_id = _free_service()
        _lock_booking_day(start.date())
        payload = _booking(option_id, scheduled_start=start.isoformat())
        booking = threading.Thread(
            target=lambda: done.append(_browser(app).post("/api/appointments", json=payload, headers=CSRF).status_code)
        )
        booking.start()
        booking.join(1.5)
        assert done == []
        db.session.rollback()
        booking.join(10)
        assert done == [201]


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URI"), reason="set TEST_POSTGRES_URI to a LOCAL scratch database")
def test_free_booking_updates_the_client_before_taking_the_day_lock(monkeypatch, fake_stripe):
    """Paid bookings touch the client row, then the day. The reverse order deadlocks."""
    from sqlalchemy import event

    uri = os.environ["TEST_POSTGRES_URI"]
    assert "@localhost" in uri or "@127.0.0.1" in uri
    _env(monkeypatch, uri)
    monkeypatch.setenv("AUTO_MIGRATE", "0")
    app = create_app()
    monkeypatch.setattr(limiter, "enabled", False)
    with app.app_context():
        db.drop_all()
        db.create_all()
        db.session.add(ClientAccount(email="vic@example.com", phone=None, is_guest=True, role="user"))
        option_id = _free_service()
        statements = []
        event.listen(db.engine, "before_cursor_execute", lambda c, cur, sql, *a: statements.append(sql))
        assert _browser(app).post("/api/appointments", json=_booking(option_id), headers=CSRF).status_code == 201
        client_write = next(i for i, sql in enumerate(statements) if sql.startswith("UPDATE client_accounts"))
        day_lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
        assert client_write < day_lock
