from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.db import Base
from app.main import app
from app.migrations import upgrade_schema
from app.models import AuditLog, ClubFavorite, Outing, Site, SiteReport
from app.services import sites_import
from .conftest import client_for, csrf

GYM = {"name": "Gymnase Jean Moulin", "place": "indoor", "types": ["boulder", "toprope"], "lat": "48.54",
       "lon": "2.66", "address": "1 rue du Stade, Melun", "description": "Mardi 19h-22h", "visibility": "club"}


def create(c, **over):
    data = {**GYM, **over}
    data["csrf"] = csrf(c, "/sites/new")
    return c.post("/sites/new", data=data, follow_redirects=False)


def site(db, name):
    db.expire_all()
    return db.query(Site).filter_by(name=name).one()


def test_club_admin_adds_private_gym(world, db):
    a = client_for("admin_a@test.org")
    assert create(a).status_code == 303
    g = site(db, "Gymnase Jean Moulin")
    assert (g.club_id, g.is_public, g.outdoor, g.types, g.is_local, g.address) == \
        (world["a"].id, False, False, "boulder,toprope", True, "1 rue du Stade, Melun")
    m = client_for("member_a@test.org")
    assert m.get(f"/sites/{g.id}").status_code == 200 and "Site privé de Club A" in m.get(f"/sites/{g.id}").text
    assert "Gymnase Jean Moulin" in m.get("/sites?outdoor=0").text
    # invisible pour un autre club, partout
    b = client_for("admin_b@test.org")
    assert b.get(f"/sites/{g.id}").status_code == 404
    assert "Gymnase" not in b.get("/sites?outdoor=0").text
    assert b.get("/api/sites?outdoor=0&q=Gymnase").json()["sites"] == []
    assert b.post(f"/sites/{g.id}/favorite", data={"csrf": csrf(b, "/sites")}).status_code == 404
    b.post("/outings/new", data={"title": "X", "site_id": g.id, "day": (date.today() + timedelta(days=2)).isoformat(),
                                 "csrf": csrf(b, "/outings/new")})
    assert db.query(Outing).count() == 0
    # mais utilisable par son club : sortie et sélecteur (salles incluses)
    assert [s["name"] for s in a.get("/api/sites?outdoor=0&q=Gymnase").json()["sites"]] == ["Gymnase Jean Moulin"]
    a.post("/outings/new", data={"title": "Bloc au gymnase", "site_id": g.id, "day": (date.today() + timedelta(days=2)).isoformat(),
                                 "csrf": csrf(a, "/outings/new")})
    assert db.query(Outing).one().site_id == g.id


def test_public_club_site_visible_to_all(world, db):
    create(client_for("admin_a@test.org"), name="Salle Bloc Session", visibility="public")
    g = site(db, "Salle Bloc Session")
    page = client_for("admin_b@test.org").get(f"/sites/{g.id}").text
    assert "Ajouté par Club A" in page and "Signaler une erreur" in page and "Modifier (nom" not in page
    assert client_for("admin_b@test.org").get(f"/sites/{g.id}/edit").status_code == 403


def test_create_validation(world, db):
    a = client_for("admin_a@test.org")
    for over, msg in ((dict(name="x"), "entre 2 et 120"), (dict(lat="abc"), "carte"), (dict(lat="95"), "carte"),
                      (dict(website="javascript:alert(1)"), "http"), (dict(description="x" * 2001), "trop long")):
        r = create(a, **over)
        assert r.status_code == 400 and msg in r.text, over
    assert db.query(Site).count() == 1
    assert client_for("member_a@test.org").get("/sites/new").status_code == 403


def test_edit_rights_and_lock_against_import(world, db):
    fb = db.get(Site, 1)                                    # site OpenStreetMap « node/1 »
    a = client_for("admin_a@test.org")
    assert a.get(f"/sites/{fb.id}/edit").status_code == 403                    # site commun : super admin seulement
    root = client_for("root@test.org", "rootpassword123")
    r = root.post(f"/sites/{fb.id}/edit", data={"csrf": csrf(root, f"/sites/{fb.id}/edit"), "name": "Fontainebleau (Bas Cuvier)",
                  "place": "outdoor", "types": ["boulder"], "lat": "48.4421", "lon": "2.6342"}, follow_redirects=False)
    assert r.status_code == 303
    fb = site(db, "Fontainebleau (Bas Cuvier)")
    assert (fb.lat, fb.lon) == (48.4421, 2.6342) and {"name", "lat", "lon"} <= fb.locked_fields
    # l'import OpenStreetMap ne remet pas l'ancien nom ni l'ancienne position…
    el = {"type": "node", "id": 1, "lat": 48.4, "lon": 2.6, "tags": {"sport": "climbing", "name": "Fontainebleau", "rock": "grès"}}
    db.expire_all(); sites_import.upsert_sites(db, [el])
    fb = site(db, "Fontainebleau (Bas Cuvier)")
    assert (fb.lat, fb.lon) == (48.4421, 2.6342) and fb.rock == "grès"            # …mais complète les champs non corrigés
    root.post(f"/sites/{fb.id}/unlock", data={"csrf": csrf(root)})
    db.expire_all(); sites_import.upsert_sites(db, [el])
    assert site(db, "Fontainebleau").lat == 48.4


def test_owner_edits_own_site(world, db):
    a = client_for("admin_a@test.org"); create(a); g = site(db, "Gymnase Jean Moulin")
    a.post(f"/sites/{g.id}/edit", data={**GYM, "name": "Gymnase du Stade", "visibility": "public", "csrf": csrf(a, f"/sites/{g.id}/edit")})
    g = site(db, "Gymnase du Stade")
    assert g.is_public is True and g.locked is None                              # site local : pas de verrou
    assert client_for("admin_b@test.org").get(f"/sites/{g.id}").status_code == 200
    assert client_for("member_a@test.org").get(f"/sites/{g.id}/edit").status_code == 403


def test_hide_and_unhide(world, db):
    root = client_for("root@test.org", "rootpassword123")
    root.post("/sites/1/hide", data={"csrf": csrf(root, "/sites/1")})
    m = client_for("member_a@test.org")
    assert m.get("/sites/1").status_code == 404 and "Fontainebleau" not in m.get("/sites").text
    assert m.get("/api/sites?q=Fontaine").json()["sites"] == []
    assert "Fontainebleau" in root.get("/sites?hidden=1&outdoor=0").text
    el = {"type": "node", "id": 1, "lat": 48.4, "lon": 2.6, "tags": {"sport": "climbing", "name": "Fontainebleau"}}
    db.expire_all(); sites_import.upsert_sites(db, [el])
    db.expire_all()
    assert db.get(Site, 1).hidden is True                                        # l'import ne le fait pas réapparaître
    root.post("/sites/1/unhide", data={"csrf": csrf(root, "/sites/1")})
    assert m.get("/sites/1").status_code == 200


def test_merge_moves_outings_and_favorites(world, db):
    dup = Site(osm_id="node/2", name="Fontainebleau bis", lat=48.4001, lon=2.6001); db.add(dup); db.commit()
    a = client_for("admin_a@test.org")
    a.post("/outings/new", data={"title": "Sur le doublon", "site_id": dup.id, "day": (date.today() + timedelta(days=3)).isoformat(),
                                 "csrf": csrf(a, "/outings/new")})
    a.post(f"/sites/{dup.id}/favorite", data={"note": "Parking nord", "csrf": csrf(a, "/sites")})
    a.post("/sites/1/favorite", data={"csrf": csrf(a, "/sites")})
    root = client_for("root@test.org", "rootpassword123")
    assert a.post(f"/sites/{dup.id}/merge", data={"target": "1", "csrf": csrf(a)}).status_code == 403
    root.post(f"/sites/{dup.id}/merge", data={"target": "1", "csrf": csrf(root, f"/sites/{dup.id}")})
    db.expire_all()
    assert db.query(Outing).one().site_id == 1
    favs = db.query(ClubFavorite).all()
    assert [(f.site_id, f.note) for f in favs] == [(1, "Parking nord")]          # favori fusionné, note conservée
    d = db.get(Site, dup.id)
    assert d.hidden and d.merged_into == 1
    assert root.get(f"/sites/{dup.id}").status_code == 200 and "fusionné dans" in root.get(f"/sites/{dup.id}").text
    r = root.post(f"/sites/1/merge", data={"target": "1", "csrf": csrf(root)}, follow_redirects=False)
    assert db.get(Site, 1).hidden is not True                                     # pas de fusion sur soi-même


def test_reports_flow(world, db):
    b = client_for("admin_b@test.org")
    assert "Signaler une erreur" in b.get("/sites/1").text
    b.post("/sites/1/report", data={"message": "Le site est 2 km plus au nord", "csrf": csrf(b, "/sites/1")})
    b.post("/sites/1/report", data={"message": "x", "csrf": csrf(b, "/sites/1")})           # trop court
    assert db.query(SiteReport).count() == 1
    assert client_for("member_a@test.org").post("/sites/1/report", data={"message": "bonjour bonjour", "csrf": "x"}).status_code == 403
    root = client_for("root@test.org", "rootpassword123")
    assert "2 km plus au nord" in root.get("/admin/site-reports").text and "2 km plus au nord" in root.get("/sites/1").text
    assert "Signalements (1)" in root.get("/admin/sites/quality").text
    rid = db.query(SiteReport).one().id
    root.post(f"/admin/site-reports/{rid}/close", data={"csrf": csrf(root, "/admin/site-reports")})
    db.expire_all()
    assert db.get(SiteReport, rid).status == "closed" and "Aucun signalement" in root.get("/admin/site-reports").text
    assert b.get("/admin/site-reports").status_code == 403


def test_quality_page_duplicates_and_unnamed(world, db):
    db.add_all([Site(osm_id="node/10", name="Rocher Canon", lat=48.40, lon=2.65), Site(osm_id="node/11", name="Rocher-Canon", lat=48.41, lon=2.66),
                Site(osm_id="node/12", name="Autre", lat=48.4003, lon=2.6003),
                Site(osm_id="node/13", name=None, lat=45, lon=5), Site(osm_id="node/14", name=None, lat=46, lon=5)])
    db.commit()
    used = db.query(Site).filter_by(osm_id="node/14").one()
    db.add(ClubFavorite(club_id=world["a"].id, site_id=used.id)); db.commit()
    root = client_for("root@test.org", "rootpassword123")
    page = root.get("/admin/sites/quality").text
    assert "Rocher Canon" in page and "Rocher-Canon" in page                     # même nom, ~1,4 km
    assert "Sites sans nom (2)" in page
    root.post("/admin/sites/hide-unnamed", data={"csrf": csrf(root, "/admin/sites/quality")})
    db.expire_all()
    assert db.query(Site).filter_by(osm_id="node/13").one().hidden is True
    assert db.query(Site).filter_by(osm_id="node/14").one().hidden is not True  # utilisé par un favori : conservé
    assert client_for("admin_a@test.org").get("/admin/sites/quality").status_code == 403


def test_audit_trail(world, db):
    a = client_for("admin_a@test.org"); create(a)
    g = site(db, "Gymnase Jean Moulin")
    a.post(f"/sites/{g.id}/hide", data={"csrf": csrf(a, f"/sites/{g.id}")})
    events = [e.event for e in db.query(AuditLog).filter(AuditLog.event.like("site.%")).order_by(AuditLog.id)]
    assert events == ["site.created", "site.hidden"]


def test_migration_keeps_existing_sites_visible(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(text("INSERT INTO sites (osm_id, name, lat, lon, outdoor, types, updated_at) VALUES ('node/1','Ancien',1,2,1,'','2026-01-01')"))
        c.execute(text("DROP INDEX ix_sites_club_id"))
        for col in ("address", "club_id", "is_public", "hidden", "merged_into", "locked", "created_by"):
            c.execute(text(f"ALTER TABLE sites DROP COLUMN {col}"))
    upgrade_schema(engine)
    assert {"is_public", "hidden", "locked"} <= {c["name"] for c in inspect(engine).get_columns("sites")}
    assert "ix_sites_club_id" in {i["name"] for i in inspect(engine).get_indexes("sites")}   # index recréé
    with engine.connect() as c:
        assert c.execute(text("SELECT is_public, hidden FROM sites")).one() == (1, 0)
