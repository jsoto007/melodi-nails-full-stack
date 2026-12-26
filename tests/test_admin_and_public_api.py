"""Everything the studio manages, and what visitors then see."""
import json
from datetime import datetime, timedelta

import pytest
from helpers import Api, make_admin, make_appointment, make_client, make_service, open_day

from app.config import db
from app.models import (
    AppointmentAsset,
    AppointmentSessionOption,
    BookingDraft,
    BookingDraftSessionOption,
    Consultation,
    SessionOption,
    TattooAppointment,
    Testimonial,
    UserNotification,
)


@pytest.fixture()
def studio(api_app):
    return Api(api_app, role="admin", user_id=make_admin().id)


def _draft(option, **values):
    draft = BookingDraft(**{
        "id": "draft-1", "stripe_session_id": "cs_1", "first_name": "Ana", "last_name": "Diaz",
        "email": "ana@example.com", "phone": "555", "session_option_id": option.id, "scheduled_start": open_day(),
        "amount_cents": 1000, "expires_at": datetime.utcnow() + timedelta(minutes=10), **values,
    })
    draft.session_option_items = [BookingDraftSessionOption(
        session_option_id=option.id, name=option.name, duration_minutes=60, price_cents=5000,
    )]
    db.session.add(draft)
    db.session.commit()
    return draft


def _paid(monkeypatch):
    checkout = {
        "id": "cs_1", "payment_status": "paid", "status": "complete", "amount_total": 1000, "currency": "usd",
        "metadata": {"booking_draft_id": "draft-1"},
    }
    monkeypatch.setattr("app.routes.checkout.stripe.checkout.Session.retrieve", lambda sid: checkout)


def test_services_can_be_added_changed_hidden_and_removed(api_app, studio):
    url = "/api/admin/pricing/session-options"
    created = studio.post(url, json={"name": "Gel", "duration_minutes": 60, "price_cents": 6500, "category": "Hands"})
    assert created.status_code == 201
    option_url = f"{url}/{created.get_json()['id']}"
    visitor = Api(api_app)
    assert [option["name"] for option in visitor.get("/api/pricing/session-options").get_json()] == ["Gel"]

    assert studio.patch(option_url, json={"price_cents": 7000, "name": "Gel deluxe"}).get_json()["price_cents"] == 7000
    for bad in ({"price_cents": -1}, {"duration_minutes": 0}, {"price_cents": "x"}):
        assert studio.patch(option_url, json=bad).status_code == 400
    assert studio.patch(option_url, json={"is_active": "false"}).get_json()["is_active"] is False
    assert visitor.get("/api/pricing/session-options").get_json() == []
    assert len(studio.get(url).get_json()) == 1
    assert studio.delete(option_url).status_code == 200
    assert studio.post(url, json={"name": "Bad"}).status_code == 400


def test_deleting_a_service_someone_is_paying_for_keeps_their_booking(api_app, studio, outbox, monkeypatch):
    option = make_service()
    _draft(option)
    assert studio.delete(f"/api/admin/pricing/session-options/{option.id}").status_code == 200
    db.session.expire_all()
    assert SessionOption.query.count() == 0 and BookingDraft.query.one().session_option_id is None

    _paid(monkeypatch)
    booked = Api(api_app).post("/api/payments/stripe/verify-session", json={"session_id": "cs_1"})
    assert booked.status_code == 200, booked.get_json()
    assert booked.get_json()["service"]["name"] == "Manicure"
    assert booked.get_json()["duration_minutes"] == 60


def test_deleted_paid_booking_is_not_brought_back_by_stripe(api_app, studio, outbox, monkeypatch):
    _draft(make_service())
    _paid(monkeypatch)
    verify = {"session_id": "cs_1"}
    booked = Api(api_app).post("/api/payments/stripe/verify-session", json=verify).get_json()
    assert studio.delete(f"/api/admin/appointments/{booked['id']}").status_code == 200
    assert Api(api_app).post("/api/payments/stripe/verify-session", json=verify).status_code == 404
    db.session.expire_all()
    assert TattooAppointment.query.count() == AppointmentSessionOption.query.count() == 0


@pytest.mark.parametrize("percent,status", [(20, 200), (100, 200), (101, 400), (0, 400), ("x", 400)])
def test_booking_fee_stays_between_the_minimum_and_the_full_price(api_app, studio, percent, status):
    assert studio.put("/api/admin/pricing/booking-fee", json={"booking_fee_percent": percent}).status_code == status


def test_hourly_rate_drives_estimates(api_app, studio):
    assert studio.put("/api/admin/settings/hourly-rate", json={"hourly_rate_cents": 9000}).status_code == 200
    assert studio.put("/api/admin/settings/hourly-rate", json={"hourly_rate_cents": 0}).status_code == 400
    estimate = Api(api_app).get("/api/pricing/estimate?duration_minutes=120").get_json()
    assert estimate["total_cents"] == 18000
    assert Api(api_app).get("/api/pricing/estimate").status_code == 400
    assert Api(api_app).get("/api/pricing/estimate?session_option_id=99").status_code == 404


def test_schedule_and_closures_control_what_can_be_booked(api_app, studio):
    option, day = make_service(), open_day()
    availability = f"/api/availability?date={day.date()}&session_option_ids={option.id}"
    visitor = Api(api_app)
    hours = [{"day": day.strftime("%A").lower(), "is_open": True, "open_time": "09:00", "close_time": "12:00"}]
    assert studio.put("/api/admin/schedule", json={"operating_hours": hours, "days_off": []}).status_code == 200
    slots = visitor.get(availability).get_json()["slots"]
    assert slots[0]["start"].endswith("09:00:00") and slots[-1]["end"].endswith("12:00:00")

    closure = studio.post("/api/admin/schedule/closures", json={"date": str(day.date()), "reason": "Holiday"})
    assert closure.status_code == 201
    assert studio.post("/api/admin/schedule/closures", json={"date": str(day.date())}).status_code == 409
    assert visitor.get(availability).get_json()["is_closed"] is True
    closure_url = f"/api/admin/schedule/closures/{closure.get_json()['id']}"
    assert studio.patch(closure_url, json={"date": str((day + timedelta(days=30)).date())}).status_code == 200
    assert visitor.get(availability).get_json()["is_closed"] is False
    assert studio.delete(closure_url).status_code == 204
    assert studio.get("/api/admin/schedule").get_json()["closures"] == []

    for bad in ([{**hours[0], "open_time": "13:00"}], [{**hours[0], "day": "someday"}], hours * 2, "x"):
        assert studio.put("/api/admin/schedule", json={"operating_hours": bad, "days_off": []}).status_code == 400


def test_availability_refuses_nonsense(api_app):
    for query in ("", "?date=tomorrow", f"?date={open_day().date()}&session_option_ids=99"):
        assert Api(api_app).get(f"/api/availability{query}").status_code in (400, 404)
    assert Api(api_app).get("/api/availability/config").status_code == 200


def test_gallery_is_managed_by_the_studio(api_app, studio):
    category = studio.post("/api/admin/categories", json={"name": "Nail art"}).get_json()
    assert studio.post("/api/admin/categories", json={"name": "nail ART"}).status_code == 400
    admin_id = studio.get("/api/admin/session").get_json()["account"]["id"]
    item = studio.post("/api/admin/gallery", json={
        "category_id": category["id"], "uploaded_by_admin_id": admin_id, "image_url": "/a.png", "alt": "Red nails",
    })
    assert item.status_code == 201
    item_url = f"/api/admin/gallery/{item.get_json()['id']}"
    visitor = Api(api_app)
    assert visitor.get("/api/gallery?category=NAIL art").get_json()["meta"]["total"] == 1
    assert studio.patch(item_url, json={"is_published": False}).status_code == 200
    assert visitor.get("/api/gallery").get_json()["meta"]["total"] == 0
    assert studio.patch(item_url, json={"alt": ""}).status_code == 400
    assert studio.get("/api/admin/categories").get_json()[0]["gallery_item_count"] == 1
    assert studio.delete(f"/api/admin/categories/{category['id']}").status_code == 200
    assert studio.delete(item_url).status_code == 404  # went with its category


def test_studio_books_moves_and_confirms_an_appointment(api_app, studio, outbox):
    ana, start = make_client(), open_day()
    booking = {"client_id": ana.id, "scheduled_start": start.isoformat(), "duration_minutes": 60}
    created = studio.post("/api/admin/appointments", json=booking)
    assert created.status_code == 201, created.get_json()
    assert studio.post("/api/admin/appointments", json=booking).status_code == 409  # same time
    url = f"/api/admin/appointments/{created.get_json()['id']}"

    later = start + timedelta(hours=3)
    moved = studio.patch(url, json={"scheduled_start": later.isoformat(), "status": "confirmed"})
    assert moved.status_code == 200 and moved.get_json()["scheduled_start"] == later.isoformat()
    assert len(outbox) == 1 and ana.email in str(outbox[0])
    assert UserNotification.query.one().title == "Appointment Confirmed"
    assert studio.patch(url, json={"status": ""}).status_code == 400
    assert [row["status"] for row in studio.get("/api/admin/appointments?status=confirmed").get_json()["items"]] == ["confirmed"]
    assert studio.get("/api/admin/appointments/999").status_code == 404

    asset = studio.post(f"{url}/assets", json={"kind": "note", "note_text": "Allergic to acrylic", "is_visible_to_client": False})
    assert asset.status_code == 201
    asset_url = f"{url}/assets/{asset.get_json()['id']}"
    assert studio.patch(asset_url, json={"is_visible_to_client": True}).get_json()["is_visible_to_client"] is True
    assert studio.delete(asset_url).status_code == 200
    assert studio.delete(asset_url).status_code == 404


def test_roles_are_limited_to_the_known_ones(api_app, studio):
    url = f"/api/admin/users/{make_client().id}/role"
    assert studio.patch(url, json={"role": "VIP"}).get_json()["role"] == "vip"
    assert studio.patch(url, json={"role": "admin"}).status_code == 400
    assert len(studio.get("/api/admin/users?role=vip").get_json()) == 1


def test_notifications_reach_the_customer(api_app, studio):
    ana = make_client()
    url = f"/api/admin/users/{ana.id}/notifications"
    assert studio.post(url, json={"title": "Hi"}).status_code == 400
    created = studio.post(url, json={"title": "Hi", "body": "See you soon"}).get_json()
    portal = Api(api_app, role="user", user_id=ana.id).get("/api/dashboard/user").get_json()
    assert portal["notifications"]["unread_count"] == 1
    assert studio.patch(f"{url}/{created['id']}", json={"is_read": True}).get_json()["is_read"] is True
    assert studio.delete(f"{url}/{created['id']}").status_code == 200


def test_consultation_and_testimonials(api_app):
    visitor = Api(api_app)
    request = {"name": "Ana", "email": "ana@example.com", "placement": "hands", "description": "French tips"}
    assert visitor.post("/api/consultations", json=request).status_code == 201
    assert Consultation.query.one().name == "Ana"
    assert len(visitor.post("/api/consultations", json={}).get_json()["errors"]) == 4
    db.session.add(Testimonial(name="Bea", quote="Lovely", rating=5))
    db.session.commit()
    assert visitor.get("/api/testimonials").get_json()[0]["quote"] == "Lovely"


@pytest.mark.parametrize("images,accepted", [
    (["data:image/png;base64,AAAA"], True), ([], True), (None, True),
    (["/api/uploads/someone-elses.png"], False), (["https://evil.example/x.png"], False),
    (["data:text/html;base64,AAAA"], False), ("data:image/png;base64,AAAA", False),
    (["data:image/png;base64,AAAA"] * 11, False),
])
def test_booking_photos_must_be_embedded_images(api_app, outbox, images, accepted):
    option = make_service(price_cents=0)
    response = Api(api_app).post("/api/appointments", json={
        "first_name": "Ana", "last_name": "Diaz", "email": "ana@example.com", "phone": "555",
        "session_option_id": option.id, "scheduled_start": open_day().isoformat(), "inspiration_urls": images,
    })
    assert response.status_code == (201 if accepted else 400)
    if not accepted:
        assert response.get_json()["errors"][0]["field"] == "inspiration_urls"
        assert AppointmentAsset.query.count() == 0


def test_booking_emails_name_the_service_and_reach_both_sides(api_app, outbox, monkeypatch):
    draft = _draft(make_service())
    draft.inspiration_data, draft.notes = json.dumps(["data:image/png;base64,AAAA"]), "<b>Almond shape</b>"
    db.session.commit()
    _paid(monkeypatch)
    assert Api(api_app).post("/api/payments/stripe/verify-session", json={"session_id": "cs_1"}).status_code == 200
    assert len(outbox) == 2
    for message in outbox:
        assert "Manicure" in message["html"] and "<b>Almond" not in message["html"]


def test_calendar_gets_every_appointment_in_its_days(studio):
    start = datetime(2027, 3, 31, 16, 0)
    ana = make_client()
    old = make_appointment(start, client_id=ana.id, created_at=datetime(2026, 1, 1))
    db.session.add(AppointmentAsset(appointment_id=old.id, kind="note", note_text="Almond"))
    for number in range(30):  # more than one page, all booked after the old one
        make_appointment(datetime(2027, 5, 1, 10) + timedelta(days=number))

    def listed(query):
        return studio.get(f"/api/admin/appointments?{query}").get_json()

    first_page = listed("")
    assert old.id not in [row["id"] for row in first_page["items"]]
    assert (first_page["meta"]["total"], first_page["meta"]["pages"]) == (31, 2)
    # Both ends count, and None means the files were not asked for.
    assert [(row["id"], row["assets"]) for row in listed("from=2027-03-01&to=2027-03-31")["items"]] == [(old.id, None)]
    assert listed("from=2027-04-01&to=2027-04-30")["items"] == []
    assert len(listed("from=2027-05-01&to=2027-05-30")["items"]) == 30
    assert [row["assets"][0]["note_text"] for row in listed(f"client_id={ana.id}&include_assets=1")["items"]] == ["Almond"]
    for bad in ("from=2027-03-01", "from=x&to=y", "from=2027-03-02&to=2027-03-01", "from=2026-01-01&to=2027-01-01"):
        assert studio.get(f"/api/admin/appointments?{bad}").status_code == 400
