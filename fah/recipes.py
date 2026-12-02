"""Import every profession recipe from Blizzard's static API into the database.

    python -m fah recipes --all

Walks /data/wow/profession/index -> /profession/{id} -> /profession/{id}/skill-tier/{tier}
-> /recipe/{id}. Recipes without a crafted item (enchants on gear, for example) are
skipped, because there is nothing to sell. Names of products and reagents that come
with the recipes fill gaps the item endpoint leaves (it 404s for many Forever items).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from .store import Store


def _name(v) -> str:
    if isinstance(v, dict):
        return v.get("en_US") or next(iter(v.values()), "")
    return v or ""


def parse_recipe(r: dict) -> dict | None:
    """Product, average yield and reagents from a /recipe/{id} response, or None."""
    crafted = r.get("crafted_item") or r.get("alliance_crafted_item") or r.get("horde_crafted_item")
    if not crafted or not crafted.get("id"):
        return None
    q = r.get("crafted_quantity") or {}
    if "value" in q:
        yield_ = float(q["value"])
    elif "minimum" in q:
        yield_ = (float(q["minimum"]) + float(q.get("maximum", q["minimum"]))) / 2
    else:
        yield_ = 1.0
    reagents: dict[int, int] = {}
    names = {int(crafted["id"]): _name(crafted.get("name"))}
    for x in r.get("reagents") or []:
        rid = int(x["reagent"]["id"])
        reagents[rid] = reagents.get(rid, 0) + int(x.get("quantity", 1))
        names[rid] = _name(x["reagent"].get("name"))
    if not reagents:
        return None
    return {"name": _name(r.get("name")), "product": int(crafted["id"]), "yield": yield_ or 1.0,
            "reagents": reagents, "names": names}


def _safe_item(client):
    def get(iid):
        try:
            return client.item(iid)
        except Exception:  # leave it unknown; the collector retries later
            return False
    return get


def recipe_index(client) -> list[tuple[int, str, str]]:
    """Every (recipe_id, profession, category) listed by the profession endpoints."""
    out: list[tuple[int, str, str]] = []
    for p in client.get("/data/wow/profession/index", kind="static").get("professions", []):
        prof = client.get(f"/data/wow/profession/{p['id']}", kind="static")
        pname = _name(prof.get("name") or p.get("name"))
        for tier in prof.get("skill_tiers") or []:
            st = client.get(f"/data/wow/profession/{p['id']}/skill-tier/{tier['id']}", kind="static")
            for cat in st.get("categories") or []:
                for rec in cat.get("recipes") or []:
                    out.append((int(rec["id"]), pname, _name(cat.get("name"))))
    return out


def import_all(client, store: Store, workers: int = 20, log=print) -> int:
    index = recipe_index(client)
    profs = sorted({p for _, p, _ in index})
    log(f"{len(index)} recipes in {len(profs)} professions: {', '.join(profs)}")
    saved = skipped = failed = 0
    names: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(client.recipe, rid): (rid, prof, cat) for rid, prof, cat in index}
        for n, fut in enumerate(as_completed(futures), 1):
            rid, prof, cat = futures[fut]
            try:
                r = fut.result()
            except Exception as e:  # keep going; a re-run picks up what failed
                failed += 1
                log(f"  recipe {rid}: {e}")
                continue
            parsed = parse_recipe(r) if r else None
            if not parsed:
                skipped += 1
                continue
            store.save_recipe(rid, parsed["name"], prof, cat, parsed["product"], parsed["yield"],
                              parsed["reagents"])
            names.update(parsed["names"])
            saved += 1
            if n % 200 == 0:
                store.db.commit()
                log(f"  {n}/{len(index)}")
    store.db.commit()
    # Look up products and reagents the items table doesn't know yet (vendor prices),
    # then fill in names from the recipes wherever the item endpoint had none.
    known = {r[0] for r in store.db.execute("SELECT item_id FROM items")}
    todo = [i for i in names if i not in known]
    if todo:
        log(f"Looking up {len(todo)} recipe items not seen yet")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for iid, data in zip(todo, pool.map(_safe_item(client), todo)):
                if data is not False:
                    store.save_item(iid, data)
    for iid, nm in names.items():
        store.save_name(iid, nm)
    store.db.commit()
    log(f"Saved {saved} recipes that make an item; skipped {skipped} that don't"
        + (f"; {failed} failed (run again to retry)" if failed else "") + ".")
    return saved
