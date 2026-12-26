"""Services, add-ons, prices and booking-fee rules."""

import math

from flask import request

from ..models import SessionOption
from .base import load_json_setting


HOURLY_RATE_SETTING_KEY = "studio_hourly_rate_cents"
DEFAULT_HOURLY_RATE_CENTS = 20000
BOOKING_FEE_SETTING_KEY = "booking_fee_percent"
# Services added from the pre-checkout add-ons step (a category the client has not
# booked from yet) are discounted by this much. Enforced here, never trusted from the client.
ADDON_DISCOUNT_PERCENT = 10
DEFAULT_BOOKING_FEE_PERCENT = 20
MINIMUM_BOOKING_FEE_PERCENT = 20


def load_active_session_options():
    return (
        SessionOption.query.filter(SessionOption.is_active.is_(True))
        .order_by(SessionOption.duration_minutes.asc())
        .all()
    )


def _session_option_category_key(option: SessionOption | None) -> str:
    return ((option.category if option else None) or "Otros").strip().casefold()


def _coerce_session_option_ids(raw_value) -> tuple[list[int], str | None]:
    if raw_value is None or raw_value == "":
        return [], None

    raw_items = raw_value if isinstance(raw_value, list) else [raw_value]
    option_ids: list[int] = []
    for item in raw_items:
        if isinstance(item, str) and "," in item:
            candidates = item.split(",")
        else:
            candidates = [item]
        for candidate in candidates:
            if candidate in {None, ""}:
                continue
            try:
                option_id = int(candidate)
            except (TypeError, ValueError):
                return [], "Session options must be whole numbers."
            option_ids.append(option_id)
    return option_ids, None


def _load_selected_session_options_from_payload(payload: dict) -> tuple[list[SessionOption], list[dict]]:
    raw_ids = payload.get("session_option_ids")
    if raw_ids is None or raw_ids == "":
        raw_ids = payload.get("session_option_id")
    option_ids, error = _coerce_session_option_ids(raw_ids)
    if error:
        return [], [{"field": "session_option_ids", "message": error}]
    return _load_selected_session_options(option_ids)


def _load_selected_session_options_from_request_args() -> tuple[list[SessionOption], tuple[dict, int] | None]:
    raw_ids = request.args.getlist("session_option_ids")
    if not raw_ids:
        raw_ids = request.args.get("session_option_ids") or request.args.get("session_option_id")
    option_ids, error = _coerce_session_option_ids(raw_ids)
    if error:
        return [], ({"error": error}, 400)
    options, errors = _load_selected_session_options(option_ids)
    if errors:
        status = 404 if any(error["message"] == "Session option not found." for error in errors) else 400
        return [], ({"errors": errors, "error": errors[0]["message"]}, status)
    return options, None


def _load_selected_session_options(option_ids: list[int]) -> tuple[list[SessionOption], list[dict]]:
    errors: list[dict] = []
    if not option_ids:
        return [], [{"field": "session_option_ids", "message": "Please choose at least one nail service."}]
    if len(option_ids) != len(set(option_ids)):
        errors.append({"field": "session_option_ids", "message": "Choose each nail service only once."})

    options_by_id = {
        option.id: option
        for option in SessionOption.query.filter(SessionOption.id.in_(set(option_ids))).all()
    }
    selected_options: list[SessionOption] = []
    for option_id in option_ids:
        option = options_by_id.get(option_id)
        if not option or not option.is_active:
            errors.append({"field": "session_option_ids", "message": "Session option not found."})
            continue
        selected_options.append(option)

    seen_categories: set[str] = set()
    for option in selected_options:
        category_key = _session_option_category_key(option)
        if category_key in seen_categories:
            errors.append({
                "field": "session_option_ids",
                "message": "Choose only one nail service per category.",
            })
            break
        seen_categories.add(category_key)

    if errors:
        return [], errors
    return selected_options, []


def _session_options_total_duration(options) -> int:
    return sum(max(0, int(option.duration_minutes or 0)) for option in options)


def _session_options_total_price(options) -> int:
    return sum(max(0, int(option.price_cents or 0)) for option in options)


def _session_options_label(options, fallback: str = "Nail appointment") -> str:
    names = [
        (getattr(option, "name", None) or f"Service {getattr(option, 'session_option_id', '')}").strip()
        for option in options
        if option
    ]
    names = [name for name in names if name]
    if not names:
        return fallback
    return " + ".join(names)


def _serialize_session_option_snapshot(item):
    if not item:
        return None
    return {
        "id": item.session_option_id,
        "name": item.name,
        "category": item.category,
        "duration_minutes": item.duration_minutes,
        "price_cents": item.price_cents,
        # Rows written before add-ons existed have no list price: it equals the charged price.
        "list_price_cents": item.list_price_cents if getattr(item, "list_price_cents", None) is not None else item.price_cents,
        "discount_percent": int(getattr(item, "discount_percent", 0) or 0),
    }


def _discounted_price_cents(price_cents: int, percent: int) -> int:
    """Integer-cent price after a percentage discount; the discount is rounded half up."""
    price = max(0, int(price_cents or 0))
    pct = max(0, min(100, int(percent or 0)))
    if not pct:
        return price
    discount = (price * pct + 50) // 100
    return max(0, price - discount)


def _build_session_option_snapshot(option: SessionOption, position: int, discount_percent: int = 0) -> dict:
    list_price = max(0, int(option.price_cents or 0))
    return {
        "session_option_id": option.id,
        "position": position,
        "name": option.name,
        "category": option.category,
        "duration_minutes": option.duration_minutes,
        "price_cents": _discounted_price_cents(list_price, discount_percent),
        "list_price_cents": list_price,
        "discount_percent": int(discount_percent or 0),
    }


def _load_selected_addon_options(payload: dict, main_options: list[SessionOption]) -> tuple[list[SessionOption], list[dict]]:
    """Add-ons are optional extra services, each from a category the main selection
    does not already cover. They get ADDON_DISCOUNT_PERCENT off."""
    option_ids, error = _coerce_session_option_ids(payload.get("addon_session_option_ids"))
    if error:
        return [], [{"field": "addon_session_option_ids", "message": error}]
    if not option_ids:
        return [], []
    if len(option_ids) != len(set(option_ids)):
        return [], [{"field": "addon_session_option_ids", "message": "Choose each add-on only once."}]

    main_ids = {option.id for option in main_options}
    main_categories = {_session_option_category_key(option) for option in main_options}
    options_by_id = {
        option.id: option
        for option in SessionOption.query.filter(SessionOption.id.in_(set(option_ids))).all()
    }
    addons: list[SessionOption] = []
    seen_categories: set[str] = set()
    for option_id in option_ids:
        option = options_by_id.get(option_id)
        if not option or not option.is_active:
            return [], [{"field": "addon_session_option_ids", "message": "Add-on not found."}]
        if option.id in main_ids:
            return [], [{"field": "addon_session_option_ids", "message": "That service is already in your booking."}]
        category_key = _session_option_category_key(option)
        if category_key in main_categories or category_key in seen_categories:
            return [], [{
                "field": "addon_session_option_ids",
                "message": "Add-ons must come from a category you have not booked from yet.",
            }]
        seen_categories.add(category_key)
        addons.append(option)
    return addons, []


def calculate_booking_fee_amount(total_cents: int, percent: int) -> int:
    if total_cents <= 0:
        return 0
    percent_value = max(percent, MINIMUM_BOOKING_FEE_PERCENT)
    fee = math.ceil(total_cents * percent_value / 100.0)
    return min(total_cents, max(fee, 1))


def load_booking_fee_percent() -> int:
    raw_value = load_json_setting(BOOKING_FEE_SETTING_KEY, DEFAULT_BOOKING_FEE_PERCENT)
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        value = DEFAULT_BOOKING_FEE_PERCENT
    return max(value, MINIMUM_BOOKING_FEE_PERCENT)


def load_hourly_rate_cents() -> int:
    raw_rate = load_json_setting(HOURLY_RATE_SETTING_KEY, DEFAULT_HOURLY_RATE_CENTS)
    try:
        value = int(raw_rate)
    except (TypeError, ValueError):
        return DEFAULT_HOURLY_RATE_CENTS
    if value <= 0:
        return DEFAULT_HOURLY_RATE_CENTS
    return value


def calculate_session_price_cents(duration_minutes: int | None) -> int:
    if not duration_minutes or duration_minutes <= 0:
        return 0
    option = SessionOption.query.filter_by(duration_minutes=duration_minutes, is_active=True).first()
    if option:
        return option.price_cents
    rate = load_hourly_rate_cents()
    total = math.ceil(rate * duration_minutes / 60.0)
    return max(0, total)
