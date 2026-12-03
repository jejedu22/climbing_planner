"""Matériel prêté par le club : demandes des participants et récapitulatif à emporter."""
from ..models import GEAR_ITEMS

MAX_NOTE = 200


def clean(items: list[str], note: str) -> tuple[str | None, str | None]:
    """Codes connus uniquement, dans l'ordre de la liste ; note sur une ligne, 200 caractères maximum."""
    chosen = [code for code in GEAR_ITEMS if code in set(items)]
    note = " ".join((note or "").split())[:MAX_NOTE]
    return (",".join(chosen) or None), (note or None) if chosen or note else None


def summary(people: list) -> dict:
    """people : objets ayant .name, .gear_items, .gear_note. Totaux par article et détail par personne."""
    totals = {code: 0 for code in GEAR_ITEMS}
    rows = []
    for p in people:
        items = p.gear_items
        if not items and not p.gear_note:
            continue
        for code in items:
            totals[code] += 1
        rows.append({"name": p.name, "labels": [GEAR_ITEMS[c] for c in items], "note": p.gear_note})
    return {"totals": [(GEAR_ITEMS[c], n) for c, n in totals.items() if n], "rows": rows, "count": len(rows)}
