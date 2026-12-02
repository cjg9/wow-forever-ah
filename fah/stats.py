"""Turn raw auction listings into per-item market statistics."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

# Listings with this much time left when they vanished almost certainly did not expire.
SAFE_TIME_LEFT = {"LONG", "VERY_LONG"}


def item_key(item: dict) -> str:
    """Item id plus bonus/suffix ids, so 'of the Eagle' and 'of the Monkey' stay separate."""
    key = str(item["id"])
    bonus = item.get("bonus_lists")
    if bonus:
        key += ":" + "-".join(str(b) for b in sorted(bonus))
    suffix = [m.get("value") for m in item.get("modifiers") or [] if m.get("type") in (5, 6)]
    if suffix:
        key += "~" + "-".join(str(s) for s in suffix)
    return key


@dataclass
class Listing:
    auction_id: int
    key: str
    item_id: int
    quantity: int
    unit_price: int  # copper per unit; 0 when bid-only
    time_left: str


def normalize(auctions: list[dict]) -> list[Listing]:
    out = []
    for a in auctions:
        qty = int(a.get("quantity") or 1)
        if "unit_price" in a:
            unit = int(a["unit_price"])
        elif a.get("buyout"):
            unit = int(a["buyout"]) // qty
        else:
            unit = 0  # bid-only; can't be bought out
        item = a.get("item") or {}
        if "id" not in item:
            continue
        out.append(Listing(int(a.get("id", 0)), item_key(item), int(item["id"]), qty, unit,
                           a.get("time_left", "")))
    return out


@dataclass
class ItemStats:
    key: str
    item_id: int
    listings: int = 0
    quantity: int = 0
    min_price: int = 0
    p25: int = 0
    median_price: int = 0
    market: int = 0  # robust "fair" price, see market_value()
    est_sold_per_day: float | None = None
    # Sorted (unit_price, quantity) for buyable listings, cheapest first.
    ladder: list[tuple[int, int]] = field(default_factory=list, repr=False)


def _weighted_percentile(ladder: list[tuple[int, int]], pct: float) -> int:
    total = sum(q for _, q in ladder)
    if not total:
        return 0
    target = total * pct
    run = 0
    for price, q in ladder:
        run += q
        if run >= target:
            return price
    return ladder[-1][0]


def market_value(ladder: list[tuple[int, int]]) -> int:
    """Average of the cheapest 15-30% of supply, dropping price spikes.

    Uses quantity weighting so one cheap single doesn't define the price of
    a stack of 200. A jump of more than 20% between steps (once 15% of supply
    is counted) ends the window, which ignores 'reset' walls far above market.
    """
    total = sum(q for _, q in ladder)
    if not total:
        return 0
    lo, hi = total * 0.15, total * 0.30
    taken: list[tuple[int, int]] = []
    run = 0
    prev = None
    for price, q in ladder:
        if run >= lo and (run >= hi or (prev and price > prev * 1.2)):
            break
        taken.append((price, q))
        run += q
        prev = price
    # Trim outliers more than 1.5x away from the quantity-weighted median of the window.
    med = _weighted_percentile(taken, 0.5)
    kept = [(p, q) for p, q in taken if med / 1.5 <= p <= med * 1.5] or taken
    return int(sum(p * q for p, q in kept) / sum(q for _, q in kept))


def summarize(listings: list[Listing]) -> dict[str, ItemStats]:
    by_key: dict[str, list[Listing]] = defaultdict(list)
    for l in listings:
        by_key[l.key].append(l)
    out = {}
    for key, ls in by_key.items():
        ladder = sorted((l.unit_price, l.quantity) for l in ls if l.unit_price > 0)
        st = ItemStats(key, ls[0].item_id, len(ls), sum(l.quantity for l in ls))
        if ladder:
            st.ladder = ladder
            st.min_price = ladder[0][0]
            st.p25 = _weighted_percentile(ladder, 0.25)
            st.median_price = _weighted_percentile(ladder, 0.5)
            st.market = market_value(ladder)
        out[key] = st
    return out


def estimate_sales(prev: dict[int, tuple], current: list[Listing],
                   hours_between: float) -> dict[str, float]:
    """Estimate units sold per day per item from listings that vanished between snapshots.

    prev maps auction id -> (item key, quantity, time_left). Vanished listings
    that had LONG/VERY_LONG time left are counted as sold (cancels are also
    counted, so treat this as an upper bound). Returns {} when snapshots are
    too far apart to say anything useful.
    """
    if not prev or hours_between <= 0 or hours_between > 6:
        return {}
    live = {l.auction_id for l in current}
    sold: dict[str, int] = defaultdict(int)
    for aid, (key, qty, tl, *_rest) in prev.items():
        if aid not in live and tl in SAFE_TIME_LEFT:
            sold[key] += qty
    return {k: v * 24.0 / hours_between for k, v in sold.items()}
