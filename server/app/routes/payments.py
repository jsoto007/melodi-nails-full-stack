"""Payment configuration, checkout, verification and the Stripe webhook."""

import json
from datetime import datetime

import stripe
from flask import current_app, jsonify, request, session
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import joinedload

from ..config import db
from ..extensions import limiter
from ..models import (
    AppointmentAsset,
    AppointmentSessionOption,
    BookingDraft,
    BookingDraftSessionOption,
    SessionOption,
    TattooAppointment,
)
from .base import (
    _payment_country_code,
    _payment_currency,
    _stripe_payments_active,
    _stripe_public_enabled,
    api_bp,
    parse_bool,
)
from .catalog import (
    ADDON_DISCOUNT_PERCENT,
    MINIMUM_BOOKING_FEE_PERCENT,
    _build_session_option_snapshot,
    _load_selected_addon_options,
    _load_selected_session_options_from_payload,
    _session_options_label,
    _session_options_total_duration,
    calculate_booking_fee_amount,
    load_booking_fee_percent,
)
from .checkout import (
    CHECKOUT_HOLD_TTL,
    CHECKOUT_UNAVAILABLE_MESSAGE,
    STRIPE_MINIMUM_CHARGE_CENTS,
    StripePaymentError,
    _close_lapsed_checkouts,
    _create_stripe_checkout_for_draft,
    _fulfill_booking_draft,
    _hold_slot_for_delayed_payment,
    _notify_for_paid_appointment,
    _release_checkouts,
    _same_customer_draft_ids,
    _stripe_checkout_payment_is_complete,
    _stripe_client,
)
from .scheduling import (
    DEFAULT_SLOT_INTERVAL_MINUTES,
    HELD_DRAFTS_SESSION_KEY,
    _held_draft_ids,
    _hold_on_slot,
    _lock_booking_day,
    _nyc_now_naive,
    _remember_held_draft,
    build_available_slots,
    fetch_working_hours_map,
    parse_iso_datetime,
)
from .serializers import serialize_appointment


BOOKING_RATE_LIMIT_MESSAGE = "Too many booking attempts. Please wait a few minutes and try again."


@api_bp.route("/api/payments/config", methods=["GET"])
def payment_configuration():
    enabled = _stripe_public_enabled()
    return jsonify(
        {
            "stripe": {
                "enabled": enabled,
                "requires_payment": _stripe_payments_active(),
                "publishable_key": current_app.config.get("STRIPE_PUBLISHABLE_KEY") if enabled else None,
                "booking_fee_percent": load_booking_fee_percent(),
                "minimum_booking_fee_percent": MINIMUM_BOOKING_FEE_PERCENT,
                "addon_discount_percent": ADDON_DISCOUNT_PERCENT,
                "supports_full_payment": True,
                "currency": _payment_currency(),
                "country_code": _payment_country_code(),
            }
        }
    )


@api_bp.route("/api/payments/health", methods=["GET"])
def payment_health():
    """Expose non-secret payment readiness diagnostics for deployment debugging."""
    diagnostics = {
        "stripe_secret_configured": _stripe_payments_active(),
        "stripe_publishable_configured": _stripe_public_enabled(),
        "currency": _payment_currency(),
        "country_code": _payment_country_code(),
        "client_base_url_configured": bool((current_app.config.get("CLIENT_BASE_URL") or "").strip()),
    }

    def _probe(name, statement):
        """Run a read; log failures, because driver messages name the host and IP."""
        try:
            return True, db.session.execute(statement).scalar()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Payment health check failed: %s", name)
            return False, None

    # One round of errors is enough when the database itself is unreachable.
    reachable, _ = _probe("database", text("SELECT 1"))
    diagnostics["database_reachable"] = reachable
    diagnostics["alembic_version"] = (
        _probe("alembic_version", text("SELECT version_num FROM alembic_version"))[1] if reachable else None
    )
    for name, column in (
        ("booking_drafts", BookingDraft.id),
        ("booking_draft_session_options", BookingDraftSessionOption.id),
        ("appointment_session_options", AppointmentSessionOption.id),
        ("session_options", SessionOption.id),
    ):
        diagnostics[f"{name}_accessible"] = reachable and _probe(name, select(column).limit(1))[0]

    status_code = 200 if (
        diagnostics["stripe_secret_configured"]
        and diagnostics["booking_drafts_accessible"]
        and diagnostics["booking_draft_session_options_accessible"]
        and diagnostics["appointment_session_options_accessible"]
    ) else 503
    return jsonify(diagnostics), status_code


@api_bp.route("/api/payments/stripe/initiate", methods=["POST"])
@limiter.limit("120 per hour", error_message=BOOKING_RATE_LIMIT_MESSAGE)
# Each success holds a slot for 10 minutes, so those are limited more tightly.
@limiter.limit(
    "20 per hour",
    error_message=BOOKING_RATE_LIMIT_MESSAGE,
    deduct_when=lambda response: response.status_code == 200,
)
def initiate_stripe_booking():
    """Validate booking data, store a BookingDraft, and create a Stripe embedded
    checkout session.  The appointment is NOT created here — it is created only
    after Stripe confirms payment via /verify-session or the webhook.
    """
    if not _stripe_payments_active():
        return jsonify({"error": "Payments are currently unavailable. Please try again soon."}), 503

    payload = request.get_json(silent=True) or {}
    errors = []

    first_name = (payload.get("first_name") or "").strip()
    last_name = (payload.get("last_name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    phone = (payload.get("phone") or "").strip() or None
    description = (payload.get("notes") or payload.get("description") or "").strip()

    inspiration_urls = payload.get("inspiration_urls") or []
    if inspiration_urls and not isinstance(inspiration_urls, list):
        errors.append({"field": "inspiration_urls", "message": "Inspiration URLs must be a list."})
    else:
        inspiration_urls = [u for u in inspiration_urls if isinstance(u, str) and u.strip()]

    if not first_name:
        errors.append({"field": "first_name", "message": "First name is required."})
    if not last_name:
        errors.append({"field": "last_name", "message": "Last name is required."})
    if not email:
        errors.append({"field": "email", "message": "Email is required."})
    if not phone:
        errors.append({"field": "phone", "message": "Phone number is required."})

    scheduled_start_raw = payload.get("scheduled_start")
    scheduled_start = parse_iso_datetime(scheduled_start_raw)
    booking_hours_map = None
    if not scheduled_start:
        errors.append({"field": "scheduled_start", "message": "Please choose a session date and start time."})
    elif scheduled_start.minute % DEFAULT_SLOT_INTERVAL_MINUTES != 0 or scheduled_start.second or scheduled_start.microsecond:
        errors.append({"field": "scheduled_start", "message": "Start time must align with the hour."})
    elif scheduled_start < _nyc_now_naive():
        errors.append({"field": "scheduled_start", "message": "Select a future time slot."})
    else:
        booking_hours_map = fetch_working_hours_map()

    session_options, session_option_errors = _load_selected_session_options_from_payload(payload)
    errors.extend(session_option_errors)
    addon_options: list[SessionOption] = []
    if session_options:
        addon_options, addon_errors = _load_selected_addon_options(payload, session_options)
        errors.extend(addon_errors)

    if errors:
        return jsonify({"errors": errors}), 400

    primary_session_option = session_options[0]
    item_snapshots = [
        _build_session_option_snapshot(option, index)
        for index, option in enumerate(session_options)
    ] + [
        _build_session_option_snapshot(option, len(session_options) + index, ADDON_DISCOUNT_PERCENT)
        for index, option in enumerate(addon_options)
    ]
    all_options = session_options + addon_options
    duration_minutes = _session_options_total_duration(all_options)

    def slot_taken():
        return jsonify({"errors": [{"field": "scheduled_start", "message": "The selected time is no longer available. Please choose another slot."}]}), 400

    def slot_problem():
        available_slots, _ = build_available_slots(
            scheduled_start.date(),
            duration_minutes,
            minimum_duration_minutes=duration_minutes,
            hours_map=booking_hours_map,
            allow_shorter_than_weekday_minimum=True,
        )
        if any(abs(int((slot["start"] - scheduled_start).total_seconds())) < 60 for slot in available_slots):
            return None
        if _hold_on_slot(scheduled_start, duration_minutes, email=email):
            # Same customer, another tab or device. A second checkout would let both be paid.
            return jsonify({
                "error": "You already have a checkout open for this time. Finish it in the other tab or device, "
                "or try again in 10 minutes.",
                "code": "checkout_open",
            }), 409
        return slot_taken()

    # Checked before closing anything: a taken time must not cost them a checkout that still works.
    same_customer_ids = _same_customer_draft_ids(scheduled_start, email, phone, first_name, last_name)
    if not same_customer_ids:
        problem = slot_problem()
        if problem:
            return problem

    own_ids = _held_draft_ids()
    try:
        paid_session_id = _release_checkouts(own_ids)
        if not paid_session_id:
            session.pop(HELD_DRAFTS_SESSION_KEY, None)
            if _release_checkouts([draft_id for draft_id in same_customer_ids if draft_id not in own_ids]):
                # No session id here: it opens the booking, and contact details do not prove who is asking.
                return jsonify({
                    "error": "This booking is already paid. Check your email for the confirmation, or contact us.",
                    "code": "already_paid",
                }), 409
    except (stripe.error.StripeError, StripePaymentError):
        db.session.rollback()
        current_app.logger.exception("Unable to close this customer's previous checkout.")
        return jsonify({"error": CHECKOUT_UNAVAILABLE_MESSAGE}), 503
    if paid_session_id:
        # The confirmation page finishes booking the payment already made.
        return jsonify({
            "error": "You already paid for this booking. We are opening your confirmation.",
            "code": "already_paid",
            "session_id": paid_session_id,
        }), 409

    # Held until the draft is saved, so two customers cannot both reserve the slot.
    _lock_booking_day(scheduled_start.date())
    problem = slot_problem()
    if problem:
        return problem

    booking_fee_percent = load_booking_fee_percent()
    # Charge from the snapshots so add-on discounts are reflected in the total.
    session_price_cents = sum(snapshot["price_cents"] for snapshot in item_snapshots)
    pay_full_amount = parse_bool(payload.get("pay_full_amount"), default=False)
    charge_amount = session_price_cents if pay_full_amount else calculate_booking_fee_amount(session_price_cents, booking_fee_percent)

    if charge_amount <= 0:
        return jsonify({"error": "Payment amount is invalid."}), 400
    # Stripe refuses charges under 50 cents (USD); a tiny discounted total could
    # otherwise produce a deposit it rejects. Never exceed the full price.
    if not pay_full_amount and charge_amount < STRIPE_MINIMUM_CHARGE_CENTS:
        charge_amount = min(session_price_cents, STRIPE_MINIMUM_CHARGE_CENTS)

    # The client shows a total computed from the catalogue it loaded; if prices changed
    # since, refuse rather than charge an amount the client never displayed.
    expected_raw = payload.get("expected_amount_cents")
    if expected_raw not in (None, ""):
        try:
            expected_amount = int(expected_raw)
        except (TypeError, ValueError):
            return jsonify({"errors": [{"field": "expected_amount_cents", "message": "expected_amount_cents must be a whole number."}]}), 400
        if expected_amount != charge_amount:
            return jsonify({
                "error": "Prices have changed since you started. Please review the updated total.",
                "code": "amount_mismatch",
                "expected_amount_cents": charge_amount,
                "total_cents": session_price_cents,
            }), 409

    service_label = _session_options_label(session_options)
    if addon_options:
        service_label = (
            f"{service_label} + "
            + " + ".join(f"{option.name} ({ADDON_DISCOUNT_PERCENT}% add-on)" for option in addon_options)
        )
    payment_note = (
        f"{service_label} - full payment"
        if pay_full_amount
        else f"{service_label} - {booking_fee_percent}% deposit"
    )[:255]  # column width; add-ons can make the label long

    draft = BookingDraft(
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone=phone,
        session_option_id=primary_session_option.id,
        scheduled_start=scheduled_start,
        notes=description or None,
        inspiration_data=json.dumps(inspiration_urls) if inspiration_urls else None,
        pay_full_amount=pay_full_amount,
        amount_cents=charge_amount,
        currency=_payment_currency(),
        payment_note=payment_note,
        expires_at=datetime.utcnow() + CHECKOUT_HOLD_TTL,
    )
    draft.session_option_items = [BookingDraftSessionOption(**snapshot) for snapshot in item_snapshots]
    db.session.add(draft)
    try:
        # Last, so a request refused above never costs anyone their open checkout.
        with db.session.no_autoflush:
            slot_free = _close_lapsed_checkouts(scheduled_start, duration_minutes)
        if not slot_free:
            return slot_taken()
        db.session.commit()
    except (stripe.error.StripeError, StripePaymentError):
        db.session.rollback()
        current_app.logger.exception("Unable to close an earlier checkout for this time.")
        return jsonify({"error": CHECKOUT_UNAVAILABLE_MESSAGE}), 503
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception(
            "Unable to persist booking draft before Stripe checkout creation. "
            "SQLAlchemy error=%s, original error=%s",
            exc,
            getattr(exc, "orig", exc),
        )
        return jsonify({"error": "Unable to start booking right now. Please try again soon."}), 503

    # The hold is saved and the day lock released before the (slow) call to Stripe.
    draft_id = draft.id
    try:
        checkout = _create_stripe_checkout_for_draft(draft, email)
    except Exception:
        current_app.logger.exception("Unable to create a Stripe checkout for booking draft %s.", draft_id)
        db.session.rollback()
        db.session.delete(draft)
        db.session.commit()
        return jsonify({"error": CHECKOUT_UNAVAILABLE_MESSAGE}), 503

    draft.stripe_session_id = checkout.get("id")

    try:
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception(
            "Unable to save Stripe checkout session %s for booking draft %s. "
            "SQLAlchemy error=%s, original error=%s",
            checkout.get("id"),
            draft_id,
            exc,
            getattr(exc, "orig", exc),
        )
        return jsonify({"error": "Unable to initiate booking. Please try again."}), 500

    _remember_held_draft(draft_id)
    return jsonify({
        "checkout_client_secret": checkout.get("client_secret"),
        "hold_minutes": int(CHECKOUT_HOLD_TTL.total_seconds() // 60),
    }), 200


@api_bp.route("/api/payments/stripe/verify-session", methods=["POST"])
def verify_stripe_checkout_session():
    """Verify a Stripe checkout session and create the appointment if payment succeeded.

    Called by the confirmation page after Stripe redirects back from embedded checkout.
    Creates the appointment from the BookingDraft stored in the session metadata.
    """
    payload = request.get_json(silent=True) or {}
    checkout_session_id = (payload.get("session_id") or "").strip()

    if not checkout_session_id:
        return jsonify({"error": "session_id is required."}), 400

    try:
        stripe_session = _stripe_client().checkout.Session.retrieve(checkout_session_id)
    except stripe.error.InvalidRequestError:
        return jsonify({"error": "Booking session not found."}), 400
    except stripe.error.StripeError:
        current_app.logger.exception("Unable to load Stripe checkout session %s.", checkout_session_id)
        return jsonify({"error": "Unable to confirm the payment right now. Please try again in a moment."}), 503

    booking_draft_id = (stripe_session.get("metadata") or {}).get("booking_draft_id")
    if not booking_draft_id:
        return jsonify({"error": "Booking session not found."}), 400

    draft = (
        BookingDraft.query.filter(BookingDraft.id == booking_draft_id)
        .with_for_update()
        .one_or_none()
    )
    if not draft:
        return jsonify({"error": "Booking session not found or expired."}), 404

    if not _stripe_checkout_payment_is_complete(stripe_session):
        checkout_payment_status = (stripe_session.get("payment_status") or "").lower()
        checkout_status = (stripe_session.get("status") or "").lower()
        if checkout_status == "expired":
            return jsonify({"error": "Payment session expired. Please start a new booking.", "payment_status": "expired"}), 400
        _hold_slot_for_delayed_payment(draft, stripe_session)
        return jsonify({"payment_status": "processing", "message": "Payment is still processing."}), 202

    try:
        appointment, payment, should_notify = _fulfill_booking_draft(draft, stripe_session)
        db.session.commit()
    except (IntegrityError, OperationalError):
        # Another request saved first, or the database dropped out. A retry settles both.
        db.session.rollback()
        return jsonify({"error": "Unable to confirm the payment right now. Please try again in a moment."}), 503
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to confirm booking. Please contact us."}), 500

    appointment = TattooAppointment.query.options(
        joinedload(TattooAppointment.client),
        joinedload(TattooAppointment.assigned_admin),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
        joinedload(TattooAppointment.payments),
        joinedload(TattooAppointment.session_option_items),
    ).get(appointment.id)

    if payment and should_notify:
        _notify_for_paid_appointment(appointment, payment)

    return jsonify(serialize_appointment(appointment)), 200


@api_bp.route("/api/payments/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """Stripe webhook — fallback fulfillment path for async or missed redirects.

    If the user closed the browser before the return URL was hit, this ensures
    the appointment is still created once Stripe fires the completed event.
    """
    payload = request.get_data(cache=False, as_text=False)
    signature = request.headers.get("Stripe-Signature", "")
    webhook_secret = (current_app.config.get("STRIPE_WEBHOOK_SECRET") or "").strip()

    try:
        if webhook_secret:
            event = stripe.Webhook.construct_event(payload, signature, webhook_secret)
        else:
            # An unsigned event could be forged to create a "paid" booking for free.
            # Stripe keeps retrying a 503, so nothing is lost once the secret is set.
            current_app.logger.error("STRIPE_WEBHOOK_SECRET is not configured; refusing Stripe webhook.")
            return jsonify({"error": "Webhook is not configured."}), 503
    except ValueError:
        return jsonify({"error": "Invalid Stripe webhook payload."}), 400
    except stripe.error.SignatureVerificationError:
        return jsonify({"error": "Invalid Stripe webhook signature."}), 400

    event_type = event.get("type") or ""
    event_object = ((event.get("data") or {}).get("object")) or {}

    if event_type not in {
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "checkout.session.async_payment_failed",
    }:
        return jsonify({"received": True}), 200

    checkout_session_id = (event_object.get("id") or "").strip()
    if not checkout_session_id:
        current_app.logger.warning("Stripe webhook missing checkout session id.")
        return jsonify({"received": True}), 200

    booking_draft_id = (event_object.get("metadata") or {}).get("booking_draft_id")
    if not booking_draft_id:
        current_app.logger.warning("Stripe webhook session %s has no booking_draft_id metadata.", checkout_session_id)
        return jsonify({"received": True}), 200

    draft = (
        BookingDraft.query.filter(BookingDraft.id == booking_draft_id)
        .with_for_update()
        .one_or_none()
    )
    if not draft:
        current_app.logger.warning("Stripe webhook referenced missing or expired draft %s.", booking_draft_id)
        return jsonify({"received": True}), 200

    if not _stripe_checkout_payment_is_complete(event_object):
        _hold_slot_for_delayed_payment(draft, event_object)
        return jsonify({"received": True, "status": "processing"}), 200

    try:
        appointment, payment, should_notify = _fulfill_booking_draft(draft, event_object)
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception("Unable to fulfill booking draft %s from webhook: %s", booking_draft_id, exc)
        return jsonify({"error": "Unable to process Stripe webhook."}), 500

    appointment = TattooAppointment.query.options(
        joinedload(TattooAppointment.client),
        joinedload(TattooAppointment.payments),
        joinedload(TattooAppointment.session_option_items),
    ).get(appointment.id)
    if payment and should_notify:
        _notify_for_paid_appointment(appointment, payment)

    return jsonify({"received": True}), 200
