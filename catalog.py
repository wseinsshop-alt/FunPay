"""Owner-defined rules. Static config is authoritative, Telegram can only add stock."""

import json
from hashlib import sha256


def snapshot(lots):
    result = []
    for lot in lots:
        if not str(lot.id).isdecimal():
            continue
        entry = dict(
            id=int(lot.id),
            game=lot.subcategory.category.id,
            section=lot.subcategory.id,
            name=lot.subcategory.category.name,
            title=(lot.title or "").strip(),
            price=f"{lot.price} {lot.currency.name}",
            auto=bool(lot.auto),
        )
        # Bind the button to a specific snapshot, not an index in a changing list.
        entry["key"] = sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()[
            :20
        ]
        result.append(entry)
    return json.dumps(result)


def listings(db):
    return json.loads(db.get("catalog_v2", "[]"))


def products(c, db):
    items = c["products"].copy()
    for sku, p in json.loads(db.get("bindings", "{}")).items():
        if sku in items or any(
            other.get("lot") == p["source"]
            or (
                p["section"] == other["section"]
                and p["title"] == other["title"].strip()
            )
            for other in items.values()
        ):
            raise ValueError("conflicting rule")
        items[sku] = p
    for sku, p in tuple(items.items()):
        if p.get("source"):
            pricing = db.get("pricing:" + sku)
            if pricing:
                items[sku] = {**p, **json.loads(pricing)}
    return items


def categories(c, db):
    games = set(c["categories"])
    for k, v in db.rows("SELECT k,v FROM meta WHERE k LIKE 'raise:%'"):
        game = int(k.split(":")[1])
        if v == "1":
            games.add(game)
        else:
            games.discard(game)
    return sorted(games)


def find(db, key):
    return next((lot for lot in listings(db) if lot["key"] == key), None)


def eligible(c, db, lot):
    if not lot["title"] or lot["auto"]:
        return False
    if (
        sum(
            other["title"] == lot["title"] and other["section"] == lot["section"]
            for other in listings(db)
        )
        != 1
    ):
        return False
    return not any(
        p.get("lot") == lot["id"]
        or p.get("source") == lot["id"]
        or (p["title"].strip() == lot["title"] and p["section"] == lot["section"])
        for p in products(c, db).values()
    )


def bind(c, db, key, manage):
    lot = find(db, key)
    if not lot or not eligible(c, db, lot) or db.get("run") == "1":
        return None
    sku = f"fp{lot['id']}"
    if sku in products(c, db):
        return None
    p = dict(source=lot["id"], section=lot["section"], title=lot["title"])
    if manage:
        p["lot"] = lot["id"]
    rules = json.loads(db.get("bindings", "{}"))
    rules[sku] = p
    db.set("bindings", json.dumps(rules))
    return sku


def unbind(db, sku):
    rules = json.loads(db.get("bindings", "{}"))
    if sku not in rules or db.get("run") == "1":
        return False
    if db.get(f"hidden:{rules[sku]['source']}") == sku or db.count(sku):
        return False
    del rules[sku]
    db.set("pricing:" + sku, "")
    db.set("bindings", json.dumps(rules))
    return True
