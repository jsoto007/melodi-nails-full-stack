"""Admin studio hours and closures."""

from datetime import date, time

from flask import g, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from ..config import db
from ..models import AdminAccount, StudioClosure, StudioWorkingHour
from .base import admin_required, api_bp, log_admin_activity, upsert_json_setting
from .scheduling import (
    DAY_TO_INDEX,
    WEEK_DAYS,
    _coerce_minimum_duration,
    _coerce_time,
    fetch_closure_dates,
    fetch_working_hours_json,
    serialize_closure,
    sync_closure_setting,
)


@api_bp.route("/api/admin/schedule", methods=["GET"])
@admin_required
def admin_get_schedule():
    operating_hours = fetch_working_hours_json()
    days_off = sorted({value.isoformat() for value in fetch_closure_dates()})
    closures = [serialize_closure(closure) for closure in StudioClosure.query.order_by(StudioClosure.date.asc()).all()]
    return jsonify({"operating_hours": operating_hours, "days_off": days_off, "closures": closures})


@api_bp.route("/api/admin/schedule", methods=["PUT"])
@admin_required
def admin_update_schedule():
    payload = request.get_json(silent=True) or {}
    operating_hours = payload.get("operating_hours")
    days_off = payload.get("days_off")

    if not isinstance(operating_hours, list):
        return jsonify({"error": "operating_hours must be a list."}), 400
    if not isinstance(days_off, list):
        return jsonify({"error": "days_off must be a list."}), 400

    normalised_hours = []
    working_hour_updates = []
    seen_days = set()
    for entry in operating_hours:
        if not isinstance(entry, dict):
            return jsonify({"error": "Each operating hour entry must be an object."}), 400
        day = entry.get("day")
        if day not in WEEK_DAYS:
            return jsonify({"error": f"Invalid day provided: {day}."}), 400
        if day in seen_days:
            return jsonify({"error": f"Duplicate day provided: {day}."}), 400
        seen_days.add(day)
        is_open = bool(entry.get("is_open"))
        open_time = (entry.get("open_time") or "").strip() or "10:00"
        close_time = (entry.get("close_time") or "").strip() or "18:00"
        for label, value in (("open_time", open_time), ("close_time", close_time)):
            if len(value) != 5 or value[2] != ":":
                return jsonify({"error": f"{label} must use HH:MM 24h format."}), 400
            try:
                hours, minutes = value.split(":")
                hour_i, minute_i = int(hours), int(minutes)
            except (TypeError, ValueError):
                return jsonify({"error": f"{label} must use HH:MM 24h format."}), 400
            if not (0 <= hour_i < 24 and 0 <= minute_i < 60):
                return jsonify({"error": f"{label} must be a valid time."}), 400
        if is_open and open_time >= close_time:
            return jsonify({"error": f"close_time must be after open_time for {day}."}), 400
        weekday_index = DAY_TO_INDEX[day]
        open_time_obj = _coerce_time(open_time, time(hour=10))
        close_time_obj = _coerce_time(close_time, time(hour=18))
        minimum_duration = _coerce_minimum_duration(entry.get("minimum_duration_minutes"))
        working_hour_updates.append(
            {
                "weekday": weekday_index,
                "is_open": is_open,
                "open_time": open_time_obj,
                "close_time": close_time_obj,
                "minimum_duration_minutes": minimum_duration,
                "day": day,
                "open_time_str": open_time,
                "close_time_str": close_time,
            }
        )
        normalised_hours.append(
            {
                "day": day,
                "is_open": is_open,
                "open_time": open_time,
                "close_time": close_time,
                "minimum_duration_minutes": minimum_duration,
            }
        )

    normalised_days_off = []
    seen_dates = set()
    closure_dates = set()
    for value in days_off:
        if not isinstance(value, str):
            return jsonify({"error": "days_off must only include ISO date strings."}), 400
        value = value.strip()
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            return jsonify({"error": f"Invalid day off {value}; use YYYY-MM-DD."}), 400
        iso_value = parsed.isoformat()
        if iso_value in seen_dates:
            continue
        seen_dates.add(iso_value)
        normalised_days_off.append(iso_value)
        closure_dates.add(parsed)

    normalised_hours.sort(key=lambda entry: DAY_TO_INDEX.get(entry["day"], 0))
    normalised_days_off.sort()

    existing_hours = {record.weekday: record for record in StudioWorkingHour.query.all()}
    provided_weekdays = set()
    for update in working_hour_updates:
        weekday = update["weekday"]
        provided_weekdays.add(weekday)
        record = existing_hours.get(weekday)
        if not record:
            record = StudioWorkingHour(weekday=weekday)
            db.session.add(record)
        record.is_open = update["is_open"]
        record.opens_at = update["open_time"]
        record.closes_at = update["close_time"]
        record.minimum_duration_minutes = update["minimum_duration_minutes"]
    for weekday, record in existing_hours.items():
        if weekday not in provided_weekdays:
            record.is_open = False

    existing_closures = {closure.date: closure for closure in StudioClosure.query.all()}
    for closure_date in closure_dates:
        if closure_date not in existing_closures:
            db.session.add(StudioClosure(date=closure_date))
    for closure_date, closure in existing_closures.items():
        if closure_date not in closure_dates:
            db.session.delete(closure)

    upsert_json_setting(
        "studio_operating_hours",
        normalised_hours,
        description="Defines weekly opening hours for the studio.",
    )
    upsert_json_setting(
        "studio_days_off",
        normalised_days_off,
        description="Dates when the studio does not accept appointments.",
    )

    admin: AdminAccount = g.current_admin

    try:
        log_admin_activity(
            admin,
            "schedule_update",
            details=f"Updated schedule with {len(normalised_hours)} day entries and {len(normalised_days_off)} days off.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update schedule."}), 500

    closures = [serialize_closure(closure) for closure in StudioClosure.query.order_by(StudioClosure.date.asc()).all()]
    return jsonify(
        {
            "operating_hours": normalised_hours,
            "days_off": normalised_days_off,
            "closures": closures,
        }
    )


@api_bp.route("/api/admin/schedule/closures", methods=["POST"])
@admin_required
def admin_create_closure():
    payload = request.get_json(silent=True) or {}
    date_raw = (payload.get("date") or "").strip()
    if not date_raw:
        return jsonify({"error": "Date is required."}), 400
    try:
        parsed_date = date.fromisoformat(date_raw)
    except ValueError:
        return jsonify({"error": "Invalid date format; use YYYY-MM-DD."}), 400
    if StudioClosure.query.filter_by(date=parsed_date).first():
        return jsonify({"error": "A closure already exists for that date."}), 409
    reason = (payload.get("reason") or "").strip() or None
    closure = StudioClosure(date=parsed_date, reason=reason)
    db.session.add(closure)
    try:
        sync_closure_setting()
        admin: AdminAccount = g.current_admin
        log_admin_activity(
            admin,
            "closure_create",
            details=f"Created closure on {parsed_date.isoformat()}"
            + (f" with reason '{reason}'." if reason else "."),
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to create closure."}), 500
    return jsonify(serialize_closure(closure)), 201


@api_bp.route("/api/admin/schedule/closures/<int:closure_id>", methods=["PATCH"])
@admin_required
def admin_update_closure(closure_id):
    closure = StudioClosure.query.get_or_404(closure_id)
    payload = request.get_json(silent=True) or {}
    updated_fields = []
    date_raw = payload.get("date")
    if date_raw is not None:
        normalized = date_raw.strip()
        if not normalized:
            return jsonify({"error": "Date cannot be empty."}), 400
        try:
            new_date = date.fromisoformat(normalized)
        except ValueError:
            return jsonify({"error": "Invalid date format; use YYYY-MM-DD."}), 400
        if new_date != closure.date:
            if (
                StudioClosure.query.filter(
                    StudioClosure.date == new_date,
                    StudioClosure.id != closure.id
                ).first()
            ):
                return jsonify({"error": "Another closure already exists for that date."}), 409
            closure.date = new_date
            updated_fields.append("date")
    if "reason" in payload:
        new_reason = (payload.get("reason") or "").strip() or None
        if new_reason != closure.reason:
            closure.reason = new_reason
            updated_fields.append("reason")
    if not updated_fields:
        return jsonify(serialize_closure(closure))
    try:
        sync_closure_setting()
        admin: AdminAccount = g.current_admin
        log_admin_activity(
            admin,
            "closure_update",
            details=f"Updated closure #{closure.id}.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to update closure."}), 500
    return jsonify(serialize_closure(closure))


@api_bp.route("/api/admin/schedule/closures/<int:closure_id>", methods=["DELETE"])
@admin_required
def admin_delete_closure(closure_id):
    closure = StudioClosure.query.get_or_404(closure_id)
    db.session.delete(closure)
    try:
        sync_closure_setting()
        admin: AdminAccount = g.current_admin
        log_admin_activity(
            admin,
            "closure_delete",
            details=f"Removed closure on {closure.date.isoformat()}.",
            ip_address=request.remote_addr,
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        return jsonify({"error": "Unable to delete closure."}), 500
    return '', 204
