"""Fetch snapshots into the store, and run the analysis over stored data."""

from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .opportunities import (Opportunity, find_crafts, find_cross_house, find_flips,
                            find_vendor_flips, load_recipes, rank)
from .stats import ItemStats, estimate_sales, normalize, summarize
from .store import Store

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
    With archive, the snapshot also goes into the long-term archive."""
    listings = normalize(auctions)
    prev_ts, prev = store.previous_snapshot(house_id)
    if skip_unchanged and prev_ts and same_as_previous(prev, listings):
        return None
    stats = summarize(listings)
    if prev_ts and prev_ts < ts:
        sales = estimate_sales(prev, listings, (ts - prev_ts) / 3600)
        if sales:
            for key, st in stats.items():
                st.est_sold_per_day = sales.get(key, 0.0)
    store.save_snapshot(house_id, ts, stats, listings)
    if archive:
        store.archive_snapshot(house_id, ts, listings, prev_ts, prev)
    return stats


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
            prev_ts, _ = store.previous_snapshot(hid)
            log(f"  {cfg.label(hid)}: unchanged since {time.strftime('%H:%M', time.localtime(prev_ts))}, not saved")
            continue
        log(f"  {cfg.label(hid)}: {len(auctions):,} auctions, {len(stats):,} distinct items")
        done.append(hid)
    dropped = store.prune(cfg.retention_hours)
    if dropped:
        log(f"  dropped {dropped} snapshot(s) older than {cfg.retention_hours:g}h")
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
    seen: dict[int, int] = {}
    for hid in houses:
        for row in store.latest(hid).values():
            seen[row["item_id"]] = seen.get(row["item_id"], 0) + row["quantity"]
    known = {r[0] for r in store.db.execute("SELECT item_id FROM items")}
    todo = [i for i in sorted(seen, key=seen.get, reverse=True) if i not in known]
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
