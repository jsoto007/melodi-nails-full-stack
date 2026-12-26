"""Stripe checkout lifecycle: slot holds, payment status and turning paid drafts into bookings."""

import json
import secrets
from datetime import datetime, timedelta, timezone

import stripe
from flask import current_app, request
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

from ..config import db
from ..emails import send_booking_confirmation_email, send_internal_booking_notification
from ..models import (
    AppointmentAsset,
    AppointmentPayment,
    AppointmentSessionOption,
    BookingDraft,
    BookingDraftSessionOption,
    ClientAccount,
    SessionOption,
    TattooAppointment,
)
from .base import _payment_currency, _stripe_payments_active
from .catalog import (
    _session_options_label,
    _session_options_total_duration,
    _session_options_total_price,
    calculate_session_price_cents,
    load_booking_fee_percent,
)
from .scheduling import _held_draft_ids, _lock_booking_day, _paid_booking_conflicts, _unbooked_checkouts


STRIPE_MINIMUM_CHARGE_CENTS = 50
# A checkout reserves its time slot for this long. Stripe refuses sessions that
# expire in less than 30 minutes, so the customer can still pay after the hold ends,
# until someone else takes the time: _close_lapsed_checkouts closes theirs first.
CHECKOUT_HOLD_TTL = timedelta(minutes=10)
CHECKOUT_SESSION_TTL = timedelta(minutes=31)
# How long a lapsed checkout may turn out to be paid but not booked yet. Stripe
# retries a failed webhook for up to three days.
LAPSED_CHECKOUT_WINDOW = timedelta(days=3)
# Bank debits finish the checkout at once but settle days later.
PENDING_PAYMENT_HOLD_TTL = timedelta(days=7)
CHECKOUT_UNAVAILABLE_MESSAGE = "Unable to start checkout right now. Please try again soon."
SLOT_CHECK_FAILED_MESSAGE = "Unable to confirm this time is free right now. Please try again in a moment."


class StripePaymentError(Exception):
    pass


class StripePaymentPendingError(StripePaymentError):
    pass


class StripePaymentTerminalError(StripePaymentError):
    pass


def _stripe_get(value, key, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _stripe_client():
    api_key = current_app.config.get("STRIPE_SECRET_KEY")
    if not api_key:
        raise StripePaymentError("Stripe payments are not configured.")
    stripe.api_key = api_key
    return stripe


def _public_client_base_url() -> str:
    configured = (current_app.config.get("CLIENT_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    base_url = request.host_url.rstrip("/")
    # Live Stripe checkouts only accept https return URLs.
    if current_app.config.get("SESSION_COOKIE_SECURE") and base_url.startswith("http://"):
        base_url = f"https://{base_url[len('http://'):]}"
    return base_url


def _create_stripe_checkout_for_draft(draft: BookingDraft, contact_email: str | None) -> dict:
    """Create a Stripe embedded checkout session for a BookingDraft.

    The appointment is NOT created yet — it is created only after payment succeeds.
    The draft ID is stored in session metadata so it can be retrieved on fulfillment.
    """
    base_url = _public_client_base_url()
    selected_items = list(getattr(draft, "session_option_items", None) or [])
    product_description = _session_options_label(
        selected_items,
        fallback=draft.session_option.name if draft.session_option and draft.session_option.name else "Nail appointment",
    )
    checkout = _stripe_client().checkout.Session.create(
        mode="payment",
        ui_mode="embedded",
        return_url=f"{base_url}/booking/confirmation?session_id={{CHECKOUT_SESSION_ID}}",
        customer_email=contact_email or None,
        expires_at=int((datetime.now(timezone.utc) + CHECKOUT_SESSION_TTL).timestamp()),
        metadata={"booking_draft_id": str(draft.id)},
        line_items=[
            {
                "quantity": 1,
                "price_data": {
                    "currency": draft.currency.lower(),
                    "unit_amount": draft.amount_cents,
                    "product_data": {
                        "name": draft.payment_note or "Nail appointment",
                        "description": product_description,
                    },
                },
            }
        ],
    )
    return checkout


def _status_for_paid_booking(slot_taken: bool) -> str:
    """Choose the status of a booking whose payment Stripe has just confirmed.

    ``slot_taken`` is True in the rare case where the time was filled while the
    customer was paying (the hold ran out, or the studio blocked the time). The
    money has been collected, so the booking is always recorded, and the studio's
    email is flagged either way.
    """
    # TODO(human): decide what a paid booking becomes when its slot was taken.
    return "pending"


def _fulfill_booking_draft(
    draft: BookingDraft,
    stripe_session: dict,
) -> tuple[TattooAppointment, AppointmentPayment, bool]:
    """Create a TattooAppointment and AppointmentPayment from a fulfilled BookingDraft.

    Idempotent: if the draft already has a fulfilled_appointment_id the existing
    appointment is returned without creating a duplicate.
    """
    if draft.fulfilled_appointment_id:
        appointment = TattooAppointment.query.options(
            joinedload(TattooAppointment.client),
            joinedload(TattooAppointment.payments),
            joinedload(TattooAppointment.session_option_items),
        ).get(draft.fulfilled_appointment_id)
        payment = next(
            (p for p in (appointment.payments or []) if p.provider == "stripe"),
            None,
        )
        return appointment, payment, False

    # Before the day lock below, so a slow Stripe never blocks other customers.
    receipt_url = None
    payment_intent_id = stripe_session.get("payment_intent")
    if payment_intent_id:
        try:
            payment_intent = _stripe_client().PaymentIntent.retrieve(payment_intent_id)
            charges_container = _stripe_get(payment_intent, "charges")
            charges = _stripe_get(charges_container, "data", []) or []
            if charges:
                receipt_url = _stripe_get(charges[0], "receipt_url")
        except Exception:
            pass

    email = (draft.email or "").strip().lower()
    existing_client = ClientAccount.query.filter(func.lower(ClientAccount.email) == email).first()
    if existing_client:
        client_account = existing_client
        if draft.first_name and not client_account.first_name:
            client_account.first_name = draft.first_name
        if draft.last_name and not client_account.last_name:
            client_account.last_name = draft.last_name
        if draft.phone and not client_account.phone:
            client_account.phone = draft.phone
    else:
        client_account = ClientAccount(
            first_name=draft.first_name,
            last_name=draft.last_name,
            email=email,
            phone=draft.phone,
            is_guest=True,
            role="user",
        )
        db.session.add(client_account)
        db.session.flush()

    draft_items = list(getattr(draft, "session_option_items", None) or [])
    if not draft_items and draft.session_option:
        draft_items = [
            BookingDraftSessionOption(
                session_option_id=draft.session_option.id,
                position=0,
                name=draft.session_option.name,
                category=draft.session_option.category,
                duration_minutes=draft.session_option.duration_minutes,
                price_cents=draft.session_option.price_cents,
                list_price_cents=draft.session_option.price_cents,
                discount_percent=0,
            )
        ]
    session_option = SessionOption.query.get(draft.session_option_id)
    total_duration_minutes = _session_options_total_duration(draft_items)
    contact_name = f"{draft.first_name} {draft.last_name}".strip()
    booked_minutes = total_duration_minutes or (session_option.duration_minutes if session_option else None)

    _lock_booking_day(draft.scheduled_start.date())
    slot_taken = _paid_booking_conflicts(draft.scheduled_start, booked_minutes)

    appointment = TattooAppointment(
        reference_code=generate_reference_code(),
        client=client_account,
        client_description=draft.notes or None,
        scheduled_start=draft.scheduled_start,
        duration_minutes=booked_minutes,
        suggested_duration_minutes=booked_minutes,
        status=_status_for_paid_booking(slot_taken),
        placement_notes=draft.notes or None,
        session_option=session_option,
    )
    appointment.contact_name = contact_name
    appointment.contact_email = draft.email
    appointment.contact_phone = draft.phone
    if client_account.is_guest:
        appointment.guest_name = contact_name
        appointment.guest_email = draft.email
        appointment.guest_phone = draft.phone

    db.session.add(appointment)
    db.session.flush()

    appointment_items = [
        AppointmentSessionOption(
            appointment=appointment,
            session_option_id=item.session_option_id,
            position=item.position,
            name=item.name,
            category=item.category,
            duration_minutes=item.duration_minutes,
            price_cents=item.price_cents,
            list_price_cents=item.list_price_cents if item.list_price_cents is not None else item.price_cents,
            discount_percent=int(item.discount_percent or 0),
        )
        for item in draft_items
    ]
    if appointment_items:
        db.session.add_all(appointment_items)

    assets = []
    if draft.inspiration_data:
        try:
            urls = json.loads(draft.inspiration_data)
            for url in urls:
                if url and isinstance(url, str):
                    assets.append(AppointmentAsset(
                        appointment=appointment,
                        kind="inspiration_image",
                        file_url=url,
                        is_visible_to_client=True,
                    ))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    if draft.notes:
        assets.append(AppointmentAsset(
            appointment=appointment,
            kind="description",
            note_text=draft.notes,
            is_visible_to_client=True,
        ))

    if assets:
        db.session.add_all(assets)

    amount_total = int(stripe_session.get("amount_total") or draft.amount_cents)
    checkout_session_id = stripe_session.get("id", "")
    payment = AppointmentPayment(
        appointment=appointment,
        provider="stripe",
        provider_payment_id=checkout_session_id,
        status="paid",
        amount_cents=amount_total,
        currency=(stripe_session.get("currency") or draft.currency or "usd").upper(),
        receipt_url=receipt_url,
        note=draft.payment_note or "Stripe Checkout payment",
    )
    db.session.add(payment)

    draft.fulfilled_appointment_id = appointment.id

    return appointment, payment, True


def generate_reference_code():
    prefix = datetime.utcnow().strftime("APT%Y%m%d")
    for _ in range(5):
        candidate = f"{prefix}-{secrets.token_hex(2).upper()}"
        if not TattooAppointment.query.filter_by(reference_code=candidate).first():
            return candidate
    return f"{prefix}-{int(datetime.utcnow().timestamp())}"


def sync_checkout_payment_for_appointment(
    appointment: TattooAppointment,
    checkout_session_id: str | None,
    *,
    checkout_session: dict | None = None,
):
    if not appointment or not checkout_session_id:
        raise StripePaymentError("Stripe session is required.")

    existing_payment = next(
        (
            payment
            for payment in (appointment.payments or [])
            if payment.provider == "stripe" and payment.provider_payment_id == checkout_session_id
        ),
        None,
    )

    if existing_payment and existing_payment.status == "paid":
        if appointment.status == "awaiting_payment":
            appointment.status = "pending"
        return existing_payment

    checkout = checkout_session or _stripe_client().checkout.Session.retrieve(checkout_session_id)
    if str(checkout.get("client_reference_id") or "") != str(appointment.id):
        raise StripePaymentError("Stripe session does not match this appointment.")

    payment_intent_id = checkout.get("payment_intent")
    payment_intent = _stripe_client().PaymentIntent.retrieve(payment_intent_id) if payment_intent_id else None
    payment_intent_status = _stripe_get(payment_intent, "status") if payment_intent else None
    checkout_payment_status = (checkout.get("payment_status") or "").lower()
    checkout_status = (checkout.get("status") or "").lower()

    if checkout_payment_status != "paid" and payment_intent_status != "succeeded":
        if checkout_status == "expired" or payment_intent_status in {"canceled", "requires_payment_method"}:
            if existing_payment:
                existing_payment.status = "failed"
            if appointment.status == "awaiting_payment":
                appointment.status = "payment_expired" if checkout_status == "expired" else "payment_failed"
            raise StripePaymentTerminalError("Stripe payment was not completed.")
        raise StripePaymentPendingError("Stripe payment is still processing.")

    amount_total = int(checkout.get("amount_total") or 0)
    receipt_url = None
    charges_container = _stripe_get(payment_intent, "charges")
    charges = _stripe_get(charges_container, "data", []) or []
    if charges:
        first_charge = charges[0]
        receipt_url = _stripe_get(first_charge, "receipt_url")

    if not existing_payment:
        existing_payment = AppointmentPayment(
            appointment=appointment,
            provider="stripe",
            provider_payment_id=checkout_session_id,
            status="paid",
            amount_cents=amount_total,
            currency=(checkout.get("currency") or _payment_currency()).upper(),
            receipt_url=receipt_url,
            note="Stripe Checkout payment",
        )
        db.session.add(existing_payment)
    else:
        existing_payment.status = "paid"
        existing_payment.amount_cents = amount_total or existing_payment.amount_cents
        existing_payment.currency = (checkout.get("currency") or existing_payment.currency or _payment_currency()).upper()
        existing_payment.receipt_url = receipt_url or existing_payment.receipt_url
        existing_payment.note = existing_payment.note or "Stripe Checkout payment"

    if appointment.status == "awaiting_payment":
        appointment.status = "pending"

    return existing_payment


def _load_appointment_for_payment(appointment_id: int | str | None):
    if appointment_id in {None, ""}:
        return None
    try:
        normalized_id = int(appointment_id)
    except (TypeError, ValueError):
        return None
    return TattooAppointment.query.options(
        joinedload(TattooAppointment.client),
        joinedload(TattooAppointment.assigned_admin),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.admin_uploader),
        joinedload(TattooAppointment.assets).joinedload(AppointmentAsset.client_uploader),
        joinedload(TattooAppointment.payments),
        joinedload(TattooAppointment.session_option),
        joinedload(TattooAppointment.session_option_items),
    ).get(normalized_id)


def _notify_for_paid_appointment(appointment: TattooAppointment, payment: AppointmentPayment):
    booking_fee_percent = load_booking_fee_percent()
    appointment_items = list(getattr(appointment, "session_option_items", None) or [])
    session_price_cents = (
        _session_options_total_price(appointment_items)
        if appointment_items
        else (
            appointment.session_option.price_cents
            if appointment.session_option
            else calculate_session_price_cents(appointment.duration_minutes)
        )
    )
    charge_amount = payment.amount_cents
    pay_full_amount = charge_amount >= session_price_cents if session_price_cents else False
    schedule_conflict = _paid_booking_conflicts(
        appointment.scheduled_start, appointment.duration_minutes, ignore_appointment_id=appointment.id
    )
    if schedule_conflict:
        current_app.logger.error("Paid booking %s overlaps another appointment.", appointment.reference_code)
    send_booking_confirmation_email(
        appointment,
        charge_amount_cents=charge_amount,
        session_price_cents=session_price_cents,
        booking_fee_percent=booking_fee_percent,
        pay_full_amount=pay_full_amount,
        receipt_url=payment.receipt_url,
    )
    send_internal_booking_notification(
        appointment,
        charge_amount_cents=charge_amount,
        session_price_cents=session_price_cents,
        booking_fee_percent=booking_fee_percent,
        pay_full_amount=pay_full_amount,
        receipt_url=payment.receipt_url,
        schedule_conflict=schedule_conflict,
    )


def _stripe_checkout_payment_is_complete(stripe_session: dict) -> bool:
    checkout_payment_status = (stripe_session.get("payment_status") or "").lower()
    if checkout_payment_status == "paid":
        return True

    payment_intent_id = stripe_session.get("payment_intent")
    if not payment_intent_id:
        return False

    try:
        payment_intent = _stripe_client().PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError:
        return False

    return (_stripe_get(payment_intent, "status") or "").lower() == "succeeded"


def _checkout_is_over(stripe_session_id: str) -> bool:
    """True when a checkout Stripe refused to expire can no longer collect money."""
    client = _stripe_client()
    try:
        checkout = client.checkout.Session.retrieve(stripe_session_id)
    except stripe.error.InvalidRequestError as exc:
        # Unknown to this Stripe account, e.g. after switching between test and live keys.
        if exc.code == "resource_missing":
            return True
        raise
    status = (checkout.get("status") or "").lower()
    if status == "expired":
        return True
    if status != "complete":
        raise StripePaymentError("The previous checkout is still open.")
    intent_id = checkout.get("payment_intent")
    if (checkout.get("payment_status") or "").lower() != "unpaid" or not intent_id:
        return False
    return _delayed_payment_failed(intent_id)


def _delayed_payment_failed(intent_id: str) -> bool:
    """Delayed methods (bank debits) complete the checkout first and can fail days later."""
    intent = _stripe_client().PaymentIntent.retrieve(intent_id)
    return _stripe_get(intent, "status") in {"requires_payment_method", "canceled"}


def _hold_slot_for_delayed_payment(draft: BookingDraft, checkout: dict) -> None:
    """Keep the time reserved while a finished checkout settles, or free it if the payment failed."""
    if (checkout.get("status") or "").lower() != "complete" or draft.fulfilled_appointment_id:
        return
    intent_id = checkout.get("payment_intent")
    try:
        failed = bool(intent_id) and _delayed_payment_failed(intent_id)
    except stripe.error.StripeError:
        failed = False  # Unknown: keeping the time is safer than selling it twice.
    if failed:
        draft.expires_at = datetime.utcnow()
    else:
        # Counted from the start, so repeated checks cannot extend it forever.
        draft.expires_at = max(draft.expires_at, draft.created_at + PENDING_PAYMENT_HOLD_TTL)
    db.session.commit()


def _release_checkouts(draft_ids: list[str]) -> str | None:
    """Close unpaid checkouts so their slots free up and they can no longer be paid.

    Returns the Stripe session id of one that was already paid but not booked yet:
    the caller must not start another, or the customer pays twice. Raises when
    Stripe cannot say, for the same reason.
    """
    if not draft_ids:
        return None
    # Not filtered by expiry: a payment can still be waiting to be booked long after.
    drafts = (
        BookingDraft.query.with_entities(BookingDraft.id, BookingDraft.stripe_session_id)
        .filter(
            BookingDraft.id.in_(draft_ids),
            BookingDraft.fulfilled_appointment_id.is_(None),
            BookingDraft.stripe_session_id.isnot(None),
        )
        .all()
    )
    released = []
    for draft_id, stripe_session_id in drafts:
        if not _close_checkout(stripe_session_id):
            return stripe_session_id
        released.append(draft_id)
    if released:
        _mark_checkouts_closed(released)
        db.session.commit()
    return None


def _close_checkout(stripe_session_id: str) -> bool:
    """Make sure a checkout can no longer be paid. False when it already was."""
    try:
        _stripe_client().checkout.Session.expire(stripe_session_id)
    except stripe.error.InvalidRequestError:
        # Only an open session can be expired, so this one was paid or ran out.
        return _checkout_is_over(stripe_session_id)
    return True


def _mark_checkouts_closed(draft_ids: list[str]) -> None:
    """End the holds. A hold that ends when it began means Stripe confirmed nothing is owed."""
    if draft_ids:
        BookingDraft.query.filter(BookingDraft.id.in_(draft_ids)).update(
            {BookingDraft.expires_at: BookingDraft.created_at}, synchronize_session=False
        )


def _close_lapsed_checkouts(start: datetime, duration_minutes: int) -> bool:
    """Close checkouts whose hold on this time ran out but which could still be paid.

    Call it under the day lock, right before giving the time to someone else, and
    commit with the new booking. Returns False when one of them was paid after all:
    the time is taken, and the caller's pending changes have been rolled back.
    Raises when Stripe cannot say, because the time might then be sold twice.
    """
    if not _stripe_payments_active():
        return True
    now = datetime.utcnow()
    end = start + timedelta(minutes=duration_minutes)
    lapsed = _unbooked_checkouts(
        start,
        end,
        BookingDraft.stripe_session_id.isnot(None),
        BookingDraft.created_at > now - LAPSED_CHECKOUT_WINDOW,
        BookingDraft.expires_at > BookingDraft.created_at,  # not closed already
        # This browser's own hold never blocked it, so it can be open and current.
        or_(BookingDraft.expires_at <= now, BookingDraft.id.in_(_held_draft_ids())),
    )
    closed = []
    for draft_id, stripe_session_id, *_ in lapsed:
        if _close_checkout(stripe_session_id):
            closed.append(draft_id)
            continue
        db.session.rollback()
        _mark_checkouts_closed(closed)
        # Reserve it again until the webhook or the confirmation page books it.
        BookingDraft.query.filter(BookingDraft.id == draft_id).update(
            {BookingDraft.expires_at: now + PENDING_PAYMENT_HOLD_TTL}, synchronize_session=False
        )
        db.session.commit()
        return False
    _mark_checkouts_closed(closed)
    return True


def _same_customer_draft_ids(start: datetime, email: str, phone: str, first_name: str, last_name: str) -> list[str]:
    """This customer's own holds on this time, when the browser cookie was lost.

    Happens when the reply never arrived or they switched browsers. Email alone is
    not enough: anyone who knows it could close someone else's checkout.
    """

    def identity(phone_value, *names):
        digits = "".join(ch for ch in (phone_value or "") if ch.isdigit())
        return (digits, *((name or "").strip().casefold() for name in names))

    rows = BookingDraft.query.with_entities(
        BookingDraft.id, BookingDraft.phone, BookingDraft.first_name, BookingDraft.last_name
    ).filter(
        BookingDraft.fulfilled_appointment_id.is_(None),
        BookingDraft.expires_at > datetime.utcnow(),
        BookingDraft.scheduled_start == start,
        func.lower(BookingDraft.email) == email,
    )
    wanted = identity(phone, first_name, last_name)
    return [row.id for row in rows if identity(row.phone, row.first_name, row.last_name) == wanted]
