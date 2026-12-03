import html
import io
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, inspect, text

from app.db import Base
from app.main import app
from app.migrations import upgrade_schema
from app.models import EventImage, Outing
from app.services import images
from .conftest import client_for, csrf, enable_mailjet, recipients

DAY = (date.today() + timedelta(days=10)).isoformat()


def png_with_gps() -> bytes:
    img = Image.new("RGB", (2400, 1200), (200, 60, 30))
    exif = Image.Exif()
    exif[0x8825] = {2: (48.0, 52.0, 30.0)}           # bloc GPS (latitude)
    exif[0x010F] = "PhoneMaker"
    out = io.BytesIO(); img.save(out, "JPEG", exif=exif); return out.getvalue()


def create(c, files=None, **data):
    payload = {"title": "Assemblée générale 2026", "day": DAY, "kind": "event", "category": "ag",
               "location": "Salle polyvalente, Dompierre-du-Chemin", "csrf": csrf(c, "/outings/new"), **data}
    return c.post("/outings/new", data=payload, files=files, follow_redirects=False)


def last(db):
    db.expire_all()
    return db.query(Outing).order_by(Outing.id.desc()).first()


def test_event_without_site(world, db):
    admin = client_for("admin_a@test.org")
    r = create(admin, link_url="https://grimpathon.example/2026", link_label="Grimpathon de Dompierre-du-Chemin")
    assert r.status_code == 303
    o = last(db)
    assert (o.kind, o.category, o.site_id, o.location) == ("event", "ag", None, "Salle polyvalente, Dompierre-du-Chemin")
    assert o.category_label == "Assemblée générale" and o.place_label == "Salle polyvalente, Dompierre-du-Chemin"
    page = admin.get(f"/outings/{o.id}").text
    assert "Assemblée générale" in page and "Grimpathon de Dompierre-du-Chemin" in page and 'href="https://grimpathon.example/2026"' in page
    assert "Météo sur place" not in page and "Matériel à emporter" not in page and "J'ai besoin de matériel" not in page
    agenda = admin.get(f"/?week={DAY}").text
    assert 'class="chip event"' in agenda and "Assemblée générale 2026" in agenda
    assert "Assemblée générale" in admin.get("/outings").text


def test_event_can_have_a_site_and_outing_still_needs_one(world, db):
    admin = client_for("admin_a@test.org")
    create(admin, category="interclub", site_id="1", location="")
    assert last(db).site_id == 1 and "Fontainebleau" in last(db).place_label
    r = create(admin, kind="outing", category="", site_id="")
    assert r.status_code == 400 and "Choisissez un site" in r.text
    r = create(admin, category="")
    assert r.status_code == 400 and "Choisissez le type" in r.text
    r = create(admin, category="bogus")
    assert r.status_code == 400
    assert 'value="event" checked' in r.text and "Salle polyvalente" in r.text      # saisie conservée


def test_link_validation(world, db):
    admin = client_for("admin_a@test.org")
    for bad in ("javascript:alert(1)", "ftp://x.example", "https://x.example/<script>", "https://" + "a" * 500):
        r = create(admin, link_url=bad)
        assert r.status_code == 400 and "Lien invalide" in r.text, bad
    create(admin, link_url="", link_label="Libellé sans lien")
    assert last(db).link_label is None


def test_image_is_reencoded_resized_and_stripped(world, db):
    admin = client_for("admin_a@test.org")
    create(admin, files={"image": ("affiche.jpg", png_with_gps(), "image/jpeg")})
    o = last(db)
    img = db.get(EventImage, o.id)
    assert (img.width, img.height) == (1600, 800) and img.mime == "image/jpeg"
    r = admin.get(f"/outings/{o.id}/image")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in r.headers["content-security-policy"]
    out = Image.open(io.BytesIO(r.content))
    assert out.format == "JPEG" and 0x8825 not in out.getexif() and 0x010F not in out.getexif()   # plus de GPS ni d'appareil
    assert f'src="/outings/{o.id}/image"' in admin.get(f"/outings/{o.id}").text


def test_image_access_is_restricted(world, db):
    admin = client_for("admin_a@test.org")
    create(admin, files={"image": ("a.png", png_with_gps(), "image/png")})
    o = last(db)
    assert client_for("member_a@test.org").get(f"/outings/{o.id}/image").status_code == 200
    assert client_for("admin_b@test.org").get(f"/outings/{o.id}/image").status_code == 404
    assert TestClient(app).get(f"/outings/{o.id}/image", follow_redirects=False).status_code == 303
    # page de partage : image accessible avec le lien
    admin.post(f"/outings/{o.id}/share", data={"csrf": csrf(admin, f"/outings/{o.id}")})
    url = html.unescape(re.search(r'id="share-link" value="([^"]+)"', admin.get(f"/outings/{o.id}").text).group(1))
    path = "/" + url.split("/", 3)[3]
    page = TestClient(app).get(path).text
    assert f'src="{path}/image"' in page and "Assemblée générale" in page and "Salle polyvalente" in page
    assert TestClient(app).get(path + "/image").status_code == 200
    assert TestClient(app).get("/sortie/inventé/image").status_code == 404


def test_bad_images_are_refused(world, db):
    admin = client_for("admin_a@test.org")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    for name, content, msg in (("x.svg", svg, "illisible"), ("x.txt", b"hello", "illisible"),
                               ("big.jpg", b"\xff\xd8" + b"0" * (images.MAX_BYTES + 10), "trop lourde")):
        r = create(admin, files={"image": (name, content, "image/png")})
        assert r.status_code == 303                                             # l'événement est créé…
        assert db.get(EventImage, last(db).id) is None                          # …sans l'image
        assert msg in admin.get(f"/outings/{last(db).id}").text                # message d'explication


def test_edit_replace_and_remove_image(world, db):
    admin = client_for("admin_a@test.org")
    create(admin, files={"image": ("a.png", png_with_gps(), "image/png")})
    o = last(db)
    base = {"title": o.title, "day": DAY, "kind": "event", "category": "ag", "location": o.location}
    admin.post(f"/outings/{o.id}/edit", data={**base, "remove_image": "1", "csrf": csrf(admin, f"/outings/{o.id}/edit")})
    assert db.get(EventImage, o.id) is None and admin.get(f"/outings/{o.id}/image").status_code == 404
    small = io.BytesIO(); Image.new("RGBA", (300, 200), (0, 0, 255, 128)).save(small, "PNG")
    admin.post(f"/outings/{o.id}/edit", data={**base, "csrf": csrf(admin, f"/outings/{o.id}/edit")},
               files={"image": ("b.png", small.getvalue(), "image/png")})
    db.expire_all()
    assert (db.get(EventImage, o.id).width, db.get(EventImage, o.id).height) == (300, 200)


def test_deleting_event_removes_image(world, db):
    admin = client_for("admin_a@test.org")
    create(admin, files={"image": ("a.png", png_with_gps(), "image/png")})
    o = last(db)
    admin.post(f"/outings/{o.id}/delete", data={"csrf": csrf(admin, f"/outings/{o.id}")})
    db.expire_all()
    assert db.query(EventImage).count() == 0


def test_notification_mentions_event(world, db, outbox):
    enable_mailjet(db, world["a"].id)
    create(client_for("admin_a@test.org"), link_url="https://grimpathon.example", link_label="Programme")
    assert recipients(outbox) == ["member_a@test.org"]
    msg = outbox[0]["messages"][0]
    assert msg["Subject"].startswith("Nouvel événement") and "Type : Assemblée générale" in msg["TextPart"]
    assert "Où : Salle polyvalente" in msg["TextPart"] and "Programme — https://grimpathon.example" in msg["TextPart"]


def test_regular_outing_unchanged(world, db):
    admin = client_for("admin_a@test.org")
    admin.post("/outings/new", data={"title": "Bloc", "site_id": 1, "day": DAY, "csrf": csrf(admin, "/outings/new")})
    o = last(db)
    assert (o.kind, o.site_id, o.is_event) == ("outing", 1, False)
    assert "J'ai besoin de matériel" in admin.get(f"/outings/{o.id}").text


def test_migration_adds_event_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO clubs (name, created_at) VALUES ('C', '2026-01-01')"))
        c.execute(text("INSERT INTO sites (osm_id, name, lat, lon, outdoor, types, updated_at) VALUES ('node/1','S',1,2,1,'','2026-01-01')"))
        c.execute(text("INSERT INTO outings (club_id, site_id, title, day, cancelled, created_at) VALUES (1, 1, 'Ancienne', '2026-05-01', 0, '2026-01-01')"))
        for col in ("kind", "category", "location", "link_url", "link_label"):
            c.execute(text(f"ALTER TABLE outings DROP COLUMN {col}"))
    upgrade_schema(engine)
    assert {"kind", "category", "location", "link_url", "link_label"} <= {c["name"] for c in inspect(engine).get_columns("outings")}
    with engine.connect() as c:
        assert c.execute(text("SELECT kind FROM outings")).scalar() == "outing"
