"""Sign-up, sign-in, codes, profile and account deletion."""
import re
from datetime import datetime, timedelta

import pytest
from helpers import Api, make_admin, make_client

from app.config import db
from app.extensions import limiter
from app.models import AccountActivationToken, ClientAccount, ClientDocument, TattooAppointment, UserNotification


def _code(message):
    return re.search(r"\b(\d{6})\b", message["text"]).group(1)


def test_register_verify_sign_out_and_back_in(api_app, outbox):
    ana = Api(api_app)
    details = {"first_name": "Ana", "email": " Ana@Example.com ", "password": "long-enough"}
    created = ana.post("/api/auth/register", json=details)
    assert created.status_code == 201
    assert created.get_json()["profile"]["email"] == "ana@example.com"
    assert created.get_json()["email_verification_required"] is True

    assert ana.post("/api/auth/email/verify", json={"email": "ana@example.com", "code": "000000x"}).status_code == 400
    verified = ana.post("/api/auth/email/verify", json={"email": "ana@example.com", "code": _code(outbox[0])})
    assert verified.get_json()["profile"]["email_verified"] is True

    assert ana.post("/api/auth/logout").status_code == 200
    assert ana.get("/api/auth/session").status_code == 401
    assert ana.post("/api/auth/login", json={"email": "ana@example.com", "password": "wrong"}).status_code == 401
    assert ana.post("/api/auth/login", json={"email": "ANA@example.com", "password": "long-enough"}).status_code == 200
    assert ana.get("/api/auth/session").get_json()["role"] == "user"


def test_register_refuses_bad_or_taken_details(api_app, outbox):
    make_admin("mel@example.com")
    make_client("ana@example.com")
    for email, password in (("", "long-enough"), ("new@example.com", "short"), ("ANA@example.com", "long-enough"), ("mel@example.com", "long-enough")):
        assert Api(api_app).post("/api/auth/register", json={"email": email, "password": password}).status_code == 400
    assert outbox == []


def test_admin_signs_in_to_the_dashboard(api_app):
    make_admin()
    studio = Api(api_app)
    signed_in = studio.post("/api/auth/login", json={"email": "admin@example.com", "password": "admin-password"})
    assert signed_in.get_json()["redirect_to"] == "/dashboard/admin"
    assert studio.get("/api/admin/session").status_code == 200
    assert studio.get("/api/dashboard/admin").status_code == 200


def test_password_reset(api_app, outbox):
    make_client(email_verified_at=datetime.utcnow())
    ana = Api(api_app)
    assert ana.post("/api/auth/forgot-password", json={"email": "ana@example.com"}).get_json()["status"] == "sent"
    reset = {"email": "ana@example.com", "code": _code(outbox[0]), "new_password": "brand-new-one"}
    assert ana.post("/api/auth/forgot-password/confirm", json={**reset, "code": "nope"}).status_code == 400
    assert ana.post("/api/auth/forgot-password/confirm", json=reset).status_code == 200
    assert ana.post("/api/auth/forgot-password/confirm", json=reset).status_code == 400  # a code works once
    assert ana.post("/api/auth/login", json={"email": "ana@example.com", "password": "brand-new-one"}).status_code == 200


def test_password_reset_does_not_reveal_who_has_an_account(api_app, outbox):
    response = Api(api_app).post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
    assert response.status_code == 202 and outbox == []


def test_code_guesses_are_limited_per_email_across_addresses(api_app, monkeypatch):
    make_client(email_verified_at=datetime.utcnow())
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    guess = {"email": "Ana@example.com", "code": "123456", "new_password": "attacker-pass"}
    try:
        statuses = [
            Api(api_app).post(
                "/api/auth/forgot-password/confirm", json=guess, environ_base={"REMOTE_ADDR": f"10.0.0.{number}"}
            ).status_code
            for number in range(21)
        ]
    finally:
        limiter.reset()
    assert statuses == [400] * 20 + [429]


def test_guest_claims_their_account_by_email(api_app, outbox):
    make_client(password=None, is_guest=True)
    ana = Api(api_app)
    assert ana.post("/api/auth/activation-request", json={"email": "ana@example.com"}).get_json()["status"] == "sent"
    token = re.search(r"token=([\w-]+)", outbox[0]["text"]).group(1)
    assert ana.post("/api/auth/activate", json={"token": token, "password": "my-password"}).status_code == 200
    account = ClientAccount.query.one()
    assert account.check_password("my-password") and not account.is_guest and account.email_verified_at
    assert ana.post("/api/auth/activate", json={"token": token, "password": "my-password"}).status_code == 400


def test_expired_activation_link_is_refused(api_app, outbox):
    make_client(password=None, is_guest=True)
    ana = Api(api_app)
    ana.post("/api/auth/activation-request", json={"email": "ana@example.com"})
    AccountActivationToken.query.one().expires_at = datetime.utcnow() - timedelta(minutes=1)
    db.session.commit()
    token = re.search(r"token=([\w-]+)", outbox[0]["text"]).group(1)
    assert ana.post("/api/auth/activate", json={"token": token, "password": "my-password"}).status_code == 400


def test_changing_the_email_needs_a_free_address_and_a_new_check(api_app):
    make_admin("mel@example.com")
    make_client("bea@example.com")
    account = make_client(email_verified_at=datetime.utcnow())
    ana = Api(api_app, role="user", user_id=account.id)
    for taken in ("", "Mel@example.com", "BEA@example.com"):
        assert ana.patch("/api/account/profile", json={"email": taken}).status_code == 400
    same = ana.patch("/api/account/profile", json={"email": "ANA@example.com", "phone": "777"}).get_json()
    assert same["email_verified"] is True and same["phone"] == "777"
    changed = ana.patch("/api/account/profile", json={"email": "Ana.New@example.com"}).get_json()
    assert changed["email"] == "ana.new@example.com" and changed["email_verified"] is False


def test_changing_the_password(api_app, outbox):
    ana = Api(api_app, role="user", user_id=make_client().id)
    change = {"current_password": "client-password", "new_password": "another-one"}
    assert ana.post("/api/account/password", json={**change, "current_password": "wrong"}).status_code == 403
    assert ana.post("/api/account/password", json={**change, "new_password": "short"}).status_code == 400
    assert ana.post("/api/account/password", json=change).status_code == 200
    assert db.session.get(ClientAccount, 1).check_password("another-one") and len(outbox) == 1


def test_preferences_are_remembered(api_app):
    ana = Api(api_app, role="user", user_id=make_client().id)
    assert ana.get("/api/account/preferences").get_json()["sms_reminders"] is False
    ana.patch("/api/account/preferences", json={"sms_reminders": True, "unknown": True})
    saved = ana.get("/api/account/preferences").get_json()
    assert saved["sms_reminders"] is True and "unknown" not in saved


def test_deleting_an_account_with_history_keeps_the_studios_bookings(api_app, outbox):
    account = make_client()
    ana = Api(api_app)
    ana.post("/api/auth/email/verify-request", json={"email": account.email})
    db.session.add_all([
        TattooAppointment(reference_code="APT-1", client_id=account.id, status="confirmed"),
        ClientDocument(client_id=account.id, file_url="/api/uploads/a.png", kind="document"),
        UserNotification(user_id=account.id, title="Hi", body="There", category="general"),
    ])
    db.session.commit()
    ana.post("/api/auth/login", json={"email": "ana@example.com", "password": "client-password"})
    assert ana.delete("/api/account").status_code == 200
    assert ana.get("/api/auth/session").status_code == 401
    db.session.expire_all()
    assert ClientAccount.query.count() == 0
    assert TattooAppointment.query.one().client_id is None


@pytest.mark.parametrize("method,url", [
    ("get", "/api/dashboard/user"), ("get", "/api/account/documents"), ("patch", "/api/account/profile"),
    ("get", "/api/dashboard/admin"), ("get", "/api/admin/users"), ("get", "/api/admin/appointments"),
    ("put", "/api/admin/schedule"), ("post", "/api/admin/pricing/session-options"), ("post", "/api/admin/uploads"),
])
def test_signed_out_and_wrong_role_are_refused(api_app, method, url):
    assert getattr(Api(api_app), method)(url).status_code == 401
    if "admin" in url:
        customer = Api(api_app, role="user", user_id=make_client().id)
        assert getattr(customer, method)(url).status_code == 401


def test_every_change_needs_the_csrf_token(api_app):
    browser = api_app.test_client()
    assert browser.post("/api/account/password", json={}).status_code == 400
    token = browser.get("/api/auth/csrf").get_json()["csrf_token"]
    assert browser.post("/api/account/password", json={}, headers={"X-CSRF-Token": token}).status_code == 401


@pytest.mark.parametrize("body", [[1], "text", 5])
def test_json_that_is_not_an_object_is_refused_politely(api_app, body):
    response = Api(api_app).post("/api/auth/login", json=body)
    assert response.status_code == 400 and "error" in response.get_json()


def test_pages_carry_security_headers(api_app):
    headers = Api(api_app).get("/api/testimonials").headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "Strict-Transport-Security" not in headers  # local http
    api_app.config["SESSION_COOKIE_SECURE"] = True
    assert "Strict-Transport-Security" in Api(api_app).get("/api/testimonials").headers


def test_admin_password_can_be_changed_from_the_command_line(api_app):
    admin = make_admin()
    run = api_app.test_cli_runner().invoke
    changed = run(args=["set-admin-password", "Admin@example.com"], input="a-new-secret\na-new-secret\n")
    assert changed.exit_code == 0 and "a-new-secret" not in changed.output
    db.session.refresh(admin)
    assert admin.check_password("a-new-secret")
    assert run(args=["set-admin-password", "admin@example.com"], input="short\nshort\n").exit_code == 1
    assert run(args=["set-admin-password", "x@example.com"], input="a-new-secret\na-new-secret\n").exit_code == 1
