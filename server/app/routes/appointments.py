"""Free bookings and the public booking lookup."""

import stripe
from flask import current_app, jsonify, request, session
from flask_limiter.util import get_remote_address
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from ..config import db
from ..emails import send_booking_confirmation_email, send_internal_booking_notification, send_signup_email
from ..extensions import limiter
from ..models import AppointmentAsset, ClientAccount, SessionOption, TattooAppointment
from .auth import _issue_email_verification_token
from .base import PASSWORD_MIN_LENGTH, _stripe_payments_active, api_bp, get_current_user, parse_bool
from .catalog import calculate_booking_fee_amount, calculate_session_price_cents, load_booking_fee_percent
from .checkout import (
    SLOT_CHECK_FAILED_MESSAGE,
    StripePaymentError,
    _close_lapsed_checkouts,
    generate_reference_code,
)
from .scheduling import (
    DEFAULT_SLOT_INTERVAL_MINUTES,
    INDEX_TO_DAY,
    MINIMUM_APPOINTMENT_DURATION_MINUTES,
    _lock_booking_day,
    _minimum_duration_for_weekday,
    _nyc_now_naive,
    build_available_slots,
    fetch_working_hours_map,
    parse_iso_datetime,
)
from .serializers import serialize_appointment


@api_bp.route("/api/appointments", methods=["POST"])
def create_appointment():
    payload = request.get_json(silent=True) or {}
    errors = []
    signup_verification_code = None

    payments_active = _stripe_payments_active()

    client_account_id = payload.get("client_account_id")
    create_account = parse_bool(payload.get("create_account"), default=False)
    password = payload.get("password")

    first_name = (payload.get("first_name") or "").strip()
    last_name = (payload.get("last_name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    phone = (payload.get("phone") or "").strip() or None

    contact_name = (payload.get("contact_name") or "").strip()
    contact_email_override = (payload.get("contact_email") or "").strip()
    contact_phone_override = (payload.get("contact_phone") or "").strip() or None

    inspiration_urls = payload.get("inspiration_urls") or []
    description = (payload.get("notes") or payload.get("description") or "").strip()

    if inspiration_urls and not isinstance(inspiration_urls, list):
        errors.append({"field": "inspiration_urls", "message": "Inspiration URLs must be a list of strings."})
    else:
        inspiration_urls = [url for url in inspiration_urls if isinstance(url, str) and url.strip()]

    if client_account_id:
        # Only the signed-in customer may book as an existing account.
        current_user = get_current_user() if session.get("role") == "user" else None
        is_own_account = current_user is not None and str(current_user.id) == str(client_account_id)
        client_account = current_user if is_own_account else None
        if not client_account:
            errors.append({"field": "client_account_id", "message": "Client account not found."})
    else:
        client_account = None

    scheduled_start_raw = payload.get("scheduled_start")
    scheduled_start = parse_iso_datetime(scheduled_start_raw)
    if not scheduled_start:
        errors.append({"field": "scheduled_start", "message": "Please choose a session date and start time."})
    elif scheduled_start.minute % DEFAULT_SLOT_INTERVAL_MINUTES != 0 or scheduled_start.second or scheduled_start.microsecond:
        errors.append({"field": "scheduled_start", "message": "Start time must align with the hour."})
    elif scheduled_start < _nyc_now_naive():
        errors.append({"field": "scheduled_start", "message": "Select a future time slot."})

    booking_hours_map = None
    booking_minimum_duration = MINIMUM_APPOINTMENT_DURATION_MINUTES
    booking_day_label = None
    if scheduled_start:
        booking_hours_map = fetch_working_hours_map()
        booking_weekday = scheduled_start.date().weekday()
        booking_minimum_duration = _minimum_duration_for_weekday(booking_weekday, hours_map=booking_hours_map)
        booking_day_label = INDEX_TO_DAY.get(booking_weekday, "this day").capitalize()

    session_option_id = payload.get("session_option_id")
    session_option = None
    if session_option_id is not None and session_option_id != "":
        try:
            session_option_id = int(session_option_id)
        except (TypeError, ValueError):
            errors.append({"field": "session_option_id", "message": "Session option must be a whole number."})
        else:
            option = SessionOption.query.get(session_option_id)
            if not option or not option.is_active:
                errors.append({"field": "session_option_id", "message": "Session option not found."})
            else:
                session_option = option

    if not session_option:
        errors.append({"field": "session_option_id", "message": "Please choose a nail service."})

    if not client_account:
        if not first_name:
            errors.append({"field": "first_name", "message": "First name is required."})
        if not last_name:
            errors.append({"field": "last_name", "message": "Last name is required."})
        if not email:
            errors.append({"field": "email", "message": "Email is required."})
        if not phone:
            errors.append({"field": "phone", "message": "Phone number is required."})
        if create_account and (not password or len(password) < PASSWORD_MIN_LENGTH):
            errors.append({"field": "password", "message": f"Password must be at least {PASSWORD_MIN_LENGTH} characters."})

    if errors:
        return jsonify({"errors": errors}), 400

    if not client_account:
        existing_client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
        if existing_client:
            # Never set a password here: this request does not prove the caller owns
            # the email. Guests claim their account through the activation email.
            client_account = existing_client
            create_account = False
            if first_name and not client_account.first_name:
                client_account.first_name = first_name
            if last_name and not client_account.last_name:
                client_account.last_name = last_name
            if phone and not client_account.phone:
                client_account.phone = phone
        else:
            client_account = ClientAccount(
                first_name=first_name or None,
                last_name=last_name or None,
                email=email,
                phone=phone,
                is_guest=not create_account,
                role="user",
            )
            if create_account and password:
                client_account.set_password(password)
            db.session.add(client_account)
            db.session.flush()
    else:
        email = client_account.email or email
        phone = client_account.phone or phone

    if client_account and create_account and password and client_account.email and not client_account.email_verified_at:
        _token, signup_verification_code = _issue_email_verification_token(client_account)

    resolved_contact_name = contact_name or None
    resolved_contact_email = contact_email_override or None
    resolved_contact_phone = contact_phone_override or None

    if client_account:
        if not resolved_contact_name:
            resolved_contact_name = client_account.display_name
        if not resolved_contact_email:
            resolved_contact_email = client_account.email or email
        if not resolved_contact_phone:
            resolved_contact_phone = client_account.phone or phone
    else:
        resolved_contact_email = resolved_contact_email or email
        resolved_contact_phone = resolved_contact_phone or phone

    suggested_duration = session_option.duration_minutes if session_option else None
    duration_minutes = suggested_duration

    if scheduled_start and duration_minutes and not errors:
        # Client row first, then the day: the order a paid booking uses, so they cannot deadlock.
        db.session.flush()
        _lock_booking_day(scheduled_start.date())
        available_slots, _window = build_available_slots(
            scheduled_start.date(),
            duration_minutes,
            minimum_duration_minutes=duration_minutes if session_option else booking_minimum_duration,
            hours_map=booking_hours_map,
            allow_shorter_than_weekday_minimum=True,
        )
        slot_available = any(
            abs(int((slot["start"] - scheduled_start).total_seconds())) < 60 for slot in available_slots
        )
        if not slot_available:
            errors.append(
                {
                    "field": "scheduled_start",
                    "message": "The selected time is unavailable. Please choose another slot.",
                }
            )

    if errors:
        return jsonify({"errors": errors}), 400

    contact_name_value = resolved_contact_name or " ".join(filter(None, [first_name, last_name]))
    display_contact_name = contact_name_value or (client_account.display_name if client_account else None)
    contact_email_value = resolved_contact_email or email or (client_account.email if client_account else None)
    contact_phone_value = resolved_contact_phone or phone or (client_account.phone if client_account else None)

    recommended_duration_minutes = (
        session_option.duration_minutes if session_option else (suggested_duration or duration_minutes)
    )
    booking_fee_percent = load_booking_fee_percent()
    session_price_cents = (
        session_option.price_cents if session_option else calculate_session_price_cents(recommended_duration_minutes)
    )
    pay_full_amount = parse_bool(payload.get("pay_full_amount"), default=False)
    charge_amount = session_price_cents if pay_full_amount else calculate_booking_fee_amount(session_price_cents, booking_fee_percent)

    requires_payment = charge_amount > 0
    if requires_payment:
        if not payments_active:
            return jsonify({"error": "Payments are currently unavailable. Please try again soon."}), 503

    if errors:
        return jsonify({"errors": errors}), 400

    payment_note = (
        f"{session_option.name or 'Nail appointment'} - full payment"
        if pay_full_amount
        else f"{session_option.name or 'Nail appointment'} - {booking_fee_percent}% deposit"
    )

    if requires_payment:
        return jsonify({"error": "Use /api/payments/stripe/initiate to book paid appointments."}), 400

    appointment = TattooAppointment(
        reference_code=generate_reference_code(),
        client=client_account,
        client_description=description or None,
        scheduled_start=scheduled_start,
        duration_minutes=duration_minutes,
        status="pending",
        placement_notes=description or None,
        suggested_duration_minutes=suggested_duration,
        session_option=session_option,
    )

    appointment.contact_name = display_contact_name
    appointment.contact_email = contact_email_value
    appointment.contact_phone = contact_phone_value

    if client_account and client_account.is_guest:
        appointment.guest_name = appointment.contact_name
        appointment.guest_email = appointment.contact_email
        appointment.guest_phone = appointment.contact_phone

    try:
        # Last, so a request refused above never costs anyone their open checkout.
        with db.session.no_autoflush:
            slot_free = _close_lapsed_checkouts(scheduled_start, duration_minutes)
    except (stripe.error.StripeError, StripePaymentError):
        db.session.rollback()
        current_app.logger.exception("Unable to close an earlier checkout for this time.")
        return jsonify({"error": SLOT_CHECK_FAILED_MESSAGE}), 503
    if not slot_free:
        return jsonify({"errors": [{"field": "scheduled_start", "message": "The selected time is unavailable. Please choose another slot."}]}), 400

    db.session.add(appointment)
    db.session.flush()

    assets = []

    for url in inspiration_urls:
        assets.append(
            AppointmentAsset(
                appointment=appointment,
                client_uploader=client_account,
                kind="inspiration_image",
                file_url=url.strip(),
                is_visible_to_client=True,
            )
        )

    if description:
        assets.append(
            AppointmentAsset(
                appointment=appointment,
                client_uploader=client_account,
                kind="description",
                note_text=description,
                is_visible_to_client=True,
            )
        )

    db.session.add_all(assets)

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create appointment."}), 500

    appointment = TattooAppointment.query.options(
        joinedload(TattooAppointment.client),
        joinedload(TattooAppointment.assigned_admin),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
        joinedload(TattooAppointment.payments),
        joinedload(TattooAppointment.session_option_items),
    ).get(appointment.id)

    send_booking_confirmation_email(
        appointment,
        charge_amount_cents=charge_amount,
        session_price_cents=session_price_cents,
        booking_fee_percent=booking_fee_percent,
        pay_full_amount=pay_full_amount,
        receipt_url=None,
    )
    send_internal_booking_notification(
        appointment,
        charge_amount_cents=charge_amount,
        session_price_cents=session_price_cents,
        booking_fee_percent=booking_fee_percent,
        pay_full_amount=pay_full_amount,
        receipt_url=None,
    )
    if signup_verification_code and appointment.client:
        send_signup_email(appointment.client, signup_verification_code)

    return jsonify(
        {
            "appointment": serialize_appointment(appointment),
        }
    ), 201


@api_bp.route("/api/public/appointments/lookup", methods=["GET"])
@limiter.limit("10 per hour", key_func=get_remote_address)
def public_lookup_appointment():
    reference = (request.args.get("reference") or "").strip()
    contact_email = (request.args.get("email") or "").strip().lower()
    if not reference or not contact_email:
        return jsonify({"error": "Reference and contact email are required."}), 400

    appointment = (
        TattooAppointment.query.options(
            joinedload(TattooAppointment.client),
            joinedload(TattooAppointment.assigned_admin),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
            joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
            joinedload(TattooAppointment.payments),
            joinedload(TattooAppointment.session_option_items),
        )
        .outerjoin(ClientAccount)
        .filter(
            TattooAppointment.reference_code == reference,
            or_(
                func.lower(TattooAppointment.contact_email) == contact_email,
                func.lower(TattooAppointment.guest_email) == contact_email,
                func.lower(ClientAccount.email) == contact_email,
            ),
        )
        .first()
    )
    if not appointment:
        return jsonify({"error": "Appointment not found."}), 404
    return jsonify(serialize_appointment(appointment))
