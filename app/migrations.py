"""Mise à niveau légère du schéma au démarrage (sans Alembic).

`create_all` crée les tables manquantes mais n'ajoute pas de colonnes à une table existante.
Chaque entrée de COLUMNS est ajoutée si elle manque (ALTER TABLE ADD COLUMN, portable
SQLite/PostgreSQL) ; les données existantes sont ensuite complétées. Idempotent.
"""
import logging

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .models import User, split_name

log = logging.getLogger("migrations")

# (table, colonne, définition SQL)
COLUMNS = [
    ("users", "first_name", "VARCHAR(60)"),
    ("users", "last_name", "VARCHAR(60)"),
    ("users", "phone", "VARCHAR(32)"),
    ("clubs", "home_lat", "FLOAT"),
    ("clubs", "home_lon", "FLOAT"),
    ("clubs", "home_label", "VARCHAR(80)"),
    ("users", "pending", "BOOLEAN"),
    ("sites", "address", "VARCHAR(200)"),
    ("sites", "club_id", "INTEGER"),
    ("sites", "is_public", "BOOLEAN"),
    ("sites", "hidden", "BOOLEAN"),
    ("sites", "merged_into", "INTEGER"),
    ("sites", "locked", "VARCHAR(200)"),
    ("sites", "created_by", "INTEGER"),
    ("participations", "gear", "VARCHAR(200)"),
    ("participations", "gear_note", "VARCHAR(200)"),
    ("outing_guests", "gear", "VARCHAR(200)"),
    ("outing_guests", "gear_note", "VARCHAR(200)"),
    ("outings", "kind", "VARCHAR(10)"),
    ("outings", "category", "VARCHAR(20)"),
    ("outings", "location", "VARCHAR(200)"),
    ("outings", "link_url", "VARCHAR(500)"),
    ("outings", "link_label", "VARCHAR(120)"),
]

# Contraintes assouplies (PostgreSQL seulement : SQLite ne sait pas modifier une colonne)
POSTGRES_ALTERS = [
    "ALTER TABLE outings ALTER COLUMN site_id DROP NOT NULL",   # un événement peut ne pas avoir de site
]

# Index des colonnes ajoutées (create_all ne crée pas les index d'une table existante)
INDEXES = [
    ("ix_sites_club_id", "sites", "club_id"),
]

# Valeur des colonnes ajoutées pour les lignes existantes (sinon NULL)
DEFAULTS = [
    ("sites", "is_public", "TRUE"),
    ("sites", "hidden", "FALSE"),
    ("outings", "kind", "'outing'"),
]


def upgrade_schema(engine: Engine) -> None:
    insp = inspect(engine)
    added = []
    with engine.begin() as conn:
        for table, column, ddl in COLUMNS:
            if table in insp.get_table_names() and column not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {column} {ddl}'))
                added.append(f"{table}.{column}")
        for name, table, column in INDEXES:
            if table in insp.get_table_names():
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"))
        for table, column, value in DEFAULTS:
            if table in insp.get_table_names() and f"{table}.{column}" in added:
                conn.execute(text(f"UPDATE {table} SET {column} = {value} WHERE {column} IS NULL"))
        if engine.dialect.name == "postgresql" and "outings" in insp.get_table_names():
            for statement in POSTGRES_ALTERS:
                conn.execute(text(statement))   # sans effet si déjà appliqué
    if added:
        log.warning("Schéma mis à niveau : colonnes ajoutées %s", ", ".join(added))
    backfill_names(engine)


def backfill_names(engine: Engine) -> int:
    """Renseigne prénom/nom des comptes existants à partir du nom d'affichage."""
    with Session(engine) as db:
        users = db.scalars(select(User).where(User.first_name.is_(None), User.last_name.is_(None))).all()
        for u in users:
            u.first_name, u.last_name = split_name(u.name)
        db.commit()
        if users:
            log.warning("Prénom/nom déduits du nom d'affichage pour %d compte(s)", len(users))
        return len(users)
