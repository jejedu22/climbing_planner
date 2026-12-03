"""Gestion de la liste des sites : ajout (salles, gymnases…), correction, masquage, fusion, signalements."""
import math
import re
import secrets
import unicodedata

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ..audit import audit
from ..db import get_db
from ..models import TYPE_LABELS, Club, ClubFavorite, Outing, Site, SiteReport, User, utcnow
from ..security import admin_required, login_required, super_required
from ..web import flash, render
from .sites import can_edit_site

router = APIRouter()
EDITABLE = ("name", "lat", "lon", "outdoor", "types", "rock", "website", "description", "address")


class FormError(ValueError):
    pass


def _parse(form: dict, user: User) -> dict:
    name = " ".join((form.get("name") or "").split())
    if not 2 <= len(name) <= 120:
        raise FormError("Le nom doit contenir entre 2 et 120 caractères.")
    try:
        lat, lon = float(str(form.get("lat", "")).replace(",", ".")), float(str(form.get("lon", "")).replace(",", "."))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError
    except ValueError:
        raise FormError("Placez le site sur la carte (latitude / longitude invalides).")
    types = [t for t in form.get("types", []) if t in TYPE_LABELS]
    website = (form.get("website") or "").strip()
    if website and (len(website) > 500 or not re.match(r"^https?://[^\s<>\"']+$", website)):
        raise FormError("Adresse web invalide (elle doit commencer par http:// ou https://).")
    fields = {"address": 200, "rock": 60, "description": 2000}
    out = {"name": name, "lat": round(lat, 6), "lon": round(lon, 6), "types": ",".join(types),
           "outdoor": form.get("place") != "indoor", "website": website or None}
    for key, limit in fields.items():
        value = (form.get(key) or "").strip()
        if len(value) > limit:
            raise FormError(f"Champ « {key} » trop long ({limit} caractères maximum).")
        out[key] = value or None
    return out


async def _form(request: Request) -> dict:
    data = await request.form()
    form = {k: data.get(k) for k in ("name", "lat", "lon", "place", "address", "rock", "website", "description", "visibility")}
    form["types"] = data.getlist("types")
    return form


def _site(db: Session, site_id: int) -> Site:
    site = db.get(Site, site_id)
    if site is None:
        raise HTTPException(404)
    return site


def _editable(db: Session, user: User, site_id: int) -> Site:
    site = _site(db, site_id)
    if not site.visible_to(user):
        raise HTTPException(404)
    if not can_edit_site(user, site):
        raise HTTPException(403, "Seul le super administrateur modifie les sites communs : utilisez « Signaler une erreur ».")
    return site


# --- Ajout -------------------------------------------------------------------------------------

@router.get("/sites/new")
def site_new_form(request: Request, user: User = Depends(admin_required)):
    return render(request, "site_form.html", site=None, form={"place": "indoor", "types": [], "visibility": "club"},
                  type_labels=TYPE_LABELS)


@router.post("/sites/new")
async def site_create(request: Request, user: User = Depends(admin_required), db: Session = Depends(get_db)):
    form = await _form(request)
    try:
        values = _parse(form, user)
    except FormError as exc:
        return render(request, "site_form.html", 400, site=None, form=form, error=str(exc), type_labels=TYPE_LABELS)
    if user.is_super:                          # site commun
        values.update(club_id=None, is_public=True)
    else:                                      # site du club, privé ou partagé selon le choix
        values.update(club_id=user.club_id, is_public=form.get("visibility") == "public")
    site = Site(osm_id=f"local/{secrets.token_hex(8)}", created_by=user.id, hidden=False, updated_at=utcnow(), **values)
    db.add(site)
    db.commit()
    audit("site.created", request, club_id=site.club_id, target=f"site:{site.id}", detail=site.name)
    flash(request, "Site ajouté.", "ok")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


# --- Modification ---------------------------------------------------------------------------

@router.get("/sites/{site_id}/edit")
def site_edit_form(site_id: int, request: Request, user: User = Depends(admin_required), db: Session = Depends(get_db)):
    site = _editable(db, user, site_id)
    form = {k: getattr(site, k) for k in EDITABLE}
    form.update(place="outdoor" if site.outdoor else "indoor", types=site.types.split(","),
                visibility="public" if site.is_public is not False else "club")
    return render(request, "site_form.html", site=site, form=form, type_labels=TYPE_LABELS)


@router.post("/sites/{site_id}/edit")
async def site_edit(site_id: int, request: Request, user: User = Depends(admin_required), db: Session = Depends(get_db)):
    site = _editable(db, user, site_id)
    form = await _form(request)
    try:
        values = _parse(form, user)
    except FormError as exc:
        return render(request, "site_form.html", 400, site=site, form=form, error=str(exc), type_labels=TYPE_LABELS)
    changed = [k for k, v in values.items() if getattr(site, k) != v]
    for k in changed:
        setattr(site, k, values[k])
    if not site.is_local and changed:          # site OpenStreetMap corrigé : l'import ne l'écrasera plus
        site.locked = ",".join(sorted(site.locked_fields | set(changed)))
    if site.club_id is not None and form.get("visibility") in ("public", "club"):
        site.is_public = form.get("visibility") == "public"
    site.updated_at = utcnow()
    db.commit()
    audit("site.updated", request, club_id=site.club_id, target=f"site:{site.id}", detail=",".join(changed) or None)
    flash(request, "Site mis à jour." + (" Les champs modifiés ne seront plus écrasés par l'import OpenStreetMap."
                                         if changed and not site.is_local else ""), "ok")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


@router.post("/sites/{site_id}/unlock")
def site_unlock(site_id: int, request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    site = _site(db, site_id)
    site.locked = None
    db.commit()
    audit("site.unlocked", request, target=f"site:{site.id}")
    flash(request, "Le prochain import OpenStreetMap remettra les données d'origine.", "ok")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


@router.post("/sites/{site_id}/hide")
def site_hide(site_id: int, request: Request, user: User = Depends(admin_required), db: Session = Depends(get_db)):
    site = _editable(db, user, site_id)
    site.hidden = True
    db.commit()
    audit("site.hidden", request, club_id=site.club_id, target=f"site:{site.id}", detail=site.name)
    flash(request, "Site masqué : il n'apparaît plus dans les listes ni sur la carte.", "ok")
    return RedirectResponse("/sites", status_code=303)


@router.post("/sites/{site_id}/unhide")
def site_unhide(site_id: int, request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    site = _site(db, site_id)
    site.hidden, site.merged_into = False, None
    db.commit()
    audit("site.unhidden", request, club_id=site.club_id, target=f"site:{site.id}")
    flash(request, "Site de nouveau visible.", "ok")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


def merge_sites(db: Session, dup: Site, keep: Site) -> None:
    """Fusionne `dup` dans `keep` : sorties, favoris et signalements suivent ; `dup` est masqué."""
    db.execute(update(Outing).where(Outing.site_id == dup.id).values(site_id=keep.id))
    db.execute(update(SiteReport).where(SiteReport.site_id == dup.id).values(site_id=keep.id))
    for fav in db.scalars(select(ClubFavorite).where(ClubFavorite.site_id == dup.id)).all():
        existing = db.get(ClubFavorite, (fav.club_id, keep.id))
        if existing is None:
            db.add(ClubFavorite(club_id=fav.club_id, site_id=keep.id, note=fav.note, added_by=fav.added_by))
        elif fav.note and not existing.note:
            existing.note = fav.note
        db.delete(fav)
    db.execute(update(Site).where(Site.merged_into == dup.id).values(merged_into=keep.id))
    dup.hidden, dup.merged_into = True, keep.id


@router.post("/sites/{site_id}/merge")
def site_merge(site_id: int, request: Request, target: str = Form(""), next: str = Form(""),
               user: User = Depends(super_required), db: Session = Depends(get_db)):
    from .favorites import safe_next
    dup = _site(db, site_id)
    keep = db.get(Site, int(target)) if target.strip().isdigit() else None
    if keep is None or keep.id == dup.id or keep.hidden:
        flash(request, "Site à conserver introuvable (indiquez son numéro, visible dans son adresse /sites/N).", "error")
        return RedirectResponse(safe_next(next, f"/sites/{dup.id}"), status_code=303)
    merge_sites(db, dup, keep)
    db.commit()
    audit("site.merged", request, target=f"site:{dup.id}", detail=f"fusionné dans site:{keep.id}")
    flash(request, f"« {dup.display_name} » fusionné dans « {keep.display_name} ».", "ok")
    return RedirectResponse(safe_next(next, f"/sites/{keep.id}"), status_code=303)


# --- Signalements -------------------------------------------------------------------------------

@router.post("/sites/{site_id}/report")
def site_report(site_id: int, request: Request, message: str = Form(""), user: User = Depends(admin_required),
                db: Session = Depends(get_db)):
    site = _site(db, site_id)
    if not site.visible_to(user):
        raise HTTPException(404)
    message = message.strip()
    if not 5 <= len(message) <= 1000:
        flash(request, "Décrivez l'erreur (5 à 1 000 caractères).", "error")
        return RedirectResponse(f"/sites/{site.id}", status_code=303)
    db.add(SiteReport(site_id=site.id, club_id=user.club_id, user_id=user.id, message=message))
    db.commit()
    audit("site.reported", request, target=f"site:{site.id}")
    flash(request, "Merci : l'erreur est transmise au super administrateur.", "ok")
    return RedirectResponse(f"/sites/{site.id}", status_code=303)


def open_reports(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(SiteReport).where(SiteReport.status == "open")) or 0


@router.get("/admin/site-reports")
def reports_page(request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    rows = db.scalars(select(SiteReport).where(SiteReport.status == "open").order_by(SiteReport.created_at)).all()
    clubs = {c.id: c.name for c in db.scalars(select(Club))}
    return render(request, "admin_site_reports.html", rows=rows, clubs=clubs)


@router.post("/admin/site-reports/{report_id}/close")
def report_close(report_id: int, request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    rep = db.get(SiteReport, report_id)
    if rep is None:
        raise HTTPException(404)
    rep.status, rep.closed_at = "closed", utcnow()
    db.commit()
    audit("site.report_closed", request, target=f"site:{rep.site_id}")
    flash(request, "Signalement traité.", "ok")
    return RedirectResponse("/admin/site-reports", status_code=303)


# --- Qualité de la liste : doublons probables, sites sans nom -------------------------------------

def _norm(name: str | None) -> str:
    n = unicodedata.normalize("NFKD", (name or "").lower())
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in n if not unicodedata.combining(c)))


def _dist_m(a, b) -> float:
    dlat = math.radians(b[1] - a[1])
    dlon = math.radians(b[2] - a[2]) * math.cos(math.radians((a[1] + b[1]) / 2))
    return 6371000 * math.hypot(dlat, dlon)


def duplicate_pairs(db: Session, limit: int = 150) -> list[tuple]:
    """Paires probables : même nom à moins de 3 km, ou deux sites à moins de 100 m. Grille de ~1 km."""
    rows = db.execute(select(Site.id, Site.lat, Site.lon, Site.name)
                      .where(or_(Site.hidden.is_(False), Site.hidden.is_(None)))).all()
    grid: dict[tuple, list] = {}
    for r in rows:
        grid.setdefault((int(r.lat * 100), int(r.lon * 100)), []).append(r)
    pairs = []
    for (gx, gy), cell in grid.items():
        near = [s for dx in (-3, -2, -1, 0, 1, 2, 3) for dy in (-3, -2, -1, 0, 1, 2, 3) for s in grid.get((gx + dx, gy + dy), [])]
        for a in cell:
            na = _norm(a.name)
            for b in near:
                if b.id <= a.id:
                    continue
                d = _dist_m(a, b)
                if d < 100 or (na and na == _norm(b.name) and d < 3000):
                    pairs.append((round(d), a.id, b.id))
    pairs.sort()
    return pairs[:limit]


@router.get("/admin/sites/quality")
def quality_page(request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    pairs = duplicate_pairs(db)
    ids = {i for _, a, b in pairs for i in (a, b)}
    sites = {s.id: s for s in db.scalars(select(Site).where(Site.id.in_(ids or {0})))}
    unnamed = db.scalar(select(func.count()).select_from(Site).where(
        Site.name.is_(None), or_(Site.hidden.is_(False), Site.hidden.is_(None)))) or 0
    hidden = db.scalar(select(func.count()).select_from(Site).where(Site.hidden.is_(True))) or 0
    club_sites = db.scalars(select(Site).where(Site.club_id.is_not(None), or_(Site.hidden.is_(False), Site.hidden.is_(None)))
                            .order_by(Site.name)).all()
    clubs = {c.id: c.name for c in db.scalars(select(Club))}
    return render(request, "admin_site_quality.html", pairs=[(d, sites[a], sites[b]) for d, a, b in pairs],
                  unnamed=unnamed, hidden=hidden, club_sites=club_sites, clubs=clubs, reports=open_reports(db))


@router.post("/admin/sites/hide-unnamed")
def hide_unnamed(request: Request, user: User = Depends(super_required), db: Session = Depends(get_db)):
    """Masque les sites OpenStreetMap sans nom, sauf ceux utilisés par une sortie ou un favori."""
    used = select(Outing.site_id).union(select(ClubFavorite.site_id))
    res = db.execute(update(Site).where(Site.name.is_(None), Site.osm_id.not_like("local/%"),
                                        or_(Site.hidden.is_(False), Site.hidden.is_(None)), Site.id.not_in(used))
                     .values(hidden=True))
    db.commit()
    audit("sites.unnamed_hidden", request, detail=f"{res.rowcount} site(s)")
    flash(request, f"{res.rowcount} site(s) sans nom masqué(s).", "ok")
    return RedirectResponse("/admin/sites/quality", status_code=303)
