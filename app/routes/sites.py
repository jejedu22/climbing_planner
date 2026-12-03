from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import TYPE_LABELS, Club, ClubFavorite, Site, User
from ..security import login_required
from ..services import weather
from ..web import render
from .favorites import favorite_ids, map_view

router = APIRouter()
PAGE = 30


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def visible_clause(user: User, show_hidden: bool = False):
    """Sites visibles : non masqués, et publics ou appartenant au club de l'utilisateur."""
    not_hidden = or_(Site.hidden.is_(False), Site.hidden.is_(None))
    if user.is_super:
        return None if show_hidden else not_hidden
    return and_(not_hidden, or_(Site.is_public.is_(True), Site.is_public.is_(None),
                                and_(Site.club_id.is_not(None), Site.club_id == user.club_id)))


def _filtered(q: str, outdoor: bool, kind: str, fav_club: int | None = None, user: User | None = None,
              show_hidden: bool = False):
    stmt = select(Site)
    if user is not None:
        clause = visible_clause(user, show_hidden)
        if clause is not None:
            stmt = stmt.where(clause)
    if fav_club is not None:
        stmt = stmt.where(Site.id.in_(select(ClubFavorite.site_id).where(ClubFavorite.club_id == fav_club)))
    if q:
        stmt = stmt.where(Site.name.ilike(_like(q), escape="\\"))
    if outdoor:
        stmt = stmt.where(Site.outdoor.is_(True))
    if kind in TYPE_LABELS:
        stmt = stmt.where(Site.types.contains(kind))
    return stmt


def can_edit_site(user: User, site: Site) -> bool:
    """Super administrateur : tout site. Administrateur de club : les sites ajoutés par son club."""
    return user.is_super or (user.is_admin and site.club_id is not None and site.club_id == user.club_id)


@router.get("/sites")
def sites_page(request: Request, q: str = "", kind: str = "", outdoor: int = 1, page: int = 1, fav: int = 0,
               mine: int = 0, hidden: int = 0, user: User = Depends(login_required), db: Session = Depends(get_db)):
    q = q.strip()[:100]
    page = max(page, 1)
    fav_only = bool(fav) and user.club_id is not None
    show_hidden = bool(hidden) and user.is_super
    stmt = _filtered(q, bool(outdoor), kind, user.club_id if fav_only else None, user, show_hidden)
    if show_hidden:
        stmt = stmt.where(Site.hidden.is_(True))
    if mine and user.club_id:
        stmt = stmt.where(Site.club_id == user.club_id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(
        stmt.order_by(Site.name.is_(None), Site.name).offset((page - 1) * PAGE).limit(PAGE)
    ).all()
    fav_ids = {r for r in db.scalars(select(ClubFavorite.site_id).where(ClubFavorite.club_id == user.club_id))} \
        if user.club_id else set()
    return render(request, "sites.html", rows=rows, total=total, q=q, kind=kind, fav=int(fav_only), fav_ids=fav_ids,
                  mine=int(bool(mine and user.club_id)), hidden=int(show_hidden),
                  view=map_view(db, user.club),
                  outdoor=outdoor, page=page, pages=max(1, -(-total // PAGE)), type_labels=TYPE_LABELS)


@router.get("/api/sites")
def sites_api(q: str = "", bbox: str = "", kind: str = "", outdoor: int = 1, fav: int = 0,
              limit: int = Query(300, ge=1, le=500),
              user: User = Depends(login_required), db: Session = Depends(get_db)):
    """Sites au format JSON : par zone visible (bbox=sud,ouest,nord,est) ou par recherche de nom."""
    if fav and user.club_id is None:
        return {"truncated": False, "sites": []}        # pas de club : pas de favoris
    stmt = _filtered(q.strip()[:100], bool(outdoor), kind, user.club_id if fav else None, user)
    if bbox:
        try:
            s, w, n, e = (float(v) for v in bbox.split(","))
        except ValueError:
            raise HTTPException(400, "bbox invalide")
        stmt = stmt.where(Site.lat.between(s, n), Site.lon.between(w, e))
    rows = db.scalars(stmt.order_by(Site.name.is_(None), Site.name).limit(limit + 1)).all()
    ids = favorite_ids(db, user.club_id)
    return {
        "truncated": len(rows) > limit,
        "sites": [{"id": r.id, "name": r.display_name, "lat": r.lat, "lon": r.lon,
                   "types": r.type_labels, "fav": r.id in ids} for r in rows[:limit]],
    }


@router.get("/sites/{site_id}")
def site_detail(site_id: int, request: Request, user: User = Depends(login_required),
                db: Session = Depends(get_db)):
    site = db.get(Site, site_id)
    if site is None or not site.visible_to(user):
        raise HTTPException(404)          # site privé d'un autre club : on ne révèle pas son existence
    if site.merged_into and not user.is_super:
        return RedirectResponse(f"/sites/{site.merged_into}", status_code=303)
    fav = db.get(ClubFavorite, (user.club_id, site.id)) if user.club_id else None
    fav_clubs, clubs = [], []
    if user.is_super:   # le super administrateur voit et gère les favoris de tous les clubs
        clubs = db.scalars(select(Club).order_by(Club.name)).all()
        have = set(db.scalars(select(ClubFavorite.club_id).where(ClubFavorite.site_id == site.id)))
        fav_clubs = [c for c in clubs if c.id in have]
    from ..models import SiteReport
    owner = db.get(Club, site.club_id) if site.club_id else None
    reports = db.scalars(select(SiteReport).where(SiteReport.site_id == site.id, SiteReport.status == "open")).all() \
        if user.is_super else []
    return render(request, "site_detail.html", site=site, fav=fav, fav_clubs=fav_clubs, clubs=clubs, owner=owner,
                  can_edit=can_edit_site(user, site), reports=reports,
                  forecast=weather.get_forecast(site.lat, site.lon))
