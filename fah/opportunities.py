"""Find and rank gold-making opportunities from market statistics.

All prices are copper. Every opportunity reports what to buy (where, how many,
up to what unit price), the expected net after the AH cut, and a confidence
score from 0 to 1 that reflects price history and how fast the item sells.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .stats import ItemStats


@dataclass
class Opportunity:
    kind: str  # flip | vendor | cross-house | craft
    item_key: str
    item_id: int
    buy_house: int
    sell_house: int | None
    units: int
    max_buy_price: int  # highest unit price you should pay
    cost: int
    sell_price: int  # target unit price to list at (0 for vendor)
    net: int  # expected proceeds after cut
    profit: int
    confidence: float
    note: str = ""
    name: str = ""
    score: float = field(init=False, default=0.0)

    @property
    def margin(self) -> float:
        return self.profit / self.cost if self.cost else 0.0

    def finalize(self) -> "Opportunity":
        self.score = self.profit * self.confidence
        return self


def confidence(hist: dict | None, units: int, current_qty: int) -> tuple[float, str]:
    """How much to trust the reference price and the ability to sell `units`."""
    if not hist:
        return 0.35, "no history yet"
    c = min(1.0, 0.4 + 0.1 * hist["samples"])  # more snapshots, more trust
    notes = []
    sold = hist.get("sold_per_day")
    if sold is not None:
        days = units / sold if sold > 0 else float("inf")
        if days > 7:
            c *= 0.3
            notes.append("slow seller")
        elif days > 2:
            c *= 0.7
            notes.append(f"~{days:.0f}d to sell")
        else:
            notes.append(f"~{sold:.0f}/day sold")
    else:
        notes.append("sales rate unknown")
    # Supply far above normal means the market may be crashing.
    if hist.get("avg_qty") and current_qty > 2 * hist["avg_qty"]:
        c *= 0.6
        notes.append("supply spike")
    return round(c, 2), ", ".join(notes)


def _reference(stats: ItemStats, hist: dict | None) -> int:
    """Fair price: historical median market once there's enough history, else current market."""
    if hist and hist["samples"] >= 3:
        return hist["hist_market"]
    return stats.market


def _buy_window(ladder: list[tuple[int, int]], ceiling: int, max_spend: int,
                max_units: int | None) -> tuple[int, int, int, int]:
    """Buy cheapest-first while unit price <= ceiling. Returns (units, cost, max_price, next_price)."""
    units = cost = top = 0
    next_price = 0
    for i, (price, qty) in enumerate(ladder):
        if price > ceiling:
            next_price = price
            break
        take = qty
        if max_units is not None:
            take = min(take, max_units - units)
        if max_spend:
            take = min(take, (max_spend - cost) // price) if price else take
        if take <= 0:
            next_price = price
            break
        units += take
        cost += take * price
        top = price
        if take < qty:
            next_price = price
            break
    return units, cost, top, next_price


def _unit_cap(hist: dict | None) -> int | None:
    """Don't buy more than ~3 days of estimated sales."""
    if hist and hist.get("sold_per_day"):
        return max(1, int(hist["sold_per_day"] * 3))
    return None


def find_flips(house: int, stats: dict[str, ItemStats], history: dict[str, dict],
               cfg: Config) -> list[Opportunity]:
    """Listings priced well under the item's fair value in the same house."""
    cut = cfg.cut_for(house)
    out = []
    for key, st in stats.items():
        if not st.ladder or len(st.ladder) < 2:
            continue
        hist = history.get(key)
        ref = _reference(st, hist)
        if ref <= 0:
            continue
        ceiling = int(ref * (1 - cut) / (1 + cfg.min_margin))
        units, cost, top, nxt = _buy_window(st.ladder, ceiling, cfg.max_spend_copper, _unit_cap(hist))
        if not units:
            continue
        # After buying the cheap ones, we can't list above the next seller's price.
        sell = min(ref, nxt - 1) if nxt else ref
        net = int(units * sell * (1 - cut))
        profit = net - cost
        if profit < cfg.min_profit_copper or profit / cost < cfg.min_margin:
            continue
        conf, note = confidence(hist, units, st.quantity)
        out.append(Opportunity("flip", key, st.item_id, house, house, units, top, cost, sell,
                               net, profit, conf, note).finalize())
    return out


def find_vendor_flips(house: int, stats: dict[str, ItemStats], vendor: dict[int, int],
                      cfg: Config) -> list[Opportunity]:
    """Listings below what a vendor pays. Risk-free profit."""
    out = []
    for key, st in stats.items():
        vp = vendor.get(st.item_id)
        if not vp or not st.ladder:
            continue
        units, cost, top, _ = _buy_window(st.ladder, vp - 1, cfg.max_spend_copper, None)
        if not units:
            continue
        net = units * vp
        profit = net - cost
        if profit < max(1, cfg.min_profit_copper // 10):
            continue
        out.append(Opportunity("vendor", key, st.item_id, house, None, units, top, cost, vp, net,
                               profit, 1.0, "sell to any vendor").finalize())
    return out


def find_cross_house(all_stats: dict[int, dict[str, ItemStats]],
                     all_history: dict[int, dict[str, dict]], cfg: Config) -> list[Opportunity]:
    """Buy in one house, resell in another house of the same ruleset."""
    out = []
    houses = list(all_stats)
    for a in houses:
        for b in houses:
            if a == b or cfg.ruleset_of(a) != cfg.ruleset_of(b):
                continue
            fa = cfg.house_names.get(a, ("?",))[0]
            fb = cfg.house_names.get(b, ("?",))[0]
            if (not cfg.allow_alliance_horde and fa != fb
                    and "Blackwater" not in (fa, fb)):
                continue
            cut_b = cfg.cut_for(b)
            for key, st_a in all_stats[a].items():
                st_b = all_stats[b].get(key)
                if not st_a.ladder or not st_b or not st_b.ladder:
                    continue
                hist_b = all_history.get(b, {}).get(key)
                ref_b = min(_reference(st_b, hist_b), st_b.min_price - 1)
                if ref_b <= 0:
                    continue
                # Don't trust a sell price far above the item's median across houses
                # (catches placeholder listings like 9,999,999g when 3+ houses list it).
                markets = sorted(all_stats[h][key].market for h in houses
                                 if key in all_stats[h] and all_stats[h][key].market > 0)
                if ref_b > cfg.cross_house_max_ratio * markets[len(markets) // 2]:
                    continue
                ceiling = int(ref_b * (1 - cut_b) / (1 + cfg.min_margin))
                # Without sales history, don't plan to sell more than the target already holds.
                cap = _unit_cap(hist_b) or max(1, st_b.quantity)
                units, cost, top, _ = _buy_window(st_a.ladder, ceiling, cfg.max_spend_copper, cap)
                if not units:
                    continue
                net = int(units * ref_b * (1 - cut_b))
                profit = net - cost
                if profit < cfg.min_profit_copper or profit / cost < cfg.min_margin:
                    continue
                conf, note = confidence(hist_b, units, st_b.quantity)
                if fb == "Blackwater":
                    note = "list on the Blackwater AH (any faction can use it); " + note
                elif fa != fb:
                    article = "an" if fb[0] in "AEIOU" else "a"
                    note = f"needs {article} {fb} character to relist; " + note
                out.append(Opportunity("cross-house", key, st_a.item_id, a, b, units, top, cost,
                                       ref_b, net, profit, conf * 0.9, note).finalize())
    # Keep only the best route per item and source house.
    best: dict[tuple[str, int], Opportunity] = {}
    for o in out:
        k = (o.item_key, o.buy_house)
        if k not in best or o.score > best[k].score:
            best[k] = o
    return list(best.values())


# --- crafting -----------------------------------------------------------------------

def load_recipes(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    return json.loads(p.read_text())


def _price_for(item_id: int, qty: int, stats: dict[str, ItemStats], hist: dict[str, dict]) -> int | None:
    """Cost to buy `qty` units from the cheapest end of the ladder (plain, non-suffixed item)."""
    st = stats.get(str(item_id))
    if not st or not st.ladder:
        h = hist.get(str(item_id))
        return h["hist_market"] * qty if h else None
    left, cost = qty, 0
    for price, q in st.ladder:
        take = min(q, left)
        cost += take * price
        left -= take
        if not left:
            return cost
    return None  # not enough supply on the AH


def find_crafts(house: int, stats: dict[str, ItemStats], history: dict[str, dict],
                recipes: list[dict], cfg: Config, max_crafts: int = 20) -> list[Opportunity]:
    """Recipes whose product sells for more than its reagents cost to buy right now.

    Batch size is about one day of the product's estimated sales (5 crafts when
    unknown), and reagents are priced by walking the real listings, so buying
    out the cheap mats for a large batch is accounted for.
    """
    cut = cfg.cut_for(house)
    out = []
    for r in recipes:
        product = int(r["product"])
        per = int(r.get("yield", 1))
        sold = (history.get(str(product)) or {}).get("sold_per_day")
        crafts = max(1, min(max_crafts, int(sold // per))) if sold else 5
        made = per * crafts
        vendor = {int(k): int(v) for k, v in (r.get("vendor_reagents") or {}).items()}
        cost, missing = 0, []
        for rid, q in (r.get("reagents") or {}).items():
            rid, need = int(rid), int(q) * crafts
            if rid in vendor:
                cost += vendor[rid] * need
                continue
            c = _price_for(rid, need, stats, history)
            if c is None:
                missing.append(rid)
            else:
                cost += c
        if missing or cost <= 0:
            continue
        key = str(product)
        st = stats.get(key)
        hist = history.get(key)
        ref = _reference(st, hist) if st else (hist or {}).get("hist_market", 0)
        if st and st.min_price:
            ref = min(ref, st.min_price - 1)
        if ref <= 0:
            continue
        net = int(made * ref * (1 - cut))
        profit = net - cost
        if profit < cfg.min_profit_copper or profit / cost < cfg.min_margin:
            continue
        conf, note = confidence(hist, made, st.quantity if st else 0)
        out.append(Opportunity("craft", key, product, house, house, made, 0, cost, ref, net, profit,
                               conf, f"{crafts}x {r.get('name', 'recipe')}: {note}").finalize())
    return out


def rank(opps: list[Opportunity], limit: int = 50) -> list[Opportunity]:
    return sorted(opps, key=lambda o: o.score, reverse=True)[:limit]
