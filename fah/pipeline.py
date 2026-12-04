"""Fetch snapshots into the store, and run the analysis over stored data."""

from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .opportunities import (Opportunity, find_crafts, find_cross_house, find_flips,
                            find_vendor_flips, load_recipes, rank)
from .stats import ItemStats, estimate_sales, normalize, summarize
from .store import (Store, latest_snapshot, listings_signature, snapshot_listings, snapshot_times,
                    summary_times)
from . import market

KINDS = ("flip", "vendor", "cross-house", "craft")


def same_as_previous(prev: dict[int, tuple], listings) -> bool:
    """True when the listings match the stored snapshot (the API refreshes only ~hourly)."""
    if len(prev) != len(listings):
        return False
    for l in listings:
        p = prev.get(l.auction_id)  # stored as (key, qty, time_left, item_id, unit_price)
        if p is None or p[1] != l.quantity or p[4] != l.unit_price:
            return False
    return True


def ingest(store: Store, house_id: int, auctions: list[dict], ts: int,
           skip_unchanged: bool = True, archive: bool = False) -> dict[str, ItemStats] | None:
    """Summarize one house snapshot, estimate sales against the previous one, and save it.

    Returns None without saving when the data is identical to the last snapshot.
    With archive, the snapshot also goes into the long-term archive.

    Unchanged data (most rounds: Blizzard refreshes about hourly) is recognised from a
    fingerprint kept in `meta`, so it costs no read of the stored snapshot. A changed
    snapshot reads the previous one once, and stores its sales and listing q25s in
    snapshot_summary so the web app never has to read listing blobs for them."""
    listings = normalize(auctions)
    sig = listings_signature(listings)
    sig_key = f"listings_sig:{house_id}"
    last_ts = latest_snapshot(store.db, house_id)
    if skip_unchanged and last_ts and store.get_meta(sig_key) == f"{last_ts}:{sig}":
        return None
    prev_ts, prev = store.previous_snapshot(house_id)
    if skip_unchanged and prev_ts and same_as_previous(prev, listings):
        store.set_meta(sig_key, f"{prev_ts}:{sig}")  # next time, no read needed
        return None
    stats = summarize(listings)
    if prev_ts and prev_ts < ts:
        sales = estimate_sales(prev, listings, (ts - prev_ts) / 3600)
        if sales:
            for key, st in stats.items():
                st.est_sold_per_day = sales.get(key, 0.0)
    store.save_snapshot(house_id, ts, stats, listings)
    from .craft import summarize_snapshot
    cur = {l.auction_id: (l.item_id, l.key, l.quantity, l.unit_price, l.time_left) for l in listings}
    before = market.from_store_format(prev) if prev_ts and prev_ts < ts else None
    classified, q25 = summarize_snapshot(before, cur, (ts - prev_ts) / 3600 if before is not None else 0)
    store.save_summary(house_id, ts, prev_ts if before is not None else None,
                       market.sales_only(classified) if classified is not None else None, q25)
    # the same classification feeds the market outlook (fah/market.py): no extra reads
    if classified is not None and market.update(store.db, house_id, prev_ts, ts, classified):
        if store.get_meta(f"market_start_{house_id}") is None:
            store.set_meta(f"market_start_{house_id}", prev_ts)
    store.set_meta(sig_key, f"{ts}:{sig}")
    if archive:
        store.archive_snapshot(house_id, ts, listings, prev_ts, prev)
    return stats


def backfill_summaries(store: Store, house_id: int, seconds: float = 60) -> int:
    """Add snapshot_summary rows for stored snapshots that have none (those saved before
    the table existed). Reads each snapshot once; a one-off cost. Returns rows added."""
    from .craft import summarize_snapshot
    times = snapshot_times(store.db, house_id)
    todo = [k for k, t in enumerate(times) if t not in summary_times(store.db, house_id)]
    deadline = time.time() + seconds
    cache: dict[int, dict] = {}

    def load(t: int) -> dict:
        if t not in cache:
            if len(cache) > 1:  # keep only the snapshot before and this one
                cache.pop(min(cache))
            cache[t] = {aid: (iid, key, qty, unit, tl) for iid, aid, key, qty, unit, tl
                        in snapshot_listings(store.db, house_id, t)}
        return cache[t]

    done = 0
    for k in todo:
        if time.time() > deadline:
            break
        t = times[k]
        prev = load(times[k - 1]) if k else None
        pair, q25 = summarize_snapshot(prev, load(t), (t - times[k - 1]) / 3600 if k else 0)
        store.save_summary(house_id, t, times[k - 1] if k else None,
                           market.sales_only(pair) if pair is not None else None, q25)
        done += 1
    return done


def backfill_market(store: Store, house_id: int, log=print) -> int:
    """Seed the market outlook from the archive, one archived day per call, for the time
    before live tracking started. Returns pairs added (0 once done)."""
    if store.get_meta(f"market_backfill_{house_id}") == "done":
        return 0
    start = store.get_meta(f"market_start_{house_id}")
    if start is None:
        return 0
    done = int(store.get_meta(f"market_backfill_ts_{house_id}") or 0)
    pairs, last = market.backfill_day(store.db, house_id, int(start), done)
    if not last:
        store.set_meta(f"market_backfill_{house_id}", "done")
        return 0
    store.set_meta(f"market_backfill_ts_{house_id}", last)
    log(f"  market outlook: added {pairs} archived snapshot pair(s) up to "
        f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(last))} UTC")
    return pairs


def fetch(client, store: Store, cfg: Config, houses: list[int] | None = None,
          item_lookups: int = 1000, log=print, lookup_seconds: float | None = None,
          workers: int = 8) -> list[int]:
    """Pull every requested house (items + commodities) and resolve new item names."""
    index = client.houses()
    wanted = houses or cfg.houses or [h["id"] for h in index]
    known = {h["id"]: h.get("name") for h in index}
    done = []
    for hid in wanted:
        if hid not in known:
            log(f"  skip {hid}: not in the auction house index", file=sys.stderr)
            continue
        ts = int(time.time())
        auctions = client.item_auctions(hid) + client.commodities(hid)
        if not auctions:
            log(f"  {cfg.label(hid)}: no auctions (Hardcore houses report none)")
            continue
        stats = ingest(store, hid, auctions, ts, archive=cfg.archive_days > 0)
        if stats is None:
            prev_ts = latest_snapshot(store.db, hid)
            log(f"  {cfg.label(hid)}: unchanged since {time.strftime('%H:%M', time.localtime(prev_ts))}, not saved")
            continue
        log(f"  {cfg.label(hid)}: {len(auctions):,} auctions, {len(stats):,} distinct items")
        done.append(hid)
    for hid in wanted:
        if hid in known and store.latest_ts(hid) is not None:
            backfill_market(store, hid, log)
    dropped = store.prune(cfg.retention_hours)
    if dropped:
        log(f"  dropped {dropped} snapshot(s) older than {cfg.retention_hours:g}h")
    for hid in wanted:
        if hid in known and store.latest_ts(hid) is not None:
            filled = backfill_summaries(store, hid)
            if filled:
                log(f"  {cfg.label(hid)}: summarized {filled} older snapshot(s)")
    archived = store.prune_archive(cfg.archive_days)
    if archived:
        log(f"  dropped {archived} archived snapshot(s) older than {cfg.archive_days:g} days")
    # Look up items even when the snapshot was unchanged, so the items table keeps
    # filling in across rounds instead of only when the AH data refreshes.
    houses_seen = [h for h in wanted if h in known and store.latest_ts(h) is not None]
    lookup_items(client, store, houses_seen, item_lookups, log, lookup_seconds, workers)
    return done


def lookup_items(client, store: Store, houses: list[int], limit: int, log=print,
                 seconds: float | None = None, workers: int = 1) -> int:
    """Resolve names and vendor prices for items not in the items table, busiest first.

    Each result (or a 404 miss, stored with missing=1) is saved as it arrives, so an
    interrupted pass resumes where it stopped. Stops at `limit` lookups, after
    `seconds`, or on a persistent API error such as rate limiting. With workers > 1
    the requests run in parallel threads; results are still saved on this thread."""
    if not limit:
        return 0
    # Only the items not looked up yet come back from the database, busiest first.
    seen: dict[int, int] = {}
    for hid in houses:
        ts = store.latest_ts(hid)
        for item_id, qty in store.db.execute(
                "SELECT p.item_id, SUM(p.quantity) FROM prices p LEFT JOIN items i ON i.item_id = p.item_id "
                "WHERE p.house_id=? AND p.ts=? AND i.item_id IS NULL GROUP BY p.item_id", (hid, ts)):
            seen[item_id] = seen.get(item_id, 0) + (qty or 0)
    todo = sorted(seen, key=seen.get, reverse=True)
    total = len(todo)
    if not todo:
        return 0
    deadline = time.time() + seconds if seconds else None
    todo = todo[:limit]
    n = 0
    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        step = max(1, workers) * 4
        for start in range(0, len(todo), step):
            if deadline and time.time() > deadline:
                break
            batch = todo[start:start + step]
            futures = ([pool.submit(client.item, i) for i in batch] if pool else None)
            failed = None
            for k, item_id in enumerate(batch):
                try:
                    data = futures[k].result() if pool else client.item(item_id)
                except Exception as e:  # 429/5xx after retries: try again next round
                    failed = e
                    if pool:
                        continue  # keep the batch's finished results
                    break
                store.save_item(item_id, data)
                n += 1
            if failed:
                log(f"  item lookups paused: {failed}")
                break
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
    log(f"  looked up {n} items, {total - n:,} still to look up")
    return n


def _stats_from_store(store: Store, house_id: int) -> dict[str, ItemStats]:
    _, listings = store.latest_listings(house_id)
    stats = summarize(listings)
    latest = store.latest(house_id)
    for key, st in stats.items():
        row = latest.get(key)
        if row:
            st.est_sold_per_day = row["est_sold_per_day"]
    return stats


def analyze(store: Store, cfg: Config, houses: list[int] | None = None,
            kinds: tuple[str, ...] = KINDS, limit: int = 40, now: int | None = None) -> list[Opportunity]:
    houses = houses or cfg.houses or store.houses()
    all_stats = {h: _stats_from_store(store, h) for h in houses}
    all_hist = {h: store.history(h, cfg.history_days, now) for h in houses}
    vendor = store.vendor_prices()
    recipes = load_recipes(cfg.recipes_path) if "craft" in kinds else []
    opps: list[Opportunity] = []
    for h in houses:
        if "flip" in kinds:
            opps += find_flips(h, all_stats[h], all_hist[h], cfg)
        if "vendor" in kinds:
            opps += find_vendor_flips(h, all_stats[h], vendor, cfg)
        if "craft" in kinds and recipes:
            opps += find_crafts(h, all_stats[h], all_hist[h], recipes, cfg)
    if "cross-house" in kinds and len(houses) > 1:
        opps += find_cross_house(all_stats, all_hist, cfg)
    names = store.names()
    for o in opps:
        o.name = names.get(o.item_id, "")
    return rank(opps, limit)
