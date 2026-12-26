"""Studio hours, closures, blocked intervals and bookable slots."""

import math
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from flask import has_request_context, session
from sqlalchemy import func, text

from ..config import db
from ..models import (
    BookingDraft,
    BookingDraftSessionOption,
    SessionOption,
    StudioAvailabilityBlock,
    StudioClosure,
    StudioWorkingHour,
    TattooAppointment,
)
from .base import load_json_setting, upsert_json_setting


WEEK_DAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
MINIMUM_APPOINTMENT_DURATION_MINUTES = 60
DEFAULT_OPERATING_HOURS = [
    {
        "day": "monday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "18:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "tuesday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "18:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "wednesday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "18:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "thursday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "18:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "friday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "18:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "saturday",
        "is_open": True,
        "open_time": "10:00",
        "close_time": "16:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
    {
        "day": "sunday",
        "is_open": False,
        "open_time": "10:00",
        "close_time": "14:00",
        "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
    },
]
PAYMENT_HOLD_TTL = timedelta(minutes=30)
HELD_DRAFTS_SESSION_KEY = "held_booking_drafts"
MAX_REMEMBERED_DRAFTS = 5
# First half of the PostgreSQL advisory lock that serialises bookings per day.
BOOKING_DAY_LOCK_NAMESPACE = 0x4D4E4C53
DAY_TO_INDEX = {day: index for index, day in enumerate(WEEK_DAYS)}
INDEX_TO_DAY = {index: day for day, index in DAY_TO_INDEX.items()}
NON_BLOCKING_APPOINTMENT_STATUSES = {
    "awaiting_payment",
    "cancelled",
    "cancelled_by_client",
    "declined",
    "no_show",
    "payment_failed",
    "payment_expired",
}
DEFAULT_SLOT_INTERVAL_MINUTES = 5
BOOKING_TURNAROUND_MINUTES = 5
PLACEMENT_BASE_MINUTES = {
    "finger": 60,
    "wrist": 60,
    "ankle": 75,
    "forearm": 90,
    "upper_arm": 120,
    "shoulder": 120,
    "hand": 120,
    "calf": 120,
    "thigh": 150,
    "rib": 150,
    "neck": 150,
    "chest": 180,
    "back": 240,
    "full_sleeve": 300,
}
SIZE_MULTIPLIERS = {
    "small": 1.0,  # up to palm-sized
    "medium": 1.5,  # hand-sized to quarter sleeve
    "large": 2.0,  # half sleeve / medium panel
    "xl": 3.0,  # full back / large format
}
NYC_TZ = ZoneInfo("America/New_York")


def _nyc_now_naive() -> datetime:
    """Return the current New York local time as a naive datetime."""
    return datetime.now(NYC_TZ).replace(tzinfo=None)


def _normalize_schedule_datetime(value: datetime | None) -> datetime | None:
    """Normalize schedule datetimes to the naive NYC format stored in the DB."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(NYC_TZ).replace(tzinfo=None)
    return value


def _format_status_schedule_label(dt):
    if not dt:
        return None
    try:
        # Naive datetimes from the DB are in NYC local time
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=NYC_TZ)
        dt = dt.astimezone(NYC_TZ)
        return dt.strftime("%A, %B %d %Y at %I:%M %p")
    except Exception:
        pass
    return dt.strftime("%A, %B %d %Y at %I:%M %p")


def _payment_hold_expires_at(appointment: TattooAppointment | None) -> datetime | None:
    if not appointment or appointment.status != "awaiting_payment":
        return None
    created_at = appointment.created_at or appointment.updated_at
    if not created_at:
        return None
    return created_at + PAYMENT_HOLD_TTL


def _is_payment_hold_active(appointment: TattooAppointment | None, *, now: datetime | None = None) -> bool:
    expires_at = _payment_hold_expires_at(appointment)
    if not expires_at:
        return False
    current_time = now or datetime.utcnow()
    return current_time < expires_at


def _appointment_blocks_availability(
    appointment_status: str | None,
    *,
    appointment_created_at: datetime | None = None,
    appointment_updated_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    normalized_status = (appointment_status or "").strip().lower()
    if normalized_status in NON_BLOCKING_APPOINTMENT_STATUSES:
        if normalized_status != "awaiting_payment":
            return False
        probe = type("PaymentHold", (), {})()
        probe.status = normalized_status
        probe.created_at = appointment_created_at
        probe.updated_at = appointment_updated_at
        return _is_payment_hold_active(probe, now=now)
    return True


def parse_iso_datetime(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return _normalize_schedule_datetime(value)
    if not isinstance(value, str):
        return None
    try:
        return _normalize_schedule_datetime(datetime.fromisoformat(value))
    except ValueError:
        if value.endswith("Z"):
            try:
                return _normalize_schedule_datetime(datetime.fromisoformat(f"{value[:-1]}+00:00"))
            except ValueError:
                return None
        return None


def _coerce_time(value, default: time) -> time:
    if isinstance(value, time):
        return value
    if not value or not isinstance(value, str):
        return default
    try:
        hours, minutes = value.split(":")
        return time(hour=int(hours), minute=int(minutes))
    except (ValueError, TypeError):
        return default


def _coerce_minimum_duration(value, default: int = MINIMUM_APPOINTMENT_DURATION_MINUTES) -> int:
    if isinstance(value, int):
        minutes = value
    else:
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            return default
    if minutes < default:
        minutes = default
    if minutes % DEFAULT_SLOT_INTERVAL_MINUTES != 0:
        blocks = math.ceil(minutes / DEFAULT_SLOT_INTERVAL_MINUTES)
        minutes = blocks * DEFAULT_SLOT_INTERVAL_MINUTES
    return minutes


def _minimum_duration_for_weekday(weekday: int, *, hours_map=None) -> int:
    lookup = hours_map or fetch_working_hours_map()
    if not lookup:
        return MINIMUM_APPOINTMENT_DURATION_MINUTES
    entry = lookup.get(weekday)
    if not entry:
        return MINIMUM_APPOINTMENT_DURATION_MINUTES
    return _coerce_minimum_duration(entry.get("minimum_duration_minutes"))


def _working_hours_from_records(records):
    result = {}
    for record in records:
        result[record.weekday] = {
            "day": INDEX_TO_DAY.get(record.weekday, WEEK_DAYS[record.weekday % 7]),
            "is_open": record.is_open,
            "open_time": record.opens_at,
            "close_time": record.closes_at,
            "minimum_duration_minutes": _coerce_minimum_duration(record.minimum_duration_minutes),
        }
    return result


def fetch_working_hours_map():
    records = StudioWorkingHour.query.order_by(StudioWorkingHour.weekday.asc()).all()
    if records:
        return _working_hours_from_records(records)

    legacy_hours = load_json_setting("studio_operating_hours", DEFAULT_OPERATING_HOURS)
    result = {}
    for entry in legacy_hours:
        day = entry.get("day")
        if day not in DAY_TO_INDEX:
            continue
        weekday = DAY_TO_INDEX[day]
        result[weekday] = {
            "day": day,
            "is_open": bool(entry.get("is_open", True)),
            "open_time": _coerce_time(entry.get("open_time"), time(hour=10)),
            "close_time": _coerce_time(entry.get("close_time"), time(hour=18)),
            "minimum_duration_minutes": _coerce_minimum_duration(entry.get("minimum_duration_minutes")),
        }
    return result


def fetch_working_hours_json():
    hours = fetch_working_hours_map()
    if not hours:
        return []
    output = []
    for weekday in range(7):
        if weekday in hours:
            record = hours[weekday]
            output.append(
                {
                    "day": record["day"],
                    "is_open": record["is_open"],
                    "open_time": record["open_time"].strftime("%H:%M"),
                    "close_time": record["close_time"].strftime("%H:%M"),
                    "minimum_duration_minutes": _coerce_minimum_duration(record.get("minimum_duration_minutes")),
                }
            )
        else:
            output.append(
                {
                    "day": INDEX_TO_DAY.get(weekday, WEEK_DAYS[weekday % 7]),
                    "is_open": False,
                    "open_time": "00:00",
                    "close_time": "00:00",
                    "minimum_duration_minutes": MINIMUM_APPOINTMENT_DURATION_MINUTES,
                }
            )
    return output


def fetch_closure_dates():
    closures = StudioClosure.query.order_by(StudioClosure.date.asc()).all()
    if closures:
        return {closure.date for closure in closures}
    legacy_days_off = load_json_setting("studio_days_off", [])
    parsed = set()
    for value in legacy_days_off:
        try:
            parsed.add(date.fromisoformat(value))
        except ValueError:
            continue
    return parsed


def serialize_closure(closure: StudioClosure | None):
    if not closure:
        return None
    return {
        "id": closure.id,
        "date": closure.date.isoformat(),
        "reason": closure.reason,
    }


def sync_closure_setting():
    db.session.flush()
    closure_dates = [entry.date.isoformat() for entry in StudioClosure.query.order_by(StudioClosure.date.asc()).all()]
    upsert_json_setting(
        "studio_days_off",
        closure_dates,
        description="Dates when the studio does not accept appointments."
    )


def calculate_suggested_duration_minutes(placement: str | None, size: str | None) -> int:
    placement_key = (placement or "").strip().lower()
    size_key = (size or "").strip().lower()
    base_minutes = PLACEMENT_BASE_MINUTES.get(placement_key, 120)
    multiplier = SIZE_MULTIPLIERS.get(size_key, 1.0)
    blocks = max(1, math.ceil((base_minutes * multiplier) / DEFAULT_SLOT_INTERVAL_MINUTES))
    suggested = int(blocks * DEFAULT_SLOT_INTERVAL_MINUTES)
    if suggested < MINIMUM_APPOINTMENT_DURATION_MINUTES:
        suggested = MINIMUM_APPOINTMENT_DURATION_MINUTES
    return suggested


def _slot_overlaps(start: datetime, end: datetime, intervals):
    for blocked_start, blocked_end in intervals:
        if start < blocked_end and end > blocked_start:
            return True
    return False


def _lock_booking_day(day: date) -> None:
    """Serialise bookings for one day until the transaction ends (PostgreSQL only)."""
    if db.engine.dialect.name != "postgresql":
        return
    db.session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :day)"),
        {"namespace": BOOKING_DAY_LOCK_NAMESPACE, "day": day.toordinal()},
    )


def _held_draft_ids() -> list[str]:
    """Checkouts this browser started. Their holds never block the same customer."""
    if not has_request_context():
        return []
    return list(session.get(HELD_DRAFTS_SESSION_KEY) or [])


def _remember_held_draft(draft_id: str) -> None:
    session[HELD_DRAFTS_SESSION_KEY] = [*_held_draft_ids(), draft_id][-MAX_REMEMBERED_DRAFTS:]


def _unbooked_checkouts(window_start: datetime, window_end: datetime, *criteria):
    """(draft id, Stripe session id, email, start, end) of matching unbooked checkouts in this window."""
    # Columns, not BookingDraft objects: each draft carries the customer's photos.
    rows = (
        db.session.query(
            BookingDraft.id,
            BookingDraft.stripe_session_id,
            BookingDraft.email,
            BookingDraft.scheduled_start,
            func.sum(BookingDraftSessionOption.duration_minutes),
            func.max(SessionOption.duration_minutes),
        )
        .outerjoin(BookingDraftSessionOption, BookingDraftSessionOption.booking_draft_id == BookingDraft.id)
        .outerjoin(SessionOption, SessionOption.id == BookingDraft.session_option_id)
        .filter(
            BookingDraft.fulfilled_appointment_id.is_(None),
            BookingDraft.scheduled_start < window_end,
            BookingDraft.scheduled_start >= window_start - timedelta(hours=12),
            *criteria,
        )
        .group_by(BookingDraft.id, BookingDraft.stripe_session_id, BookingDraft.email, BookingDraft.scheduled_start)
        .all()
    )
    checkouts = []
    for draft_id, stripe_session_id, email, start, items_minutes, option_minutes in rows:
        minutes = int(items_minutes or option_minutes or 0)
        end = start + timedelta(minutes=minutes + BOOKING_TURNAROUND_MINUTES)
        if minutes and end > window_start:
            checkouts.append((draft_id, stripe_session_id, (email or "").lower(), start, end))
    return checkouts


def _active_checkout_holds(day_start: datetime, day_end: datetime):
    """(email, start, end) of slots reserved by other customers who are paying right now."""
    own_ids = set(_held_draft_ids())
    return [
        (email, start, end)
        for draft_id, _, email, start, end in _unbooked_checkouts(
            day_start, day_end, BookingDraft.expires_at > datetime.utcnow()
        )
        if draft_id not in own_ids
    ]


def _hold_on_slot(start: datetime, duration_minutes: int, *, email: str | None = None) -> bool:
    """True when a customer (or the one with this email) is paying for this time."""
    end = start + timedelta(minutes=duration_minutes)
    return any(
        start < hold_end and end > hold_start
        for hold_email, hold_start, hold_end in _active_checkout_holds(start, end)
        if email is None or hold_email == email
    )


def _admin_slot_unavailable_message(start: datetime, duration_minutes: int) -> str:
    if _hold_on_slot(start, duration_minutes):
        return (
            "A customer is paying for this time right now. Most payments finish within 10 minutes; "
            "bank payments can take days."
        )
    return "Selected time slot is unavailable."


def _paid_booking_conflicts(
    start: datetime | None, duration_minutes: int | None, *, ignore_appointment_id: int | None = None
) -> bool:
    """True when a confirmed appointment or a studio block already covers this time."""
    if not start or not duration_minutes:
        return False
    end = start + timedelta(minutes=duration_minutes)
    # No turnaround buffer: a booking right after another one is tight, not a conflict.
    return _slot_overlaps(
        start,
        end,
        collect_blocked_intervals(start, end, ignore_appointment_id=ignore_appointment_id, turnaround_minutes=0),
    )


def collect_blocked_intervals(
    day_start: datetime,
    day_end: datetime,
    *,
    ignore_appointment_id: int | None = None,
    turnaround_minutes: int = BOOKING_TURNAROUND_MINUTES,
):
    intervals = []

    appointment_query = TattooAppointment.query.with_entities(
        TattooAppointment.id,
        TattooAppointment.scheduled_start,
        TattooAppointment.duration_minutes,
        TattooAppointment.status,
        TattooAppointment.created_at,
        TattooAppointment.updated_at,
    ).filter(
        TattooAppointment.scheduled_start.isnot(None),
        TattooAppointment.duration_minutes.isnot(None),
        TattooAppointment.scheduled_start < day_end,
    )

    if ignore_appointment_id is not None:
        appointment_query = appointment_query.filter(TattooAppointment.id != ignore_appointment_id)

    lookback_start = day_start - timedelta(hours=12)
    appointment_query = appointment_query.filter(TattooAppointment.scheduled_start >= lookback_start)
    now = datetime.utcnow()

    for _, start, duration_minutes, status, created_at, updated_at in appointment_query:
        if not start or duration_minutes is None:
            continue
        if duration_minutes <= 0:
            continue
        if not _appointment_blocks_availability(
            status,
            appointment_created_at=created_at,
            appointment_updated_at=updated_at,
            now=now,
        ):
            continue
        # Keep a short turnaround buffer so the next booking does not start
        # immediately at the previous appointment's end.
        end = start + timedelta(minutes=duration_minutes + turnaround_minutes)
        if end <= day_start or start >= day_end:
            continue
        intervals.append((start, end))

    block_rows = StudioAvailabilityBlock.query.with_entities(
        StudioAvailabilityBlock.start,
        StudioAvailabilityBlock.end,
    ).filter(
        StudioAvailabilityBlock.end > day_start,
        StudioAvailabilityBlock.start < day_end,
    )
    intervals.extend([(start, end) for start, end in block_rows])

    return intervals


def build_available_slots(
    target_date: date,
    duration_minutes: int | None,
    *,
    ignore_appointment_id: int | None = None,
    minimum_duration_minutes: int | None = None,
    allow_shorter_than_weekday_minimum: bool = False,
    hours_map=None,
):
    hours_map = hours_map or fetch_working_hours_map()
    weekday = target_date.weekday()
    window = hours_map.get(weekday)
    if not window or not window.get("is_open"):
        return [], None

    closures = fetch_closure_dates()
    if target_date in closures:
        return [], None

    open_time: time = window["open_time"]
    close_time: time = window["close_time"]
    if close_time <= open_time:
        return [], None

    day_start = datetime.combine(target_date, open_time)
    day_end = datetime.combine(target_date, close_time)

    slot_interval = timedelta(minutes=DEFAULT_SLOT_INTERVAL_MINUTES)
    weekday_minimum = _minimum_duration_for_weekday(weekday, hours_map=hours_map)
    if minimum_duration_minutes is not None:
        weekday_minimum = max(weekday_minimum, _coerce_minimum_duration(minimum_duration_minutes))
    requested_duration_minutes = duration_minutes if duration_minutes is not None else weekday_minimum
    if not allow_shorter_than_weekday_minimum:
        requested_duration_minutes = max(requested_duration_minutes, weekday_minimum)
    if requested_duration_minutes % DEFAULT_SLOT_INTERVAL_MINUTES != 0:
        requested_duration_minutes = (
            (requested_duration_minutes // DEFAULT_SLOT_INTERVAL_MINUTES) + 1
        ) * DEFAULT_SLOT_INTERVAL_MINUTES
    slot_duration = timedelta(minutes=requested_duration_minutes)

    blocked_intervals = collect_blocked_intervals(day_start, day_end, ignore_appointment_id=ignore_appointment_id)
    blocked_intervals += [(start, end) for _, start, end in _active_checkout_holds(day_start, day_end)]
    now = _nyc_now_naive()

    slots = []
    cursor = day_start
    while cursor + slot_duration <= day_end:
        slot_end = cursor + slot_duration
        if cursor < now:
            cursor += slot_interval
            continue
        if not _slot_overlaps(cursor, slot_end, blocked_intervals):
            slots.append(
                {
                    "start": cursor,
                    "end": slot_end,
                }
            )
        cursor += slot_interval

    return slots, {
        "day": window["day"],
        "open_time": open_time.strftime("%H:%M"),
        "close_time": close_time.strftime("%H:%M"),
        "minimum_duration_minutes": weekday_minimum,
    }
