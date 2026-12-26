"""Admin services, hourly rate and booking fee."""

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from ..config import db
from ..models import AdminAccount, SessionOption
from .base import (
    _payment_currency,
    admin_required,
    api_bp,
    log_admin_activity,
    parse_bool,
    upsert_json_setting,
)
from .catalog import (
    BOOKING_FEE_SETTING_KEY,
    HOURLY_RATE_SETTING_KEY,
    MINIMUM_BOOKING_FEE_PERCENT,
    load_booking_fee_percent,
)
from .serializers import serialize_session_option


@api_bp.route("/api/admin/settings/hourly-rate", methods=["PUT"])
@admin_required
def admin_update_hourly_rate():
    payload = request.get_json(silent=True) or {}
    hourly_rate_value = payload.get("hourly_rate_cents")
    if hourly_rate_value is None:
        return jsonify({"error": "hourly_rate_cents is required."}), 400
    try:
        hourly_rate_cents = int(hourly_rate_value)
    except (TypeError, ValueError):
        return jsonify({"error": "hourly_rate_cents must be a whole number."}), 400
    if hourly_rate_cents <= 0:
        return jsonify({"error": "hourly_rate_cents must be greater than zero."}), 400

    upsert_json_setting(
        HOURLY_RATE_SETTING_KEY,
        hourly_rate_cents,
        description="Studio billing hourly rate in cents."
    )
    admin: AdminAccount = g.current_admin
    log_admin_activity(
        admin,
        "hourly_rate_update",
        details=f"Updated hourly rate to {hourly_rate_cents} cents.",
        ip_address=request.remote_addr,
    )

    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to save hourly rate."}), 500

    return jsonify(
        {
            "hourly_rate_cents": hourly_rate_cents,
            "currency": _payment_currency(),
        }
    )


@api_bp.route("/api/admin/pricing/session-options", methods=["GET"])
@admin_required
def admin_list_session_options():
    options = SessionOption.query.order_by(SessionOption.duration_minutes.asc()).all()
    return jsonify([serialize_session_option(option) for option in options])


@api_bp.route("/api/admin/pricing/session-options", methods=["POST"])
@admin_required
def admin_create_session_option():
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip() or None
    tagline = (payload.get("tagline") or "").strip() or None
    description = (payload.get("description") or "").strip() or None
    category = (payload.get("category") or "").strip() or None
    duration_raw = payload.get("duration_minutes")
    price_raw = payload.get("price_cents")
    is_active = parse_bool(payload.get("is_active"), default=True)

    errors = []
    try:
        duration_minutes = int(duration_raw)
    except (TypeError, ValueError):
        errors.append("duration_minutes must be a whole number.")
        duration_minutes = None
    try:
        price_cents = int(price_raw)
    except (TypeError, ValueError):
        errors.append("price_cents must be a whole number.")
        price_cents = None
    if duration_minutes is None or duration_minutes <= 0:
        errors.append("duration_minutes must be greater than zero.")
    if price_cents is None or price_cents < 0:
        errors.append("price_cents must be zero or greater.")

    if errors:
        return jsonify({"errors": errors}), 400

    option = SessionOption(
        name=name,
        tagline=tagline,
        description=description,
        category=category,
        duration_minutes=duration_minutes,
        price_cents=price_cents,
        is_active=is_active,
    )
    db.session.add(option)
    admin: AdminAccount = g.current_admin
    try:
        log_admin_activity(
            admin,
            "session_option_create",
            details=f"Created session option {duration_minutes}m at {price_cents} cents.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create session option."}), 500

    return jsonify(serialize_session_option(option)), 201


@api_bp.route("/api/admin/pricing/session-options/<int:option_id>", methods=["PATCH"])
@admin_required
def admin_update_session_option(option_id):
    option = SessionOption.query.get_or_404(option_id)
    payload = request.get_json(silent=True) or {}
    name = payload.get("name")
    duration_raw = payload.get("duration_minutes")
    price_raw = payload.get("price_cents")
    is_active = payload.get("is_active")

    if name is not None:
        option.name = name.strip() or None
    if "tagline" in payload:
        option.tagline = (payload["tagline"] or "").strip() or None
    if "description" in payload:
        option.description = (payload["description"] or "").strip() or None
    if "category" in payload:
        option.category = (payload["category"] or "").strip() or None
    if duration_raw is not None:
        try:
            duration_minutes = int(duration_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "duration_minutes must be a whole number."}), 400
        if duration_minutes <= 0:
            return jsonify({"error": "duration_minutes must be greater than zero."}), 400
        option.duration_minutes = duration_minutes
    if price_raw is not None:
        try:
            price_cents = int(price_raw)
        except (TypeError, ValueError):
            return jsonify({"error": "price_cents must be a whole number."}), 400
        if price_cents < 0:
            return jsonify({"error": "price_cents must be zero or greater."}), 400
        option.price_cents = price_cents
    if is_active is not None:
        option.is_active = parse_bool(is_active)

    admin: AdminAccount = g.current_admin
    try:
        log_admin_activity(
            admin,
            "session_option_update",
            details=f"Updated session option {option.id}.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update session option."}), 500

    return jsonify(serialize_session_option(option))


@api_bp.route("/api/admin/pricing/session-options/<int:option_id>", methods=["DELETE"])
@admin_required
def admin_delete_session_option(option_id):
    option = SessionOption.query.get_or_404(option_id)
    db.session.delete(option)
    admin: AdminAccount = g.current_admin
    try:
        log_admin_activity(
            admin,
            "session_option_delete",
            details=f"Deleted session option {option.id}.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to delete session option."}), 500

    return jsonify({"status": "deleted"})


@api_bp.route("/api/admin/pricing/booking-fee", methods=["PUT"])
@admin_required
def admin_update_booking_fee():
    payload = request.get_json(silent=True) or {}
    raw_value = payload.get("booking_fee_percent")
    try:
        percent = int(raw_value)
    except (TypeError, ValueError):
        return jsonify({"error": "booking_fee_percent must be a whole number."}), 400
    if percent < MINIMUM_BOOKING_FEE_PERCENT:
        return jsonify({"error": f"booking_fee_percent must be at least {MINIMUM_BOOKING_FEE_PERCENT}%."}), 400
    if percent > 100:
        return jsonify({"error": "booking_fee_percent cannot be more than 100%."}), 400

    upsert_json_setting(
        BOOKING_FEE_SETTING_KEY,
        percent,
        description="Percentage of a session price collected when booking.",
    )
    admin: AdminAccount = g.current_admin
    try:
        log_admin_activity(
            admin,
            "booking_fee_update",
            details=f"Updated booking fee to {percent}%.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update booking fee."}), 500

    return jsonify({"booking_fee_percent": load_booking_fee_percent()})
