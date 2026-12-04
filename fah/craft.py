"""Crafting profit from inferred auction house sales (the web app's heatmap).

Blizzard's API has no sale records, so a sale is inferred from two consecutive
snapshots: a listing that disappeared, or whose stack shrank, while it still had
too much time left to have expired. The sale price is that listing's unit price
and the quantity is the units that went. Time-left buckets give the least time a
listing had: SHORT none, MEDIUM 30 minutes, LONG 2 hours, VERY_LONG 12 hours. A
listing only counts when that minimum covers the gap between the two snapshots.
Cancelled auctions look the same as sales, so treat the counts as an upper bound.
"""

from __future__ import annotations

import math
import sqlite3
import threading

import time

from .store import (item_auctions, item_listings, load_recipes, snapshot_listings, snapshot_times,
                    summary_q25, summary_sales)

from . import market

MIN_HOURS_LEFT = {"SHORT": 0.0, "MEDIUM": 0.5, "LONG": 2.0, "VERY_LONG": 12.0}

# Reagents sold by NPC vendors in the original game (Classic item ids), with the
# usual vendor price in copper. The item API's purchase_price is preferred when the
# items table has it. Forever-only vendor items can be added in vendor_items.json
# next to the database: {"item_id": price_in_copper, ...}.
VENDOR_REAGENTS = {
    159: 25, 1179: 125, 2320: 10, 2321: 100, 4291: 500, 8343: 2000, 14341: 5000,
    2324: 25, 2604: 50, 2605: 100, 6260: 50, 6261: 1000, 4340: 350, 4341: 500, 4342: 2500,
    2325: 1000, 10290: 2500, 2880: 100, 3466: 2000, 3857: 500, 3371: 20, 3372: 200,
    8925: 2500, 18256: 30000, 4289: 50, 2678: 10, 2692: 40, 3713: 160, 2665: 20,
    4470: 38, 4399: 200, 4400: 2000, 6217: 124, 2928: 20, 8924: 100, 2930: 25,
    5173: 100, 8923: 200, 10647: 2000, 10648: 125, 2894: 50,
}


def weighted_mean(prices: dict[int, int]) -> float | None:
    """Mean unit price where each unit counts once (total paid / units). prices maps price -> units."""
    units = sum(prices.values())
    return sum(p * n for p, n in prices.items()) / units if units else None


def weighted_median(prices: dict[int, int]) -> float | None:
    """Median unit price where each unit counts once. prices maps price -> units."""
    total = sum(prices.values())
    if not total:
        return None
    ordered = sorted(prices.items())

    def kth(k):
        seen = 0
        for p, n in ordered:
            seen += n
            if k < seen:
                return p
    if total % 2:
        return float(kth(total // 2))
    return (kth(total // 2 - 1) + kth(total // 2)) / 2


def lower_half_median(prices: dict[int, int]) -> float | None:
    """q25: median of the cheaper half of the units on sale."""
    total = sum(prices.values())
    if not total:
        return None
    half, seen, low = max(1, total // 2), 0, {}
    for p, n in sorted(prices.items()):
        take = min(n, half - seen)
        if take <= 0:
            break
        low[p] = take
        seen += take
    return weighted_median(low)


def sales_between(prev: dict[int, tuple], cur: dict[int, int], gap_hours: float) -> dict[int, dict[int, int]]:
    """Inferred sales between two snapshots as {item_id: {unit_price: units}}.

    prev: auction_id -> (item_id, quantity, unit_price, time_left); cur: auction_id -> quantity.
    """
    out: dict[int, dict[int, int]] = {}
    for aid, (iid, qty, unit, tl) in prev.items():
        if not unit or unit <= 0:
            continue
        left = cur.get(aid)
        if left is None:
            if MIN_HOURS_LEFT.get(tl, 0.0) < gap_hours:
                continue  # it may simply have expired
            sold = qty
        else:
            sold = qty - left  # part of a stack bought
        if sold > 0:
            d = out.setdefault(iid, {})
            d[unit] = d.get(unit, 0) + sold
    return out


_cache: dict[tuple, object] = {}
_lock = threading.Lock()


def _snapshot(db, house: int, ts: int) -> dict[int, tuple]:
    return {aid: (iid, qty, unit, tl) for iid, aid, _key, qty, unit, tl in snapshot_listings(db, house, ts)}


def _lots(db, house: int, ts: int) -> dict[int, tuple]:
    return {aid: (iid, key, qty, unit, tl) for iid, aid, key, qty, unit, tl in snapshot_listings(db, house, ts)}


def pair_sales(db, house: int, t0: int, t1: int) -> dict[int, dict[int, int]]:
    """Real sales between two snapshots, cached (old snapshots never change): vanished
    lots that were relisted or passed over for an identical cheaper lot don't count
    (market.classify). Read from the collector's snapshot_summary row when there is
    one (a few KB); otherwise worked out from both snapshots' listings (megabytes)."""
    key = ("sales", house, t0, t1)
    with _lock:
        if key in _cache:
            return _cache[key]
    stored = summary_sales(db, house, t1)
    if stored is not None and stored[0] == t0:
        result = stored[1]
    else:
        result = market.sales_only(market.classify(_lots(db, house, t0), _lots(db, house, t1),
                                                   (t1 - t0) / 3600))
    with _lock:
        _cache[key] = result
    return result


def q25_of(rows) -> dict[int, float]:
    """q25 of listed unit prices per item, from (item_id, quantity, unit_price) rows."""
    groups: dict[int, dict[int, int]] = {}
    for iid, qty, unit in rows:
        if unit and unit > 0:
            g = groups.setdefault(iid, {})
            g[unit] = g.get(unit, 0) + (qty or 1)
    return {iid: lower_half_median(g) for iid, g in groups.items()}


def listing_q25(db, house: int, ts: int) -> dict[int, float]:
    """q25 of the listings on sale at one snapshot, per item (fallback reagent price)."""
    key = ("q25", house, ts)
    with _lock:
        if key in _cache:
            return _cache[key]
    result = summary_q25(db, house, ts)
    if result is None:
        result = q25_of((iid, qty, unit) for iid, _aid, _key, qty, unit, _tl
                        in snapshot_listings(db, house, ts))
    with _lock:
        _cache[key] = result
    return result


def summarize_snapshot(prev: dict[int, tuple] | None, cur: dict[int, tuple],
                       gap_hours: float) -> tuple[dict | None, dict]:
    """(market.classify of the pair, or None without a previous snapshot; q25 per item)
    for a snapshot_summary row and the market outlook.

    prev and cur: auction_id -> (item_id, item_key, quantity, unit_price, time_left)."""
    pair = market.classify(prev, cur, gap_hours) if prev is not None else None
    return pair, q25_of((iid, qty, unit) for iid, _key, qty, unit, _tl in cur.values())


_STATIC_TTL = 600  # seconds: item names and recipes barely change between collects
_static: dict = {}


def _names_recipes(db) -> tuple[dict[int, str], list[dict]]:
    """Item names and recipes. On Postgres they're kept in memory for _STATIC_TTL, since
    a warm hosted instance would otherwise re-download ~0.5 MB of them per request."""
    pg = getattr(db, "is_pg", False)
    hit = _static.get(id(db)) if pg else None
    if hit and time.time() - hit[0] < _STATIC_TTL:
        return hit[1], hit[2]
    names = {i: n for i, n in db.execute("SELECT item_id, name FROM items WHERE name IS NOT NULL")}
    recipes = load_recipes(db)
    if pg:
        _static.clear()
        _static[id(db)] = (time.time(), names, recipes)
    return names, recipes


def vendor_prices(db, extra: dict[int, int] | None = None) -> dict[int, int]:
    known = dict(VENDOR_REAGENTS)
    known.update(extra or {})
    rows = db.execute("SELECT item_id, purchase_price FROM items WHERE purchase_price > 0 AND item_id IN (%s)"
                      % ",".join("?" * len(known)), list(known)).fetchall() if known else []
    for iid, p in rows:
        if iid not in (extra or {}):
            known[iid] = p
    return known


AH_CUT = 0.05  # the auction house keeps 5% of every sale


def net(sale: float | None) -> float | None:
    """What the seller actually receives for a sale at this price, after the AH cut."""
    return sale * (1 - AH_CUT) if sale is not None else None


HOUR_MIN = 55 * 60   # an hourly bucket closes once its snapshot gaps add up to this much
LONG_GAP = 45 * 60   # a gap at least this long is a bucket of its own


def hour_buckets(times: list[int]) -> list[list[tuple[int, int]]]:
    """Snapshot pairs grouped into roughly one-hour buckets, oldest first.

    Blizzard's data usually changes once an hour, but sometimes every 10 minutes for a
    while. A gap of LONG_GAP or more is a bucket of its own; runs of shorter gaps are
    merged until they add up to HOUR_MIN. The last bucket can be shorter (still filling).
    Buckets restart after every long gap, so they don't shift as old snapshots age out."""
    out: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for a, b in zip(times, times[1:]):
        if b - a >= LONG_GAP:
            if cur:   # a long gap closes a short run early
                out.append(cur)
                cur = []
            out.append([(a, b)])
            continue
        cur.append((a, b))
        if b - cur[0][0] >= HOUR_MIN:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def window(times: list[int], hours: float | None, at: int | None = None) -> list[tuple[int, int]]:
    """Pairs of consecutive snapshots that both fall in the window ending at the latest
    snapshot; if the last gap alone is longer than the window, that last pair.

    With `at`, the hourly bucket that ends at that snapshot (or the last one ending
    before it; the first bucket if none does)."""
    if len(times) < 2:
        return []
    if at is not None:
        buckets = hour_buckets(times)
        done = [bk for bk in buckets if bk[-1][1] <= at]
        return done[-1] if done else buckets[0]
    cutoff = times[-1] - hours * 3600 if hours else 0
    return [(a, b) for a, b in zip(times, times[1:]) if a >= cutoff] or [(times[-2], times[-1])]


def deltas(times: list[int], hours: float = 24) -> list[list[int]]:
    """[start, end] of every hourly bucket starting in the last `hours`, oldest first
    (the hourly slider). Pass `end` back as `at` to get that bucket."""
    if len(times) < 2:
        return []
    cutoff = times[-1] - hours * 3600
    spans = [[bk[0][0], bk[-1][1]] for bk in hour_buckets(times)]
    return [s for s in spans if s[0] >= cutoff] or spans[-1:]


def window_sales(db, house: int, pairs: list[tuple[int, int]]) -> dict[int, dict[int, int]]:
    sales: dict[int, dict[int, int]] = {}
    for a, b in pairs:
        for iid, prices in pair_sales(db, house, a, b).items():
            d = sales.setdefault(iid, {})
            for p, n in prices.items():
                d[p] = d.get(p, 0) + n
    return sales


MAX_DEPTH = 6  # crafting chains deeper than this are not explored


class Pricer:
    """Prices for one window. A reagent can be bought on the AH (median sale price, or
    the q25 of its listings when it had no sales), bought from a vendor, or crafted
    from its own reagents, priced the same way all the way down. The cheapest path on
    raw cost wins, with no allowance for crafting time; on a tie, buying wins."""

    def __init__(self, db, house: int, end: int, sales: dict[int, dict[int, int]],
                 extra_vendor: dict[int, int] | None = None, recipes: list[dict] | None = None):
        self.names, cached_recipes = _names_recipes(db)
        self.vendor = vendor_prices(db, extra_vendor)
        self.listed = listing_q25(db, house, end)
        self.sales = sales
        self.medians = {iid: weighted_median(d) for iid, d in sales.items()}
        self.recipes = cached_recipes if recipes is None else recipes
        self.by_product: dict[int, list[dict]] = {}
        for r in self.recipes:
            self.by_product.setdefault(r["product"], []).append(r)
        self._memo: dict[int, dict] = {}

    def name(self, iid: int, fallback: str | None = None) -> str:
        return self.names.get(iid) or fallback or f"Item {iid}"

    def market(self, iid: int):
        """(price, source) for buying on the AH, or (None, None)."""
        if self.medians.get(iid):
            return self.medians[iid], "sales"
        if self.listed.get(iid):
            return self.listed[iid], "listings"  # no sales in the window: q25 on sale now
        return None, None

    def acquire(self, iid: int, stack: tuple = ()) -> dict:
        """Cheapest way to get one unit of iid: {"price", "source", "buy", "vendor", "craft"}.

        source is "sales"/"listings" (AH), "vendor", "craft" or None when nothing prices it.
        craft holds the best recipe's breakdown (see _recipe_cost) or None."""
        if iid in self._memo:
            return self._memo[iid]
        buy_price, buy_source = self.market(iid)
        vendor = self.vendor.get(iid)
        craft, cut = None, False
        if iid in stack or len(stack) >= MAX_DEPTH:
            cut = True  # a recipe cycle, or too deep: don't explore crafting here
        else:
            for r in self.by_product.get(iid, []):
                c, c_cut = self._recipe_cost(r, stack + (iid,))
                cut = cut or c_cut
                if c["unit_cost"] is not None and (craft is None or c["unit_cost"] < craft["unit_cost"]):
                    craft = c
                elif craft is None and c["unit_cost"] is None:
                    craft = c  # keep an incomplete recipe so the gap can be shown
        options = []
        if buy_price is not None:
            options.append((buy_price, 0, buy_source))
        if vendor is not None:
            options.append((vendor, 1, "vendor"))
        if craft and craft["unit_cost"] is not None:
            options.append((craft["unit_cost"], 2, "craft"))
        price, _, source = min(options) if options else (None, None, None)
        node = {"price": price, "source": source,
                "buy": {"price": buy_price, "source": buy_source} if buy_price is not None else None,
                "vendor": vendor, "craft": craft}
        if not cut:
            self._memo[iid] = node
        return node

    def _recipe_cost(self, r: dict, stack: tuple = ()) -> tuple[dict, bool]:
        parts, cost, cut, missing = [], 0.0, False, []
        for iid, qty in r["reagents"].items():
            node = self.acquire(iid, stack)
            cut = cut or iid not in self._memo
            if node["price"] is None:
                missing.append(iid)
            else:
                cost += node["price"] * qty
            parts.append({"id": iid, "name": self.name(iid), "qty": qty, **node})
        unit_cost = None if missing else cost / r["yield"]
        return ({"recipe": r["name"], "profession": r["profession"], "yield": r["yield"],
                 "unit_cost": unit_cost, "missing": missing, "reagents": parts}, cut)

    def craft(self, r: dict) -> dict:
        """Cost and profit of one recipe, each reagent at its cheapest path.

        The product is valued at its median sale price, or the q25 of its listings when
        it had no sales in the window (sale_source says which). unit_cost and profit are
        None when some reagent has no price at all (listed in missing)."""
        c, _ = self._recipe_cost(r, (r["product"],))
        unit_cost = c["unit_cost"]
        sold = self.sales.get(r["product"]) or {}
        sale = self.medians.get(r["product"])
        sale_source = "sales" if sale else "listings"
        if not sale:
            sale = self.listed.get(r["product"])
        sale_net = net(sale)
        profit = sale_net - unit_cost if sale_net is not None and unit_cost is not None else None
        return {
            "profession": r["profession"] or "Other", "category": r["category"], "recipe": r["name"],
            "product": r["product"], "name": self.name(r["product"], r["name"]),
            "units": sum(sold.values()), "sale_median": round(sale, 1) if sale is not None else None,
            "sale_net": round(sale_net, 1) if sale_net is not None else None,
            "sale_source": sale_source, "yield": r["yield"],
            "unit_cost": round(unit_cost, 1) if unit_cost is not None else None,
            "profit": round(profit, 1) if profit is not None else None,
            "margin": profit / unit_cost if profit is not None and unit_cost else None,
            "missing": [self.name(i) for i in c["missing"]], "reagents": c["reagents"]}


def shallow(reagents: list[dict]) -> list[dict]:
    """Reagents without their nested craft trees (for the heatmap payload)."""
    out = []
    for p in reagents:
        q = {k: v for k, v in p.items() if k != "craft"}
        cr = p.get("craft")
        q["craft"] = ({"unit_cost": cr["unit_cost"], "recipe": cr["recipe"], "yield": cr["yield"]}
                      if cr else None)
        out.append(q)
    return out


def heatmap(db: sqlite3.Connection, house: int, hours: float | None = 2,
            extra_vendor: dict[int, int] | None = None, at: int | None = None) -> dict:
    """Tiles for every recipe whose product sold in the window, grouped by profession.

    With `at`, the window is the single snapshot pair ending at `at` (hourly view)."""
    times = snapshot_times(db, house)
    recipes = _names_recipes(db)[1]
    pairs = window(times, hours, at)
    out = {"house": house, "hours": hours, "at": at, "recipes": len(recipes), "snapshots": len(times),
           "start": pairs[0][0] if pairs else None, "end": pairs[-1][1] if pairs else None,
           "latest": times[-1] if times else None, "deltas": deltas(times), "ah_cut": AH_CUT,
           "pairs": len(pairs), "tiles": [], "no_sales": 0, "unpriced": 0}
    if not pairs:
        return out
    sales = window_sales(db, house, pairs)
    out["units_sold"] = sum(sum(d.values()) for d in sales.values())
    if not recipes:
        return out
    pricer = Pricer(db, house, pairs[-1][1], sales, extra_vendor, recipes)
    best: dict[tuple[str, int], dict] = {}
    unpriced: dict[tuple[str, int], dict] = {}
    for r in recipes:
        if not sales.get(r["product"]):
            out["no_sales"] += 1
            continue
        tile = pricer.craft(r)
        tile["reagents"] = shallow(tile["reagents"])
        if tile["unit_cost"] is None:
            unpriced[(tile["profession"], r["product"])] = tile
            continue
        k = (tile["profession"], r["product"])
        if k not in best or tile["unit_cost"] < best[k]["unit_cost"]:  # several recipes: cheapest
            best[k] = tile
    out["unpriced"] = sum(1 for k in unpriced if k not in best)
    out["tiles"] = sorted(best.values(), key=lambda t: -t["units"])
    market.enrich_tiles(db, house, out["tiles"])
    return out


def item_detail(db: sqlite3.Connection, house: int, item_id: int, hours: float | None = 2,
                extra_vendor: dict[int, int] | None = None, at: int | None = None) -> dict:
    """Everything the heatmap knows about one item, craftable or not."""
    times = snapshot_times(db, house)
    pairs = window(times, hours, at)
    sales = window_sales(db, house, pairs) if pairs else {}
    end = pairs[-1][1] if pairs else (times[-1] if times else None)
    pricer = Pricer(db, house, end, sales, extra_vendor) if end is not None else None
    sold = sales.get(item_id) or {}
    now = [(unit, qty) for _ts, unit, qty in item_listings(db, house, item_id, end, end)
           if unit and unit > 0] if end is not None else []
    out = {"item": item_id, "house": house, "hours": hours, "at": at, "end": end, "ah_cut": AH_CUT,
           "start": pairs[0][0] if pairs else None,
           "name": pricer.name(item_id) if pricer else None,
           "units_sold": sum(sold.values()),
           "sale_median": weighted_median(sold), "sale_low": min(sold) if sold else None,
           "sale_high": max(sold) if sold else None,
           "vendor_price": pricer.vendor.get(item_id) if pricer else None,
           "listing_q25": pricer.listed.get(item_id) if pricer else None,
           "listings_now": len(now), "units_now": sum(q for _, q in now),
           "min_now": min((u for u, _ in now), default=None),
           "crafts": [], "used_in": []}
    if pricer is None:
        return out
    best = pricer.acquire(item_id)
    out["cheapest"] = {"price": best["price"], "source": best["source"]}
    for r in pricer.recipes:
        if r["product"] == item_id:
            out["crafts"].append(pricer.craft(r))
        elif item_id in r["reagents"]:
            out["used_in"].append({"product": r["product"], "name": pricer.name(r["product"], r["name"]),
                                   "profession": r["profession"], "qty": r["reagents"][item_id]})
    out["crafts"].sort(key=lambda c: (c["unit_cost"] is None, c["unit_cost"] or 0))
    out["used_in"].sort(key=lambda u: u["name"])
    cost = out["crafts"][0]["unit_cost"] if out["crafts"] else None
    out["market"] = market.item_market(db, house, item_id, now, cost, out["sale_median"])
    return out


def item_history(db: sqlite3.Connection, house: int, item_id: int, hours: float = 24) -> dict:
    """One item's prices over the last `hours` (the item panel's chart).

    hours: one entry per hourly bucket (craft.hour_buckets) starting in the window, with
        the units sold in it and their unit-weighted median price, low and high.
    snapshots: one entry per snapshot in the window, with the q25 and lowest buyout of
        the listings on sale and the units listed (q25/min None when nothing was listed).
    Reads only this item's listings, so it stays cheap for any item."""
    hours = min(max(float(hours or 24), 1), 24 * 14)
    times = snapshot_times(db, house)
    out = {"item": item_id, "house": house, "hours_window": hours, "ah_cut": AH_CUT,
           "start": None, "end": times[-1] if times else None, "hours": [], "snapshots": []}
    if not times:
        return out
    spans = [bk for bk in hour_buckets(times) if bk[0][0] >= times[-1] - hours * 3600]
    if not spans and len(times) > 1:
        spans = hour_buckets(times)[-1:]
    start = spans[0][0][0] if spans else times[-1]
    out["start"] = start
    by_ts: dict[int, dict[int, tuple]] = {t: {} for t in times if t >= start}
    for ts, aid, qty, unit, tl in item_auctions(db, house, item_id, start, times[-1]):
        if ts in by_ts:
            by_ts[ts][aid] = (item_id, qty, unit, tl)
    for ts, lots in sorted(by_ts.items()):
        prices: dict[int, int] = {}
        priced = 0
        for _iid, qty, unit, _tl in lots.values():
            if unit and unit > 0:
                prices[unit] = prices.get(unit, 0) + (qty or 1)
                priced += 1
        out["snapshots"].append({"ts": ts, "q25": lower_half_median(prices),
                                 "min": min(prices) if prices else None,
                                 "units": sum(prices.values()), "listings": priced})
    for bk in spans:
        sold: dict[int, int] = {}
        for a, b in bk:
            lots = {t: {aid: (iid, str(iid), qty, unit, tl) for aid, (iid, qty, unit, tl) in by_ts.get(t, {}).items()}
                    for t in (a, b)}
            pair = market.classify(lots[a], lots[b], (b - a) / 3600).get(item_id, {})
            for p, n in pair.get("sales", {}).items():
                sold[p] = sold.get(p, 0) + n
        out["hours"].append({"start": bk[0][0], "end": bk[-1][1], "units_sold": sum(sold.values()),
                             "sale_median": weighted_median(sold),
                             "sale_low": min(sold) if sold else None,
                             "sale_high": max(sold) if sold else None})
    return out


def ladder_cost(listings: list[tuple[int, int]], units: int,
                vendor: float | None = None) -> tuple[float | None, int]:
    """Cost of buying `units` from the cheapest current listings, and how many are listed.

    Listings are (unit_price, quantity); whole stacks must be bought, so the last stack
    may add units beyond what is needed. With a vendor price, listings dearer than the
    vendor are skipped and whatever is still missing comes from the vendor. Without
    one, cost is None when fewer than `units` are on sale."""
    total, got = 0.0, 0
    for price, qty in sorted(listings):
        if got >= units or (vendor is not None and price >= vendor):
            break
        total += price * qty
        got += qty
    available = sum(q for _, q in listings)
    if got < units:
        if vendor is None:
            return None, available
        total += (units - got) * vendor
    return total, available


def plan(db: sqlite3.Connection, house: int, item_id: int, budget: float | None = None,
         hours: float | None = 2, extra_vendor: dict[int, int] | None = None,
         count: int | None = None, at: int | None = None) -> dict:
    """Shopping list for spending up to `budget` copper on crafting item_id, or for
    making at least `count` of it (give one or the other).

    Uses the cheapest recipe for the item and each reagent's cheapest path. Crafted
    reagents are expanded into what to buy for them, with whole crafts at every level
    (a recipe that makes 2 is still crafted a whole number of times). Purchases are
    costed at the same prices as the heatmap: median sale on the AH, or the vendor price.
    Revenue and profit are net of the AH cut on the sale."""
    times = snapshot_times(db, house)
    pairs = window(times, hours, at)
    out = {"item": item_id, "budget": budget, "count": count, "mode": "count" if count else "gold",
           "ah_cut": AH_CUT, "crafts": 0, "error": None}
    if not budget and not count:
        out["error"] = "Give a gold budget or a number of items."
        return out
    if not pairs:
        out["error"] = "Not enough snapshots yet."
        return out
    end = pairs[-1][1]
    pricer = Pricer(db, house, end, window_sales(db, house, pairs), extra_vendor)
    options = [pricer.craft(r) for r in pricer.by_product.get(item_id, [])]
    if not options:
        out["error"] = "No profession recipe makes this item."
        return out
    complete = [c for c in options if c["unit_cost"] is not None]
    if not complete:
        out["error"] = "Can't price the recipe: no price for " + ", ".join(options[0]["missing"]) + "."
        return out
    options = complete
    best = min(options, key=lambda c: c["unit_cost"])
    out.update({"name": best["name"], "recipe": best["recipe"], "profession": best["profession"],
                "yield": best["yield"], "sale_median": best["sale_median"], "sale_net": best["sale_net"],
                "sale_source": best["sale_source"]})

    def expand(reagents: list[dict], crafts: int, buys: dict, steps: dict) -> None:
        for r in reagents:
            need = r["qty"] * crafts
            if r["source"] == "craft" and r.get("craft"):
                n = math.ceil(need / r["craft"]["yield"])
                s = steps.setdefault(r["id"], {"id": r["id"], "name": r["name"], "crafts": 0,
                                               "yield": r["craft"]["yield"], "recipe": r["craft"]["recipe"]})
                s["crafts"] += n
                expand(r["craft"]["reagents"], n, buys, steps)
            else:
                b = buys.setdefault(r["id"], {"id": r["id"], "name": r["name"], "units": 0,
                                              "price": r["price"], "source": r["source"]})
                b["units"] += need

    def build(n: int):
        buys, steps = {}, {}
        expand(best["reagents"], n, buys, steps)
        return buys, steps, sum(b["units"] * b["price"] for b in buys.values())

    if count:
        n = math.ceil(count / best["yield"])  # whole crafts, enough to make `count`
    else:
        # Largest whole number of crafts that fits the budget (cost grows with n).
        lo, hi = 0, int(budget // max(best["unit_cost"] * best["yield"], 1)) + 2
        while build(hi)[2] <= budget and hi < 10**7:
            hi *= 2
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if build(mid)[2] <= budget:
                lo = mid
            else:
                hi = mid - 1
        n = lo
    buys, steps, spend = build(n)
    one = build(1)[2]
    out["crafts"] = n
    out["one_craft_cost"] = round(one, 1)
    made = n * best["yield"]
    out["made"] = made
    out["spend"] = round(spend, 1)
    out["leftover"] = round(budget - spend, 1) if budget else None
    revenue = made * net(best["sale_median"]) if best["sale_median"] is not None else None
    out["revenue"] = round(revenue, 1) if revenue is not None else None
    out["profit"] = round(revenue - spend, 1) if revenue is not None else None
    # Compare each AH purchase with what is listed right now.
    ladder_total = 0.0
    for b in buys.values():
        b["cost"] = round(b["units"] * b["price"], 1)
        if b["source"] in ("sales", "listings"):
            listed = [(u, q) for _ts, u, q in item_listings(db, house, b["id"], end, end) if u and u > 0]
            vendor = pricer.vendor.get(b["id"])
            cost, available = ladder_cost(listed, b["units"], vendor)
            b["vendor"] = vendor
            b["available"] = available
            b["ladder_cost"] = round(cost, 1) if cost is not None else None
            b["warn"] = cost is None or cost > b["cost"] * 1.1
            ladder_total += cost if cost is not None else b["cost"]
        else:
            ladder_total += b["cost"]
    out["buys"] = sorted(buys.values(), key=lambda b: -b["cost"])
    out["steps"] = list(steps.values())
    out["ladder_spend"] = round(ladder_total, 1)
    out["ladder_profit"] = round(revenue - ladder_total, 1) if revenue is not None else None
    product_now = [(u, q) for _ts, u, q in item_listings(db, house, item_id, end, end) if u and u > 0]
    out["market"] = market.plan_advice(db, house, item_id, made, product_now)
    return out
