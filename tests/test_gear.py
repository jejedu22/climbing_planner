import html
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.db import Base
from app.main import app
from app.migrations import upgrade_schema
from app.models import Outing, OutingGuest, Participation
from app.services import gear
from .conftest import client_for, csrf


def outing(db, admin):
    admin.post("/outings/new", data={"title": "Couenne", "site_id": 1, "day": (date.today() + timedelta(days=4)).isoformat(),
                                     "csrf": csrf(admin, "/outings/new")})
    return db.query(Outing).one()


def respond(c, oid, status="yes", gear_items=(), note="", with_form=True, **extra):
    data = {"status": status, "csrf": csrf(c), **extra}
    if with_form:
        data.update(gear_form="1", gear=list(gear_items), gear_note=note)
    return c.post(f"/outings/{oid}/respond", data=data, follow_redirects=False)


def part(db):
    db.expire_all()
    return db.query(Participation).one()


def test_clean_keeps_known_items_in_order():
    assert gear.clean(["shoes", "evil", "harness", "shoes"], "  chaussons   41 ") == ("harness,shoes", "chaussons 41")
    assert gear.clean([], "") == (None, None)
    assert gear.clean([], "x" * 300)[1] == "x" * 200


def test_member_requests_gear(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    m = client_for("member_a@test.org")
    respond(m, o.id, gear_items=["shoes", "harness"], note="chaussons 41")
    p = part(db)
    assert (p.gear, p.gear_note, p.gear_items) == ("harness,shoes", "chaussons 41", ["harness", "shoes"])
    page = m.get(f"/outings/{o.id}").text
    assert 'value="shoes" checked' in page and 'value="harness" checked' in page and 'value="chaussons 41"' in page
    # changer d'avis sur le matériel
    respond(m, o.id, gear_items=["helmet"])
    assert part(db).gear == "helmet" and part(db).gear_note is None


def test_reply_without_gear_fields_keeps_previous_choice(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    m = client_for("member_a@test.org")
    respond(m, o.id, gear_items=["rope"])
    respond(m, o.id, status="maybe", with_form=False)                           # ancien formulaire, sans rubrique
    assert (part(db).status, part(db).gear) == ("maybe", "rope")
    respond(m, o.id, status="no", with_form=False)                              # « Non » efface la demande
    assert part(db).gear is None


def test_admin_summary_and_agenda(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    m = client_for("member_a@test.org")
    respond(m, o.id, gear_items=["shoes", "harness"], note="41")
    respond(admin, o.id, status="maybe", gear_items=["harness"])
    page = admin.get(f"/outings/{o.id}").text
    assert "Matériel à emporter" in page and "2 × Baudrier" in page and "1 × Chaussons" in page
    assert "(peut-être)" in page and "(41)" in page
    assert "matériel : 2 demande(s)" in admin.get("/").text
    # un membre ne voit ni le récapitulatif ni le compteur
    assert "Matériel à emporter" not in m.get(f"/outings/{o.id}").text and "demande(s)" not in m.get("/").text


def test_agenda_form_carries_gear(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    m = client_for("member_a@test.org")
    page = m.get("/").text
    assert "J'ai besoin de matériel" in page and 'name="gear_form"' in page
    respond(m, o.id, gear_items=["crashpad"], next="/")
    assert 'value="crashpad" checked' in m.get("/").text


def test_guest_requests_gear(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    admin.post(f"/outings/{o.id}/share", data={"csrf": csrf(admin, f"/outings/{o.id}")})
    url = html.unescape(re.search(r'id="share-link" value="([^"]+)"', admin.get(f"/outings/{o.id}").text).group(1))
    path = "/" + url.split("/", 3)[3]
    c = TestClient(app)
    assert "J'ai besoin de matériel" in c.get(path).text
    r = c.post(path, data={"first_name": "Patti", "last_name": "Smith", "email": "p@ext.test", "consent": "",
                           "gear": ["shoes"], "gear_note": "pointure 38", "csrf": csrf(c, path)})
    assert r.status_code == 400 and 'value="shoes" checked' in r.text and 'value="pointure 38"' in r.text   # saisie conservée
    c.post(path, data={"first_name": "Patti", "last_name": "Smith", "email": "p@ext.test", "consent": "1",
                       "gear": ["shoes", "helmet"], "gear_note": "pointure 38", "csrf": csrf(c, path)})
    g = db.query(OutingGuest).one()
    assert (g.gear, g.gear_note) == ("shoes,helmet", "pointure 38")
    page = admin.get(f"/outings/{o.id}").text
    assert "Patti Smith (invité)" in page and "1 × Casque" in page


def test_gear_note_is_escaped(world, db):
    admin = client_for("admin_a@test.org"); o = outing(db, admin)
    respond(client_for("member_a@test.org"), o.id, gear_items=["shoes"], note="<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in admin.get(f"/outings/{o.id}").text


def test_migration_adds_gear_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        for t in ("participations", "outing_guests"):
            for col in ("gear", "gear_note"):
                c.execute(text(f"ALTER TABLE {t} DROP COLUMN {col}"))
    upgrade_schema(engine)
    for t in ("participations", "outing_guests"):
        assert {"gear", "gear_note"} <= {c["name"] for c in inspect(engine).get_columns(t)}
