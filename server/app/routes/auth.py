"""Registration, login, email verification and password reset."""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from flask import jsonify, request, session
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from ..config import db
from ..emails import (
    send_activation_email,
    send_email_verification_email,
    send_password_changed_email,
    send_password_reset_email,
    send_signup_email,
)
from ..extensions import limiter
from ..models import (
    AccountActivationToken,
    AdminAccount,
    ClientAccount,
    EmailVerificationToken,
    PasswordResetRequest,
)
from .base import PASSWORD_MIN_LENGTH, api_bp, clear_session, get_csrf_token, log_admin_activity, set_session
from .serializers import serialize_admin, serialize_user_profile


ACTIVATION_TOKEN_TTL = timedelta(hours=24)
EMAIL_VERIFICATION_TTL = timedelta(minutes=30)
PASSWORD_RESET_TTL = timedelta(minutes=30)
VERIFICATION_CODE_LENGTH = 6


def _code_attempt_key() -> str:
    """Counts guesses per email, so a six-digit code cannot be guessed from many addresses."""
    payload = request.get_json(silent=True)
    email = payload.get("email") if isinstance(payload, dict) else None
    return f"code:{str(email or '').strip().lower()}"


def _hash_activation_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _verify_code(code: str, hashed: str | None) -> bool:
    if not code or not hashed:
        return False
    return hmac.compare_digest(_hash_code(code), hashed)


def _generate_numeric_code(length: int = VERIFICATION_CODE_LENGTH) -> str:
    alphabet = "0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _create_activation_token(client: ClientAccount) -> str:
    token = secrets.token_urlsafe(32)
    record = AccountActivationToken(
        client_account=client,
        token_hash=_hash_activation_token(token),
        expires_at=datetime.utcnow() + ACTIVATION_TOKEN_TTL,
    )
    db.session.add(record)
    return token


def _consume_activation_token(token: str):
    if not token:
        return None
    token_hash = _hash_activation_token(token)
    record = (
        AccountActivationToken.query.options(joinedload(AccountActivationToken.client_account))
        .filter_by(token_hash=token_hash, used_at=None)
        .first()
    )
    if not record or record.expires_at < datetime.utcnow():
        return None
    return record


def _issue_email_verification_token(client: ClientAccount, purpose: str = "verify_email"):
    if not client.email:
        return None, None
    tokens = client.email_verification_tokens.all() if hasattr(client.email_verification_tokens, "all") else client.email_verification_tokens
    now = datetime.utcnow()
    for token in tokens or []:
        if not token.is_consumed():
            token.mark_consumed(now)
    code = _generate_numeric_code()
    record = EmailVerificationToken(
        client_account=client,
        email=(client.email or "").strip().lower(),
        purpose=purpose,
        code_hash=_hash_code(code),
        expires_at=now + EMAIL_VERIFICATION_TTL,
    )
    db.session.add(record)
    return record, code


def _verify_email_token(email: str, code: str, purpose: str = "verify_email"):
    normalized = (email or "").strip().lower()
    if not normalized or not code:
        return None
    candidates = (
        EmailVerificationToken.query.options(joinedload(EmailVerificationToken.client_account))
        .filter(
            EmailVerificationToken.email == normalized,
            EmailVerificationToken.purpose == purpose,
            EmailVerificationToken.consumed_at.is_(None),
        )
        .order_by(EmailVerificationToken.created_at.desc())
        .all()
    )
    now = datetime.utcnow()
    for token in candidates:
        if token.is_expired(now=now):
            continue
        if _verify_code(code, token.code_hash):
            return token
    return None


def _issue_password_reset_request(client: ClientAccount, *, request_ip: str | None = None, user_agent: str | None = None):
    if not client.email:
        return None, None
    requests_qs = (
        client.password_reset_requests.all()
        if hasattr(client.password_reset_requests, "all")
        else client.password_reset_requests
    )
    now = datetime.utcnow()
    for request_record in requests_qs or []:
        if not request_record.is_consumed() and not request_record.is_expired(now=now):
            request_record.mark_consumed(now)
    code = _generate_numeric_code()
    record = PasswordResetRequest(
        client_account=client,
        code_hash=_hash_code(code),
        requested_ip=request_ip,
        requested_user_agent=(user_agent or "")[:255] if user_agent else None,
        expires_at=now + PASSWORD_RESET_TTL,
    )
    db.session.add(record)
    return record, code


def _verify_password_reset(email: str, code: str):
    normalized = (email or "").strip().lower()
    if not normalized or not code:
        return None
    candidates = (
        PasswordResetRequest.query.options(joinedload(PasswordResetRequest.client_account))
        .join(ClientAccount)
        .filter(
            func.lower(ClientAccount.email) == normalized,
            PasswordResetRequest.consumed_at.is_(None),
        )
        .order_by(PasswordResetRequest.created_at.desc())
        .all()
    )
    now = datetime.utcnow()
    for request_record in candidates:
        if request_record.is_expired(now=now):
            continue
        if _verify_code(code, request_record.code_hash):
            return request_record
    return None


@api_bp.route("/api/auth/register", methods=["POST"])
@limiter.limit("5 per minute")
def register_account():
    payload = request.get_json(silent=True) or {}
    first_name = (payload.get("first_name") or "").strip()
    last_name = (payload.get("last_name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    phone = (payload.get("phone") or "").strip() or None
    password = payload.get("password") or ""

    errors = []
    if not email:
        errors.append({"field": "email", "message": "Email is required."})
    if not password or len(password) < PASSWORD_MIN_LENGTH:
        errors.append({"field": "password", "message": f"Password must be at least {PASSWORD_MIN_LENGTH} characters."})

    duplicate_client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    duplicate_admin = AdminAccount.query.filter(func.lower(AdminAccount.email) == email).first()
    if duplicate_client or duplicate_admin:
        errors.append({"field": "email", "message": "An account with this email already exists."})

    if errors:
        return jsonify({"errors": errors}), 400

    client = ClientAccount(
        first_name=first_name or None,
        last_name=last_name or None,
        email=email,
        phone=phone,
        is_guest=False,
        role="user",
        last_login_at=datetime.utcnow(),
    )
    client.set_password(password)

    db.session.add(client)
    db.session.flush()

    verification_code = None
    if client.email:
        _token, verification_code = _issue_email_verification_token(client)
        if verification_code and not send_signup_email(client, verification_code):
            db.session.rollback()
            return jsonify({"error": "Unable to send verification email right now."}), 503

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create account."}), 500

    set_session("user", client.id)
    csrf_token = get_csrf_token()

    return jsonify(
        {
            "role": "user",
            "redirect_to": "/portal/dashboard",
            "profile": serialize_user_profile(client),
            "csrf_token": csrf_token,
            "email_verification_required": not bool(client.email_verified_at),
        }
    ), 201


@api_bp.route("/api/auth/activation-request", methods=["POST"])
@limiter.limit("5 per minute")
def activation_request():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required."}), 400

    client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    if not client or not client.is_guest:
        return jsonify({"status": "ok"}), 200

    token = _create_activation_token(client)
    if not send_activation_email(client, token):
        db.session.rollback()
        return jsonify({"error": "Unable to send activation email right now."}), 500

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to save activation request."}), 500

    return jsonify({"status": "sent"}), 200


@api_bp.route("/api/auth/activate", methods=["POST"])
@limiter.limit("5 per minute")
def activate_account():
    payload = request.get_json(silent=True) or {}
    token = (payload.get("token") or "").strip()
    password = payload.get("password") or ""
    if not token or not password:
        return jsonify({"error": "Token and password are required."}), 400
    if len(password) < PASSWORD_MIN_LENGTH:
        return jsonify({"error": f"Password must be at least {PASSWORD_MIN_LENGTH} characters."}), 400

    token_record = _consume_activation_token(token)
    if not token_record:
        return jsonify({"error": "Invalid or expired activation token."}), 400

    client = token_record.client_account
    if not client:
        return jsonify({"error": "Invalid activation token."}), 400

    client.set_password(password)
    client.is_guest = False
    client.role = client.role or "user"
    client.last_login_at = datetime.utcnow()
    if not client.email_verified_at:
        client.mark_email_verified()
    token_record.used_at = datetime.utcnow()

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to activate account right now."}), 500

    set_session("user", client.id)
    csrf_token = get_csrf_token()

    return jsonify(
        {
            "role": "user",
            "redirect_to": "/portal/dashboard",
            "profile": serialize_user_profile(client),
            "csrf_token": csrf_token,
        }
    )


@api_bp.route("/api/auth/email/verify-request", methods=["POST"])
@limiter.limit("6 per hour")
def request_email_verification():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required."}), 400

    client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    if not client:
        return jsonify({"status": "ok"}), 202
    if client.email_verified_at:
        return jsonify({"status": "already_verified"}), 200

    _token, code = _issue_email_verification_token(client)
    if not code or not send_email_verification_email(
        client,
        code,
        expires_minutes=int(EMAIL_VERIFICATION_TTL.total_seconds() // 60),
    ):
        db.session.rollback()
        return jsonify({"error": "Unable to send verification email right now."}), 503

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to save verification request."}), 500

    return jsonify({"status": "sent"}), 202


@api_bp.route("/api/auth/email/verify", methods=["POST"])
@limiter.limit("10 per hour")
@limiter.limit("20 per hour", key_func=_code_attempt_key)
def confirm_email_verification():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    code = (payload.get("code") or "").strip()
    if not email or not code:
        return jsonify({"error": "Email and verification code are required."}), 400

    token_record = _verify_email_token(email, code)
    if not token_record:
        return jsonify({"error": "Invalid or expired verification code."}), 400

    client = token_record.client_account
    token_record.mark_consumed(datetime.utcnow())
    client.mark_email_verified()

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to verify email right now."}), 500

    response = {"status": "verified"}
    if session.get("role") == "user" and session.get("user_id") == client.id:
        response["profile"] = serialize_user_profile(client)
        response["csrf_token"] = get_csrf_token()
    return jsonify(response), 200


@api_bp.route("/api/auth/forgot-password", methods=["POST"])
@limiter.limit("5 per hour")
def forgot_password():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    if not email:
        return jsonify({"error": "Email is required."}), 400

    client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    if not client:
        return jsonify({"status": "ok"}), 202

    if not client.email_verified_at:
        _token, code = _issue_email_verification_token(client)
        if code and not send_email_verification_email(
            client,
            code,
            expires_minutes=int(EMAIL_VERIFICATION_TTL.total_seconds() // 60),
        ):
            db.session.rollback()
            return jsonify({"error": "Unable to send verification email right now."}), 503
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "Unable to start verification right now."}), 500
        return jsonify({"status": "verify_email"}), 202

    request_record, code = _issue_password_reset_request(
        client,
        request_ip=request.remote_addr,
        user_agent=request.headers.get("User-Agent"),
    )
    if not code or not send_password_reset_email(
        client,
        code,
        expires_minutes=int(PASSWORD_RESET_TTL.total_seconds() // 60),
    ):
        db.session.rollback()
        return jsonify({"error": "Unable to send reset email right now."}), 503

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to process password reset right now."}), 500

    return jsonify({"status": "sent"}), 202


@api_bp.route("/api/auth/forgot-password/confirm", methods=["POST"])
@limiter.limit("10 per hour")
@limiter.limit("20 per hour", key_func=_code_attempt_key)
def forgot_password_confirm():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    code = (payload.get("code") or "").strip()
    new_password = (payload.get("new_password") or "").strip()
    if not email or not code or not new_password:
        return jsonify({"error": "Email, verification code, and new password are required."}), 400
    if len(new_password) < PASSWORD_MIN_LENGTH:
        return jsonify({"error": f"Password must be at least {PASSWORD_MIN_LENGTH} characters."}), 400

    request_record = _verify_password_reset(email, code)
    if not request_record:
        return jsonify({"error": "Invalid or expired verification code."}), 400

    client = request_record.client_account
    request_record.mark_consumed(datetime.utcnow())
    client.set_password(new_password)
    if not client.email_verified_at:
        client.mark_email_verified()

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update password right now."}), 500

    send_password_changed_email(client)
    set_session("user", client.id)
    csrf_token = get_csrf_token()
    return (
        jsonify(
            {
                "status": "updated",
                "role": "user",
                "redirect_to": "/portal/dashboard",
                "profile": serialize_user_profile(client),
                "csrf_token": csrf_token,
            }
        ),
        200,
    )


@api_bp.route("/api/auth/login", methods=["POST"])
@limiter.limit("10 per minute")
def auth_login():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""

    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    admin = AdminAccount.query.filter(func.lower(AdminAccount.email) == email).first()
    if admin and admin.check_password(password):
        admin.last_login_at = datetime.utcnow()
        set_session("admin", admin.id)
        log_admin_activity(admin, "login", details="Administrator authenticated.", ip_address=request.remote_addr)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "Unable to establish session."}), 500
        csrf_token = get_csrf_token()
        return jsonify(
            {
                "role": "admin",
                "redirect_to": "/dashboard/admin",
                "admin": serialize_admin(admin),
                "csrf_token": csrf_token,
            }
        )

    client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    if client and client.check_password(password):
        client.last_login_at = datetime.utcnow()
        set_session("user", client.id)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"error": "Unable to establish session."}), 500
        csrf_token = get_csrf_token()
        return jsonify(
            {
                "role": "user",
                "redirect_to": "/portal/dashboard",
                "profile": serialize_user_profile(client),
                "csrf_token": csrf_token,
            }
        )

    return jsonify({"error": "Invalid credentials."}), 401


@api_bp.route("/api/auth/session", methods=["GET"])
def auth_session():
    role = session.get("role")
    identifier = session.get("user_id")
    if not role or not identifier:
        return jsonify({"role": None, "account": None}), 401

    if role == "admin":
        admin = AdminAccount.query.get(identifier)
        if not admin:
            clear_session()
            return jsonify({"role": None, "account": None}), 401
        return jsonify({"role": "admin", "account": serialize_admin(admin), "csrf_token": get_csrf_token()})

    if role == "user":
        user = ClientAccount.query.get(identifier)
        if not user:
            clear_session()
            return jsonify({"role": None, "account": None}), 401
        return jsonify({"role": "user", "account": serialize_user_profile(user), "csrf_token": get_csrf_token()})

    clear_session()
    return jsonify({"role": None, "account": None}), 401


@api_bp.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    clear_session()
    return jsonify({"status": "logged_out"})


@api_bp.route("/api/auth/csrf", methods=["GET"])
def auth_csrf():
    token = get_csrf_token()
    response = jsonify({"csrf_token": token})
    response.headers["Cache-Control"] = "no-store"
    return response
