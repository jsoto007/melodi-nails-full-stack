"""Public read-only pages data, consultations and availability."""

import math
from datetime import date

from flask import jsonify, request, session
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from ..config import db
from ..extensions import limiter
from ..models import Consultation, GalleryItem, SessionOption, TattooCategory, Testimonial
from .base import _parse_pagination, _payment_currency, api_bp, get_current_admin, parse_bool
from .catalog import (
    _load_selected_session_options_from_request_args,
    _session_options_total_duration,
    calculate_session_price_cents,
    load_active_session_options,
    load_booking_fee_percent,
    load_hourly_rate_cents,
)
from .scheduling import (
    BOOKING_TURNAROUND_MINUTES,
    DEFAULT_SLOT_INTERVAL_MINUTES,
    MINIMUM_APPOINTMENT_DURATION_MINUTES,
    _minimum_duration_for_weekday,
    build_available_slots,
    calculate_suggested_duration_minutes,
    fetch_closure_dates,
    fetch_working_hours_json,
    fetch_working_hours_map,
)
from .serializers import serialize_category, serialize_gallery_item, serialize_public_gallery_item, serialize_session_option


@api_bp.route("/api/gallery/categories", methods=["GET"])
def list_gallery_categories():
    include_inactive = parse_bool(request.args.get("include_inactive"), default=False)
    query = TattooCategory.query.order_by(TattooCategory.name.asc())
    if not include_inactive:
        query = query.filter_by(is_active=True)
    categories = query.all()
    return jsonify([serialize_category(category) for category in categories])


@api_bp.route("/api/gallery", methods=["GET"])
def list_gallery():
    category_id = request.args.get("category_id", type=int)
    category_name = request.args.get("category", type=str)
    include_unpublished = (
        parse_bool(request.args.get("include_unpublished"), default=False) and get_current_admin() is not None
    )

    base_query = GalleryItem.query

    if not include_unpublished:
        base_query = base_query.filter(GalleryItem.is_published.is_(True))

    if category_id:
        base_query = base_query.filter(GalleryItem.category_id == category_id)
    elif category_name:
        category_name = category_name.strip()
        if category_name:
            base_query = base_query.join(GalleryItem.category).filter(func.lower(TattooCategory.name) == category_name.lower())

    page, per_page = _parse_pagination()
    total = base_query.count()

    items = (
        base_query.options(joinedload(GalleryItem.category), joinedload(GalleryItem.uploaded_by))
        .order_by(GalleryItem.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    serialize_item = serialize_gallery_item if session.get("role") == "admin" else serialize_public_gallery_item
    total_pages = math.ceil(total / per_page) if per_page else 1

    return jsonify(
        {
            "items": [serialize_item(item) for item in items],
            "meta": {
                "page": page,
                "per_page": per_page,
                "total": total,
                "pages": total_pages,
            },
        }
    )


@api_bp.route("/api/testimonials", methods=["GET"])
def list_testimonials():
    items = Testimonial.query.order_by(Testimonial.id.asc()).all()
    return jsonify(
        [
            {
                "id": item.id,
                "name": item.name,
                "quote": item.quote,
                "rating": item.rating,
            }
            for item in items
        ]
    )


@api_bp.route("/api/consultations", methods=["POST"])
@limiter.limit("3 per minute")
def create_consultation():
    payload = request.get_json(silent=True) or {}
    required_fields = ("name", "email", "placement", "description")
    errors = []

    for field in required_fields:
        value = (payload.get(field) or "").strip()
        if not value:
            errors.append({"field": field, "message": "This field is required."})

    if errors:
        return jsonify({"errors": errors}), 400

    consultation = Consultation(
        name=payload["name"].strip(),
        email=payload["email"].strip(),
        phone=(payload.get("phone") or "").strip() or None,
        preferred_date=(payload.get("preferred_date") or "").strip() or None,
        placement=payload["placement"].strip(),
        description=payload["description"].strip(),
    )

    db.session.add(consultation)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to process request"}), 500

    return jsonify({"id": consultation.id, "status": "received"}), 201


@api_bp.route("/api/availability/config", methods=["GET"])
def public_availability_config():
    operating_hours = fetch_working_hours_json()
    closures = sorted({closure.isoformat() for closure in fetch_closure_dates()})
    return jsonify(
        {
            "operating_hours": operating_hours,
            "closures": closures,
            "slot_interval_minutes": DEFAULT_SLOT_INTERVAL_MINUTES,
            "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
        }
    )


@api_bp.route("/api/availability", methods=["GET"])
def public_availability_slots():
    date_raw = request.args.get("date", type=str)
    if not date_raw:
        return jsonify({"error": "Query parameter 'date' is required (YYYY-MM-DD)."}), 400
    try:
        target_date = date.fromisoformat(date_raw)
    except ValueError:
        return jsonify({"error": "Invalid date format; use YYYY-MM-DD."}), 400

    duration_param = request.args.get("duration_minutes", type=int)
    session_options, selection_error = _load_selected_session_options_from_request_args()
    if selection_error:
        payload, status = selection_error
        has_explicit_session_selection = bool(
            request.args.get("session_option_id")
            or request.args.get("session_option_ids")
            or request.args.getlist("session_option_ids")
        )
        if has_explicit_session_selection:
            return jsonify(payload), status

    placement = request.args.get("placement")
    size = request.args.get("size")

    working_hours_map = fetch_working_hours_map()
    weekday = target_date.weekday()
    day_minimum = _minimum_duration_for_weekday(weekday, hours_map=working_hours_map)

    duration_minutes = None
    if session_options:
        duration_minutes = _session_options_total_duration(session_options)
    else:
        duration_minutes = duration_param or calculate_suggested_duration_minutes(placement, size)
        if duration_minutes % DEFAULT_SLOT_INTERVAL_MINUTES != 0:
            duration_minutes = int(
                round(duration_minutes / DEFAULT_SLOT_INTERVAL_MINUTES) * DEFAULT_SLOT_INTERVAL_MINUTES
            )

    slots, window = build_available_slots(
        target_date,
        duration_minutes,
        minimum_duration_minutes=day_minimum,
        hours_map=working_hours_map,
        allow_shorter_than_weekday_minimum=True,
    )
    return jsonify(
        {
            "date": target_date.isoformat(),
            "duration_minutes": duration_minutes,
            "slot_interval_minutes": DEFAULT_SLOT_INTERVAL_MINUTES,
            "turnaround_minutes": BOOKING_TURNAROUND_MINUTES,
            "minimum_duration_minutes": day_minimum,
            "working_window": window,
            "session_options": [serialize_session_option(option) for option in session_options],
            "slots": [
                {
                    "start": slot["start"].isoformat(),
                    "end": slot["end"].isoformat(),
                }
                for slot in slots
            ],
            "fully_booked": window is not None and not slots,
            "is_closed": window is None,
        }
    )


@api_bp.route("/api/appointments/suggest-duration", methods=["GET"])
def suggest_duration():
    placement = request.args.get("placement")
    size = request.args.get("size")
    suggested_minutes = calculate_suggested_duration_minutes(placement, size)
    return jsonify(
        {
            "suggested_duration_minutes": suggested_minutes,
            "suggested_duration_hours": round(suggested_minutes / 60.0, 2),
        }
    )


@api_bp.route("/api/pricing/hourly-rate", methods=["GET"])
def pricing_hourly_rate():
    return jsonify(
        {
            "hourly_rate_cents": load_hourly_rate_cents(),
            "currency": _payment_currency(),
            "booking_fee_percent": load_booking_fee_percent(),
            "session_options": [serialize_session_option(option) for option in load_active_session_options()],
        }
    )


@api_bp.route("/api/pricing/session-options", methods=["GET"])
def pricing_session_options():
    options = load_active_session_options()
    return jsonify([serialize_session_option(option) for option in options])


@api_bp.route("/api/pricing/estimate", methods=["GET"])
def pricing_estimate():
    session_option_id = request.args.get("session_option_id")
    session_option = None
    if session_option_id is not None:
        try:
            option_id = int(session_option_id)
        except (TypeError, ValueError):
            return jsonify({"error": "session_option_id must be a whole number."}), 400
        session_option = SessionOption.query.filter_by(id=option_id, is_active=True).first()
        if not session_option:
            return jsonify({"error": "Session option not found."}), 404

    duration_param = request.args.get("duration_minutes")
    total_cents = 0
    duration_minutes = None
    if session_option:
        duration_minutes = session_option.duration_minutes
        total_cents = session_option.price_cents
    else:
        if duration_param is None:
            return jsonify({"error": "duration_minutes is required."}), 400
        try:
            duration_minutes = int(duration_param)
        except (TypeError, ValueError):
            return jsonify({"error": "duration_minutes must be a number."}), 400
        if duration_minutes <= 0:
            return jsonify({"error": "duration_minutes must be greater than zero."}), 400
        total_cents = calculate_session_price_cents(duration_minutes)

    return jsonify(
        {
            "duration_minutes": duration_minutes,
            "total_cents": total_cents,
            "hourly_rate_cents": load_hourly_rate_cents(),
            "session_option": serialize_session_option(session_option) if session_option else None,
            "currency": _payment_currency(),
        }
    )
