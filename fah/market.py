"""Market outlook: will a crafted item actually sell, how fast, and how many to list.

The heatmap's sales come from listings that vanished between two snapshots. Two kinds
of vanishing are not sales, and both are common in undercut wars:

* passed over: buyers take the cheapest lots first, so a lot that vanished while an
  identical cheaper lot (same item variant, same stack size) stayed listed was
  cancelled, not bought.
* relists: a passed-over lot (or a whole group that vanished) with a new identical lot
  at or below its price in the same snapshot pair was cancelled and posted again. The
  new lot then isn't counted as fresh supply.

A vanished lot at the bottom of its group, while the group is still listed, counts as
sold even when a cheaper lot appeared: that is usually a competitor's undercut.

`classify` sorts every lot of a snapshot pair into sold / relisted / cancelled /
expired / newly posted, per item, and measures where each lot sat relative to the
cheapest price (its "position"). `update` folds those counts into one small row per
item (`market_state`) as decayed running sums, at collect time, while both snapshots
are already in memory: nothing is read back, so it costs no database egress. Web
requests read only the rows of the items they show (`outlook`).

Decayed sums without reading back: every count is stored multiplied by
exp((t - EPOCH) / TAU), so adding a new pair is a plain `+` in SQL. Dividing by the same
factor at read time gives sums where a pair from TAU hours ago counts e^-1 as much as
one from now. Floats hold that factor until about 2032 for the 14-day profile, far
longer for the item sums.
"""

from __future__ import annotations

import math
import time

MIN_HOURS_LEFT = {"SHORT": 0.0, "MEDIUM": 0.5, "LONG": 2.0, "VERY_LONG": 12.0}
EPOCH = 1796083200          # 2026-12-01 00:00 UTC
TAU = 72 * 3600             # item stats: a pair 3 days old counts e^-1 as much
TAU_PROFILE = 14 * 86400    # hour-of-day profile: 2-week memory
POS_EDGES = (1.01, 1.05, 1.15)  # position buckets: at floor (<=1%), <=5%, <=15%, above
POS_LABELS = ("at the lowest price", "within 5%", "5-15% above", "more than 15% above")
RELIST_FLOOR = 0.5          # a new lot under half the old price is not taken as its relist
MAX_GAP_HOURS = 6.0         # pairs further apart than this say nothing reliable
AH_CUT = 0.05

STATE_COLS = (
    "house_id", "item_id", "first_ts", "last_ts", "cur_ts",
    "w_sold", "w_events", "w_relisted", "w_cancelled", "w_expired", "w_posted", "w_posted_below",
    "w_floor_hours", "w_drops", "w_drift", "w_units_hours",
    "w_off0", "w_off1", "w_off2", "w_off3", "w_sold0", "w_sold1", "w_sold2", "w_sold3",
    "events_total", "floor", "q25", "units", "listings", "at_floor")
SUM_COLS = tuple(c for c in STATE_COLS if c.startswith("w_")) + ("events_total",)
CUR_COLS = ("cur_ts", "floor", "q25", "units", "listings", "at_floor")

SCHEMA = """
-- One row per item: decayed running sums of what happened to its listings
-- (fah/market.py), updated at collect time. Columns w_* are weighted sums.
CREATE TABLE IF NOT EXISTS market_state (
    house_id INTEGER, item_id INTEGER, first_ts INTEGER, last_ts INTEGER, cur_ts INTEGER,
    w_sold REAL, w_events REAL, w_relisted REAL, w_cancelled REAL, w_expired REAL,
    w_posted REAL, w_posted_below REAL, w_floor_hours REAL, w_drops REAL, w_drift REAL,
    w_units_hours REAL, w_off0 REAL, w_off1 REAL, w_off2 REAL, w_off3 REAL,
    w_sold0 REAL, w_sold1 REAL, w_sold2 REAL, w_sold3 REAL, events_total INTEGER,
    floor INTEGER, q25 REAL, units INTEGER, listings INTEGER, at_floor INTEGER,
    PRIMARY KEY (house_id, item_id)
);
-- Per house: observed hours (same weighting as market_state) and the hour-of-day
-- profile of sale events (hour 0-23 UTC, 14-day weighting; hour -1 = the clock).
CREATE TABLE IF NOT EXISTS market_hours (
    house_id INTEGER, hour INTEGER, w_hours REAL, w_events REAL, hours REAL,
    first_ts INTEGER, last_ts INTEGER,
    PRIMARY KEY (house_id, hour)
)
"""
SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS market_state (
    house_id INTEGER, item_id INTEGER, first_ts BIGINT, last_ts BIGINT, cur_ts BIGINT,
    w_sold DOUBLE PRECISION, w_events DOUBLE PRECISION, w_relisted DOUBLE PRECISION,
    w_cancelled DOUBLE PRECISION, w_expired DOUBLE PRECISION, w_posted DOUBLE PRECISION,
    w_posted_below DOUBLE PRECISION, w_floor_hours DOUBLE PRECISION, w_drops DOUBLE PRECISION,
    w_drift DOUBLE PRECISION, w_units_hours DOUBLE PRECISION,
    w_off0 DOUBLE PRECISION, w_off1 DOUBLE PRECISION, w_off2 DOUBLE PRECISION, w_off3 DOUBLE PRECISION,
    w_sold0 DOUBLE PRECISION, w_sold1 DOUBLE PRECISION, w_sold2 DOUBLE PRECISION, w_sold3 DOUBLE PRECISION,
    events_total BIGINT, floor BIGINT, q25 DOUBLE PRECISION, units BIGINT, listings INTEGER, at_floor BIGINT,
    PRIMARY KEY (house_id, item_id)
);
CREATE TABLE IF NOT EXISTS market_hours (
    house_id INTEGER, hour INTEGER, w_hours DOUBLE PRECISION, w_events DOUBLE PRECISION,
    hours DOUBLE PRECISION, first_ts BIGINT, last_ts BIGINT,
    PRIMARY KEY (house_id, hour)
)
"""


def ensure_schema(db, pg: bool = False) -> None:
    if pg:
        if db.execute("SELECT to_regclass('market_state')").fetchone()[0] is None:
            db.executescript(SCHEMA_PG)
    else:
        db.executescript(SCHEMA)


def weight(ts: float, tau: float = TAU) -> float:
    return math.exp((ts - EPOCH) / tau)


def bucket(unit: float, floor: float | None) -> int:
    if not floor:
        return 0
    r = unit / floor
    for i, edge in enumerate(POS_EDGES):
        if r <= edge:
            return i
    return len(POS_EDGES)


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


def _new_item():
    return {"sales": {}, "events": 0, "sold": 0, "relisted": 0, "cancelled": 0, "expired": 0,
            "posted": 0, "posted_below": 0, "off": [0.0] * 4, "sold_pos": [0] * 4,
            "floor0": None, "floor1": None, "units1": 0, "listings1": 0, "at_floor1": 0, "q25": None}


def classify(prev: dict[int, tuple], cur: dict[int, tuple], gap_hours: float) -> dict[int, dict]:
    """What happened to every item's lots between two snapshots.

    prev and cur map auction_id -> (item_id, item_key, quantity, unit_price, time_left).
    Returns {item_id: {...}} with
      sales {unit_price: units} and events (lots bought, wholly or partly): real sales;
      relisted / cancelled / expired: units that vanished without selling;
      posted: units in new lots that are not relists; posted_below: those priced at or
        under the item's previous lowest price (fresh competition);
      off[b] / sold_pos[b]: unit-hours on sale and units sold, by position b against the
        previous lowest price (see POS_EDGES), for the time-to-sell model;
      floor0 / floor1: lowest unit price before and after; units1, listings1, at_floor1
        (units within 1% of floor1), q25 (median of the cheaper half): the item now.
    """
    out: dict[int, dict] = {}
    floor0: dict[int, int] = {}
    for iid, _k, _q, unit, _t in prev.values():
        if unit and unit > 0 and (iid not in floor0 or unit < floor0[iid]):
            floor0[iid] = unit
    # current state per item, and new lots by (key, qty)
    new_lots: dict[tuple, list] = {}
    cur_prices: dict[int, dict[int, int]] = {}
    for aid, (iid, key, qty, unit, _tl) in cur.items():
        if not unit or unit <= 0:
            continue
        d = out.setdefault(iid, _new_item())
        d["units1"] += qty
        d["listings1"] += 1
        g = cur_prices.setdefault(iid, {})
        g[unit] = g.get(unit, 0) + qty
        if aid not in prev:
            new_lots.setdefault((iid, key, qty), []).append(unit)
    for iid, g in cur_prices.items():
        d = out[iid]
        d["floor1"] = min(g)
        d["at_floor1"] = sum(n for p, n in g.items() if p <= d["floor1"] * POS_EDGES[0])
        d["q25"] = lower_half_median(g)
    # cheapest surviving lot per (key, qty): anything dearer that vanished was passed over
    cheapest_survivor: dict[tuple, int] = {}
    vanished = []
    for aid, (iid, key, qty, unit, tl) in prev.items():
        if not unit or unit <= 0:
            continue
        d = out.setdefault(iid, _new_item())
        d["floor0"] = floor0.get(iid)
        b = bucket(unit, floor0.get(iid))
        d["off"][b] += qty * gap_hours
        now = cur.get(aid)
        if now is None:
            vanished.append((unit, aid, iid, key, qty, tl, b))
            continue
        k = (iid, key, qty)
        if k not in cheapest_survivor or unit < cheapest_survivor[k]:
            cheapest_survivor[k] = unit
        left = now[2]
        if left < qty:  # part of a stack bought: always a real sale
            n = qty - left
            d["sales"][unit] = d["sales"].get(unit, 0) + n
            d["sold"] += n
            d["events"] += 1
            d["sold_pos"][b] += n
    # Buyers take the cheapest identical lot first. So a vanished lot with a cheaper
    # identical lot still listed was cancelled ("passed over"); a vanished lot at the
    # bottom of its group is a sale. Relists are looked for among the passed-over lots,
    # and among groups that vanished entirely (a seller reposting all their stock);
    # never among bottom lots while their group is still listed, where a new cheaper
    # lot is far more often a competitor's undercut than the same seller's repost.
    survivors = {k for k in cheapest_survivor}
    for lots in new_lots.values():
        lots.sort()

    def try_relist(iid, key, qty, unit) -> bool:
        lots = new_lots.get((iid, key, qty))
        if lots:
            j = _dearest_at_most(lots, unit)
            if j is not None and lots[j] >= unit * RELIST_FLOOR:
                lots.pop(j)
                return True
        return False

    passed = [v for v in vanished if (v[2], v[3], v[4]) in survivors and cheapest_survivor[(v[2], v[3], v[4])] < v[0]]
    passed_ids = {v[1] for v in passed}
    rest = [v for v in vanished if v[1] not in passed_ids]
    for unit, aid, iid, key, qty, tl, b in sorted(passed, reverse=True):
        d = out[iid]
        if try_relist(iid, key, qty, unit):
            d["relisted"] += qty
        else:
            d["cancelled"] += qty
    for unit, aid, iid, key, qty, tl, b in sorted(rest, reverse=True):
        d = out[iid]
        if (iid, key, qty) not in survivors and try_relist(iid, key, qty, unit):
            d["relisted"] += qty
            continue
        if MIN_HOURS_LEFT.get(tl, 0.0) < gap_hours:
            d["expired"] += qty
            continue
        d["sales"][unit] = d["sales"].get(unit, 0) + qty
        d["sold"] += qty
        d["events"] += 1
        d["sold_pos"][b] += qty
    for (iid, _key, qty), lots in new_lots.items():  # what's left is fresh supply
        d = out[iid]
        f0 = floor0.get(iid)
        for unit in lots:
            d["posted"] += qty
            if f0 is None or unit <= f0:
                d["posted_below"] += qty
    for iid, d in out.items():
        d["floor0"] = floor0.get(iid)
    return out


def _dearest_at_most(sorted_prices: list[int], limit: int) -> int | None:
    lo, hi = 0, len(sorted_prices)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_prices[mid] <= limit:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1 if lo else None


def sales_only(classified: dict[int, dict]) -> dict[int, dict[int, int]]:
    """{item_id: {unit_price: units}} of real sales (what the heatmap uses)."""
    return {iid: d["sales"] for iid, d in classified.items() if d["sales"]}


# --- writing ------------------------------------------------------------------------
_CHUNK = 400


def _upsert(db, table: str, cols: tuple, pk: tuple, rows: list[tuple], add: tuple, latest: tuple,
            least: tuple = (), greatest: tuple = ()) -> None:
    """Multi-row INSERT ... ON CONFLICT DO UPDATE that adds `add` columns, keeps the
    newest `latest` columns (by cur_ts or last_ts) and min/max for least/greatest.
    Works on SQLite (3.24+) and Postgres alike."""
    if not rows:
        return
    sets = [f"{c} = {table}.{c} + excluded.{c}" for c in add]
    newer = f"excluded.{latest[0]} >= {table}.{latest[0]}" if latest else None
    sets += [f"{c} = CASE WHEN {newer} THEN excluded.{c} ELSE {table}.{c} END" for c in latest[1:]]
    if latest:
        sets.append(f"{latest[0]} = CASE WHEN {newer} THEN excluded.{latest[0]} ELSE {table}.{latest[0]} END")
    sets += [f"{c} = CASE WHEN excluded.{c} < {table}.{c} THEN excluded.{c} ELSE {table}.{c} END" for c in least]
    sets += [f"{c} = CASE WHEN excluded.{c} > {table}.{c} THEN excluded.{c} ELSE {table}.{c} END" for c in greatest]
    row = "(" + ",".join("?" * len(cols)) + ")"
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i:i + _CHUNK]
        db.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES {','.join([row] * len(chunk))} "
                   f"ON CONFLICT ({','.join(pk)}) DO UPDATE SET {', '.join(sets)}",
                   [v for r in chunk for v in r])


def update(db, house: int, ts0: int, ts1: int, classified: dict[int, dict]) -> int:
    """Fold one snapshot pair into market_state and market_hours. Returns items written.
    Order doesn't matter (sums commute; current values keep the newest), so a backfill
    of older pairs can run after live updates."""
    return update_many(db, house, [(ts0, ts1, classified)])


def update_many(db, house: int, pairs: list[tuple[int, int, dict[int, dict]]]) -> int:
    """Fold several snapshot pairs in with one upsert per item, so a backfilled day
    rewrites each row once instead of once per pair (fewer dead rows on Postgres)."""
    acc: dict[int, dict] = {}
    hours: dict[int, list] = {}
    for ts0, ts1, classified in pairs:
        gap = (ts1 - ts0) / 3600
        if gap <= 0 or gap > MAX_GAP_HOURS:
            continue
        w = weight(ts1)
        for iid, d in classified.items():
            f0, f1 = d["floor0"], d["floor1"]
            both = bool(f0 and f1)
            v = {"w_sold": w * d["sold"], "w_events": w * d["events"], "w_relisted": w * d["relisted"],
                 "w_cancelled": w * d["cancelled"], "w_expired": w * d["expired"], "w_posted": w * d["posted"],
                 "w_posted_below": w * d["posted_below"], "w_floor_hours": w * gap if both else 0.0,
                 "w_drops": w * (1 if both and f1 < f0 else 0), "w_drift": w * (math.log(f1 / f0) if both else 0.0),
                 "w_units_hours": w * d["units1"] * gap, "events_total": d["events"]}
            for b in range(4):
                v[f"w_off{b}"] = w * d["off"][b]
                v[f"w_sold{b}"] = w * d["sold_pos"][b]
            cur = {"cur_ts": ts1, "floor": f1, "q25": d["q25"], "units": d["units1"],
                   "listings": d["listings1"], "at_floor": d["at_floor1"]}
            a = acc.get(iid)
            if a is None:
                acc[iid] = {**v, **cur, "first_ts": ts1, "last_ts": ts1}
                continue
            for k, x in v.items():
                a[k] += x
            if ts1 >= a["cur_ts"]:
                a.update(cur)
            a["first_ts"] = min(a["first_ts"], ts1)
            a["last_ts"] = max(a["last_ts"], ts1)
        events = sum(d["events"] for d in classified.values())
        hour = int(((ts0 + ts1) / 2) // 3600 % 24)
        wp = weight(ts1, TAU_PROFILE)
        for h, wh, we in ((-1, w * gap, w * events), (hour, wp * gap, wp * events)):
            r = hours.setdefault(h, [0.0, 0.0, 0.0, ts0, ts1])
            r[0] += wh
            r[1] += we
            r[2] += gap
            r[3] = min(r[3], ts0)
            r[4] = max(r[4], ts1)
    rows = [tuple({**a, "house_id": house, "item_id": iid}[c] for c in STATE_COLS) for iid, a in acc.items()]
    _upsert(db, "market_state", STATE_COLS, ("house_id", "item_id"), rows,
            add=tuple(c for c in SUM_COLS), latest=CUR_COLS, least=("first_ts",), greatest=("last_ts",))
    if hours:
        hcols = ("house_id", "hour", "w_hours", "w_events", "hours", "first_ts", "last_ts")
        _upsert(db, "market_hours", hcols, ("house_id", "hour"),
                [(house, h, *r) for h, r in sorted(hours.items())],
                add=("w_hours", "w_events", "hours"), latest=(), least=("first_ts",), greatest=("last_ts",))
    return len(rows)


def record_pair(db, house: int, ts0: int, prev: dict[int, tuple], ts1: int, cur: dict[int, tuple]) -> dict | None:
    """Classify a pair and fold it in; returns the classification (None if too far apart)."""
    gap = (ts1 - ts0) / 3600
    if gap <= 0 or gap > MAX_GAP_HOURS:
        return None
    c = classify(prev, cur, gap)
    update(db, house, ts0, ts1, c)
    return c


def from_store_format(snap: dict[int, tuple]) -> dict[int, tuple]:
    """Store.previous_snapshot's {aid: (key, qty, time_left, item_id, unit)} -> classify's."""
    return {aid: (iid, key, qty, unit, tl) for aid, (key, qty, tl, iid, unit) in snap.items()}


def backfill_day(db, house: int, before: int, done_through: int = 0) -> tuple[int, int]:
    """Replay one archived UTC day of snapshot pairs older than `before` and newer than
    `done_through`, oldest day first. Returns (pairs added, last ts1 processed, or 0
    when nothing is left). Reads one archived day (about 12 MB on house 110)."""
    from .store import _blob, _bytes, _unpack_archive, _unpack_block
    row = db.execute("SELECT MIN(base_ts) FROM archive WHERE house_id=? AND ts>? AND ts<=?",
                     (house, done_through, before)).fetchone()
    if not row or row[0] is None:
        return 0, 0
    base = row[0]
    state: dict[int, tuple] = {}
    prev_ts, prev, last = None, None, 0
    batch = []
    for ts, kind, blob in db.execute(f"SELECT ts, kind, {_blob(db, 'data')} FROM archive WHERE house_id=? "
                                     "AND base_ts=? ORDER BY ts", (house, base)).fetchall():
        obj = _unpack_archive(_bytes(blob))
        if kind == "full":
            state = {r[1]: (r[0], r[2], r[3], r[4], r[5]) for r in _unpack_block(obj)}
        else:
            aid = 0
            for d in obj["del"]:
                aid += d
                state.pop(aid, None)
            state.update({r[1]: (r[0], r[2], r[3], r[4], r[5]) for r in _unpack_block(obj["put"])})
        if ts > before:
            break
        if prev is not None and ts > done_through:
            gap = (ts - prev_ts) / 3600
            if 0 < gap <= MAX_GAP_HOURS:
                batch.append((prev_ts, ts, classify(prev, state, gap)))
        last = max(last, ts)
        prev_ts, prev = ts, dict(state)
    update_many(db, house, batch)
    db.commit()
    return len(batch), last


# --- reading ------------------------------------------------------------------------
def _clock(db, house: int) -> dict | None:
    try:
        rows = {h: (wh, we, hrs, f, l) for h, wh, we, hrs, f, l in db.execute(
            "SELECT hour, w_hours, w_events, hours, first_ts, last_ts FROM market_hours WHERE house_id=?",
            (house,))}
    except Exception:  # an older database the collector hasn't opened since this was added
        return None
    if -1 not in rows:
        return None
    wh, _we, hrs, first, last = rows[-1]
    return {"w_hours": wh, "hours": hrs, "first": first, "last": last,
            "profile": {h: (v[0], v[1]) for h, v in rows.items() if h >= 0}}


def hour_profile(db, house: int) -> dict:
    """Sale events per hour by hour of day (UTC), house-wide, with how many days back it
    reaches. busiest: UTC hours whose rate is in the top quarter."""
    c = _clock(db, house)
    if not c:
        return {"days": 0, "hours": []}
    rates = []
    for h in range(24):
        wh, we = c["profile"].get(h, (0.0, 0.0))
        rates.append(we / wh if wh else None)
    known = [r for r in rates if r is not None]
    mean = sum(known) / len(known) if known else 0
    return {"days": round(c["hours"] / 24, 1), "first": c["first"], "last": c["last"],
            "hours": [{"utc_hour": h, "events_per_hour": round(r, 1) if r is not None else None,
                       "vs_average": round(r / mean, 2) if r is not None and mean else None}
                      for h, r in enumerate(rates)]}


_looks: dict = {}  # (house, clock last ts, now) -> {item_id: outlook}; rows only change per collect


def outlook(db, house: int, item_ids: list[int] | None = None, now: int | None = None) -> dict[int, dict]:
    """Per item: real sales rate, relist share, competition, undercut speed, price drift,
    sell-through hazards by position, and how sure we are. Reads only market_state rows
    for these items (all items when None), sums already scaled to today and sent as
    4-byte floats, and keeps them in memory until the next collect changes them."""
    c = _clock(db, house)
    if not c or not c["w_hours"]:
        return {}
    W = weight(now or c["last"])
    key = (house, c["last"], c["w_hours"], now)
    if key not in _looks:
        _looks.clear()
        _looks[key] = {}
    cache = _looks[key]
    wcols = [x for x in STATE_COLS if x.startswith("w_")]
    sel = ", ".join(f"CAST({x} / ? AS REAL)" if x.startswith("w_") else x for x in STATE_COLS)
    names = list(STATE_COLS)
    if item_ids is None:
        rows = db.execute(f"SELECT {sel} FROM market_state WHERE house_id=?", [W] * len(wcols) + [house]).fetchall()
    else:
        ids = sorted({int(i) for i in item_ids} - set(cache))
        rows = []
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows += db.execute(f"SELECT {sel} FROM market_state WHERE house_id=? AND item_id IN "
                               f"({','.join('?' * len(part))})", [W] * len(wcols) + [house, *part]).fetchall()
    H = c["w_hours"] / W  # hours of history, as weighted (at most about TAU)
    eff_hours = H
    for r in rows:
        s = dict(zip(names, r))
        cache[s["item_id"]] = _one(s, H, eff_hours)
    if item_ids is None:
        return dict(cache)
    return {i: cache[i] for i in {int(x) for x in item_ids} if i in cache}


def _one(s: dict, H: float, eff_hours: float) -> dict:
    """One item's outlook from its market_state row, sums scaled to now (H: weighted hours)."""
    sold_rate = s["w_sold"] / H            # units per hour
    event_rate = s["w_events"] / H         # buyers per hour
    gone = s["w_sold"] + s["w_relisted"] + s["w_cancelled"]
    fh = s["w_floor_hours"]
    off = [s[f"w_off{b}"] for b in range(4)]
    sp = [s[f"w_sold{b}"] for b in range(4)]
    tot_off, tot_sold = sum(off), sum(sp)
    base = tot_sold / tot_off if tot_off else 0.0
    k = 6.0  # prior worth 6 unit-hours at the item's overall rate
    hazard = [(sp[b] + k * base) / (off[b] + k) for b in range(4)]
    n_eff = s["w_events"]
    # Much fresh posting is the same stock coming back: lots that expired (short
    # auctions) or were cancelled and posted again at a new price. Only the posting
    # beyond those withdrawals adds to the queue in front of a new listing.
    posted = s["w_posted"]
    net = max(0.0, posted - s["w_cancelled"] - s["w_expired"]) / posted if posted else 0.0
    o = {
        "item": s["item_id"], "hours": round(eff_hours, 1),
        "sold_per_hour": sold_rate, "sold_per_day": round(sold_rate * 24, 1),
        "buyers_per_day": round(event_rate * 24, 1),
        "units_per_buyer": (s["w_sold"] / s["w_events"]) if s["w_events"] else 1.0,
        "relist_share": round(s["w_relisted"] / (s["w_relisted"] + s["w_sold"]), 2)
        if (s["w_relisted"] + s["w_sold"]) else None,
        "cancel_share": round((s["w_relisted"] + s["w_cancelled"]) / gone, 2) if gone else None,
        "posted_per_day": round(s["w_posted"] / H * 24, 1),
        "undercut_per_day": round(s["w_posted_below"] / H * 24 * net, 1),
        "undercut_rate": s["w_posted_below"] / H * net,
        "floor_drops_per_day": round(s["w_drops"] / fh * 24, 1) if fh else None,
        "drift_per_hour": (s["w_drift"] / fh) if fh else 0.0,
        "avg_units": round(s["w_units_hours"] / H, 1),
        "hazard": hazard, "events": round(n_eff, 1), "events_total": s["events_total"],
        "confidence": "high" if n_eff >= 20 else "medium" if n_eff >= 5 else "low",
        "floor": s["floor"], "q25": s["q25"], "units": s["units"], "listings": s["listings"],
        "at_floor": s["at_floor"], "as_of": s["cur_ts"],
    }
    o["days_of_supply"] = round(o["units"] / (sold_rate * 24), 1) if sold_rate > 0 and o["units"] else None
    o["flood"] = bool(o["units"] >= 3 and o["avg_units"] and o["units"] > 2 * o["avg_units"])
    return o


# --- decisions ------------------------------------------------------------------------
def _poisson_sf(k: int, mu: float) -> float:
    """P(N >= k) for N ~ Poisson(mu)."""
    if k <= 0:
        return 1.0
    if mu <= 0:
        return 0.0
    term = math.exp(-mu)
    cdf = term
    for i in range(1, k):
        term *= mu / i
        cdf += term
    return max(0.0, 1.0 - cdf)


def listing_advice(o: dict, price: float, ahead: int, horizon: float = 24.0, sure: float = 0.8) -> dict:
    """How a listing at `price` with `ahead` units already listed at or below it is likely to do.

    Buyers arrive as a Poisson stream (o's buyers per hour) and each takes about
    units_per_buyer units, cheapest first. Over the horizon, fresh undercutting lots
    (o's undercut rate) also land in front of you: half the horizon's worth on average.
    Returns the chance at least one of yours sells, the units likely to sell, and the
    largest quantity that all sells with probability `sure`."""
    mu = o["buyers_per_day"] / 24 * horizon
    per = max(o["units_per_buyer"], 1.0)
    # listing above the floor: buyers reach you only after the cheaper lots, at the
    # sell rate measured for that position
    b = bucket(price, o["floor"]) if o["floor"] else 0
    front = o["hazard"][0] or 0.0
    if b and front > 0:
        mu *= min(1.0, o["hazard"][b] / front)
    queue = ahead + o["undercut_rate"] * horizon / 2

    def p_sells(n: int) -> float:  # all of n units sell
        return _poisson_sf(math.ceil((queue + n) / per), mu)

    safe = 0
    while safe < 500 and p_sells(safe + 1) >= sure:
        safe += 1
    expected = max(0.0, mu * per - queue)
    return {"price": price, "ahead": ahead, "queue": round(queue, 1), "horizon": horizon,
            "p_one": round(p_sells(1), 2), "expected_units": round(expected, 1), "safe_qty": safe,
            "sure": sure}


def realised_price(o: dict, horizon: float = 24.0) -> float | None:
    """The lowest price now, carried forward by the item's downward drift over half the
    horizon (rises are not assumed)."""
    if not o.get("floor"):
        return None
    drift = min(0.0, o.get("drift_per_hour") or 0.0)
    return o["floor"] * math.exp(drift * horizon / 2)


def risk_adjusted(o: dict, unit_cost: float | None, horizon: float = 24.0) -> dict:
    """Undercut by a copper and post one: chance it sells within the horizon, the price
    it likely gets, and profit weighted by that chance (an unsold unit counts as no
    revenue within the horizon, so this is cautious)."""
    price = realised_price(o, horizon)
    if price is None or unit_cost is None:
        return {"p24": None, "price": price, "risk_profit": None, "safe_qty": 0}
    adv = listing_advice(o, max(1, (o["floor"] or 1) - 1), 0, horizon)
    p = adv["p_one"]
    return {"p24": p, "price": round(price, 1),
            "risk_profit": round(p * (1 - AH_CUT) * price - unit_cost, 1),
            "safe_qty": adv["safe_qty"]}


def now_ts() -> int:
    return int(time.time())


# --- what the web app shows ---------------------------------------------------------
def _ahead(listings: list[tuple[int, int]], price: float) -> int:
    """Units listed at or below `price` (buyers reach them first)."""
    return sum(q for u, q in listings if u <= price)


def item_market(db, house: int, item_id: int, listings: list[tuple[int, int]],
                unit_cost: float | None = None, sale_median: float | None = None,
                horizon: float = 24.0) -> dict | None:
    """The item panel's market outlook: the item's sales rate with relists removed,
    competition, undercut speed, drift, confidence, and listing advice at three prices
    (a copper under the lowest, the q25, the median sale). listings: [(unit_price,
    quantity)] on sale now."""
    o = outlook(db, house, [item_id]).get(item_id)
    if o is None:
        return None
    o = {k: v for k, v in o.items()}
    floor = min((u for u, _ in listings), default=o["floor"])
    if floor:
        o["floor"] = floor
    prices = []
    if floor:
        prices.append(("undercut", max(1, floor - 1), "1c under the lowest"))
    if o.get("q25") and floor and o["q25"] > floor * POS_EDGES[0]:
        prices.append(("q25", o["q25"], "the q25 of listings"))
    if sale_median and (not floor or sale_median > floor * POS_EDGES[0]):
        prices.append(("median", sale_median, "the median sale"))
    o["advice"] = []
    for kind, p, label in prices:
        a = listing_advice(o, p, 0 if kind == "undercut" else _ahead(listings, p), horizon)
        a.update(kind=kind, label=label)
        o["advice"].append(a)
    o["risk"] = risk_adjusted(o, unit_cost, horizon) if unit_cost is not None else None
    o["hazard_by_position"] = [{"position": POS_LABELS[b], "p24": round(1 - math.exp(-h * horizon), 2)}
                               for b, h in enumerate(o.pop("hazard"))]
    o["profile"] = hour_profile(db, house)
    o["horizon"] = horizon
    return o


def enrich_tiles(db, house: int, tiles: list[dict], horizon: float = 24.0) -> None:
    """Add each heatmap tile's market fields (risk-adjusted profit, chance to sell in
    24h, how many to list, confidence, relist share, flood). One read of market_state
    for the products shown."""
    if not tiles:
        return
    looks = outlook(db, house, [t["product"] for t in tiles])
    for t in tiles:
        o = looks.get(t["product"])
        if o is None:
            t["market"] = None
            continue
        r = risk_adjusted(o, t.get("unit_cost"), horizon)
        t["market"] = {"conf": o["confidence"], "events": o["events"], "p24": r["p24"],
                       "risk_profit": r["risk_profit"], "price": r["price"], "safe_qty": r["safe_qty"],
                       "sold_day": o["sold_per_day"], "relist": o["relist_share"], "flood": o["flood"],
                       "units": o["units"], "drops_day": o["floor_drops_per_day"]}
        cost = t.get("unit_cost")
        t["market"]["risk_margin"] = (r["risk_profit"] / cost) if r["risk_profit"] is not None and cost else None


def plan_advice(db, house: int, item_id: int, made: float, listings: list[tuple[int, int]],
                horizon: float = 24.0) -> dict | None:
    """For a planned batch: how many of the `made` units are likely to sell within the
    horizon if posted a copper under the lowest price, and the safe quantity."""
    o = outlook(db, house, [item_id]).get(item_id)
    if o is None:
        return None
    o = dict(o)
    floor = min((u for u, _ in listings), default=o["floor"])
    if floor:
        o["floor"] = floor
    a = listing_advice(o, max(1, (floor or 1) - 1), 0, horizon)
    return {"safe_qty": a["safe_qty"], "expected_units": a["expected_units"], "p_one": a["p_one"],
            "horizon": horizon, "confidence": o["confidence"], "made": made,
            "too_many": made > max(a["safe_qty"], 0), "sold_day": o["sold_per_day"],
            "units_listed": o["units"], "relist_share": o["relist_share"]}
