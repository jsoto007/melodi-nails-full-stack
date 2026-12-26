"""Who can open which file, and what customers are shown."""
from io import BytesIO

import pytest
from helpers import Api, make_admin, make_client
from PIL import Image

from app.config import db
from app.models import (
    AppointmentAsset,
    ClientDocument,
    GalleryItem,
    StoredUpload,
    TattooAppointment,
    TattooCategory,
)


def _png():
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, "PNG")
    return buffer.getvalue()


def _store(name, data=b"x", content_type="image/png"):
    db.session.add(StoredUpload(filename=name, data=data, content_type=content_type))
    db.session.commit()


def _appointment(client, **values):
    appointment = TattooAppointment(**{"reference_code": "APT-1", "client_id": client.id, "status": "pending", **values})
    db.session.add(appointment)
    db.session.commit()
    return appointment


def test_uploaded_page_disguised_as_text_never_runs_in_the_browser(api_app):
    ana = Api(api_app, role="user", user_id=make_client().id)
    page = b"<script>alert(document.cookie)</script>"
    created = ana.post("/api/account/documents", data={"file": (BytesIO(page), "note.txt", "text/html")})
    assert created.status_code == 201
    url = created.get_json()["file_url"]
    for _ in range(2):
        served = ana.get(url)
        assert served.mimetype == "text/plain"
        assert served.headers["Content-Disposition"].startswith("attachment")
        assert served.headers["X-Content-Type-Options"] == "nosniff"
        # The same must hold for files stored before this check existed.
        StoredUpload.query.update({StoredUpload.content_type: "text/html"})
        db.session.commit()


def test_photos_and_pdfs_still_open_in_the_browser(api_app):
    ana = Api(api_app, role="user", user_id=make_client().id)
    for data, name, expected in ((_png(), "nails.png", "image/png"), (b"%PDF-1.4", "form.pdf", "application/pdf")):
        url = ana.post("/api/account/documents", data={"file": (BytesIO(data), name)}).get_json()["file_url"]
        served = ana.get(url)
        assert (served.status_code, served.mimetype) == (200, expected)
        assert served.headers["Content-Disposition"].startswith("inline")


@pytest.mark.parametrize("name,data", [("nails.png", b"not an image"), ("page.html", b"<p>"), ("noextension", b"x")])
def test_unsupported_files_are_refused(api_app, name, data):
    ana = Api(api_app, role="user", user_id=make_client().id)
    assert ana.post("/api/account/documents", data={"file": (BytesIO(data), name)}).status_code == 415


def test_files_nothing_links_to_are_admin_only(api_app):
    _store("loose.png")
    assert Api(api_app).get("/api/uploads/loose.png").status_code == 404
    assert Api(api_app, role="user", user_id=make_client().id).get("/api/uploads/loose.png").status_code == 404
    assert Api(api_app, role="admin", user_id=make_admin().id).get("/api/uploads/loose.png").status_code == 200


def test_documents_are_private_to_their_owner(api_app):
    ana, bea = make_client(), make_client("bea@example.com")
    _store("ana_1.png")
    # "_" matches any character in a database LIKE; a look-alike name must not decide the owner.
    db.session.add_all([
        ClientDocument(client_id=bea.id, file_url="https://old.example/anaX1.png", kind="document"),
        ClientDocument(client_id=ana.id, file_url="https://old.example/ana_1.png", kind="document"),
    ])
    db.session.commit()
    url = "/api/uploads/ana_1.png"
    assert Api(api_app, role="user", user_id=ana.id).get(url).status_code == 200
    assert Api(api_app, role="user", user_id=bea.id).get(url).status_code == 404
    assert Api(api_app).get(url).status_code == 404


def test_what_the_studio_keeps_private_never_reaches_the_customer(api_app):
    admin, ana = make_admin(), make_client()
    appointment = _appointment(ana, contact_email=ana.email, assigned_admin=admin)
    _store("hidden.png")
    _store("shared.png")
    for name, visible in (("hidden", False), ("shared", True)):
        db.session.add(AppointmentAsset(
            appointment=appointment, kind="note", note_text=name, file_url=f"/api/uploads/{name}.png",
            is_visible_to_client=visible, admin_uploader=admin,
        ))
    db.session.commit()

    customer = Api(api_app, role="user", user_id=ana.id)
    studio = Api(api_app, role="admin", user_id=admin.id)
    portal = customer.get("/api/dashboard/user").get_json()["appointments"][0]
    lookup = Api(api_app).get("/api/public/appointments/lookup?reference=APT-1&email=ana@example.com").get_json()
    for seen in (portal, lookup):
        assert [asset["note_text"] for asset in seen["assets"]] == ["shared"]
        assert "last_login_at" not in seen["assigned_admin"]
    seen_by_studio = studio.get(f"/api/admin/appointments/{appointment.id}").get_json()
    assert {asset["note_text"] for asset in seen_by_studio["assets"]} == {"hidden", "shared"}

    assert customer.get("/api/uploads/shared.png").status_code == 200
    assert customer.get("/api/uploads/hidden.png").status_code == 404
    assert studio.get("/api/uploads/hidden.png").status_code == 200


def test_public_gallery_does_not_name_the_admin_login(api_app):
    admin = make_admin()
    category = TattooCategory(name="Nails")
    db.session.add(GalleryItem(category=category, image_url="/x.png", alt="x", is_published=True, uploaded_by=admin))
    db.session.commit()
    public = Api(api_app).get("/api/gallery")
    assert public.get_json()["meta"]["total"] == 1
    assert admin.email not in public.get_data(as_text=True)
    studio = Api(api_app, role="admin", user_id=admin.id).get("/api/gallery").get_json()
    assert studio["items"][0]["uploaded_by"]["email"] == admin.email


def test_admin_upload_is_stored_and_downloadable(api_app):
    studio = Api(api_app, role="admin", user_id=make_admin().id)
    created = studio.post("/api/admin/uploads", data={"file": (BytesIO(_png()), "a.png")})
    assert created.status_code == 201
    name = created.get_json()["filename"]
    download = studio.get(f"/api/admin/uploads/{name}/download")
    assert download.status_code == 200
    assert download.headers["Content-Disposition"].startswith("attachment")
    assert Api(api_app).get(f"/api/admin/uploads/{name}/download").status_code == 401
    assert studio.get("/api/admin/uploads/missing.png/download").status_code == 404
    assert studio.post("/api/admin/uploads", data={}).status_code == 400
    assert studio.post("/api/admin/uploads", data={"file": (BytesIO(b"no"), "a.png")}).status_code == 415
