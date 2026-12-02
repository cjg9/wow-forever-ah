"""Output formatting: gold strings, tables, CSV/JSON, and shopping lists."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict

from .config import Config
from .opportunities import Opportunity


def gold(copper: int) -> str:
    sign = "-" if copper < 0 else ""
    copper = abs(int(copper))
    g, rem = divmod(copper, 10000)
    s, c = divmod(rem, 100)
    if g:
        return f"{sign}{g:,}g {s:02d}s"
    if s:
        return f"{sign}{s}s {c:02d}c"
    return f"{sign}{c}c"


def _name(o: Opportunity) -> str:
    return o.name or f"item {o.item_key}"


def table(opps: list[Opportunity], cfg: Config) -> str:
    if not opps:
        return "No opportunities passed the thresholds. Try lowering min_profit/min_margin, or fetch more snapshots."
    rows = [("#", "Type", "Item", "Buy at", "Units", "Pay up to", "Cost", "List at", "Profit", "Margin", "Conf", "Notes")]
    for i, o in enumerate(opps, 1):
        where = cfg.label(o.buy_house)
        if o.sell_house and o.sell_house != o.buy_house:
            where += " -> " + cfg.label(o.sell_house)
        rows.append((str(i), o.kind, _name(o)[:32], where, str(o.units),
                     gold(o.max_buy_price) if o.max_buy_price else "-", gold(o.cost),
                     gold(o.sell_price) if o.kind != "vendor" else "vendor", gold(o.profit),
                     f"{o.margin:.0%}", f"{o.confidence:.2f}", o.note))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    lines.insert(1, "-" * len(lines[0]))
    total = sum(o.profit for o in opps)
    lines.append("")
    lines.append(f"{len(opps)} opportunities, {gold(total)} total expected profit "
                 "(routes can overlap; don't double count the same listings).")
    return "\n".join(lines)


def to_csv(opps: list[Opportunity]) -> str:
    buf = io.StringIO()
    fields = ["kind", "name", "item_key", "item_id", "buy_house", "sell_house", "units",
              "max_buy_price", "cost", "sell_price", "net", "profit", "confidence", "score", "note"]
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for o in opps:
        w.writerow(asdict(o) | {"name": _name(o), "score": round(o.score)})
    return buf.getvalue()


def to_json(opps: list[Opportunity]) -> str:
    return json.dumps([asdict(o) | {"name": _name(o), "margin": round(o.margin, 3)} for o in opps], indent=2)


def shopping_list(opps: list[Opportunity], title: str = "Forever Flips") -> str:
    """Shopping list import string: "Title^Item One^Item Two".

    This is the plain-name form that Auctionator-style shopping list imports
    accept. Max prices aren't encoded (the format differs between addon
    versions), so use buy_list() alongside it for the price caps.
    """
    names = []
    for o in opps:
        if o.name and o.kind != "craft" and o.name not in names:
            names.append(o.name)
    return "^".join([title, *names])


def buy_list(opps: list[Opportunity], cfg: Config) -> str:
    """Plain checklist: what to buy, where, and the most to pay per unit."""
    lines = []
    for o in opps:
        if o.kind == "craft":
            lines.append(f"[craft] {_name(o)} at {cfg.label(o.buy_house)}: reagents cost {gold(o.cost)}, "
                         f"list {o.units} at {gold(o.sell_price)} each")
        else:
            dest = "vendor" if o.kind == "vendor" else cfg.label(o.sell_house or o.buy_house)
            lines.append(f"[{o.kind}] {_name(o)}: buy {o.units} at {cfg.label(o.buy_house)} paying at most "
                         f"{gold(o.max_buy_price)} each, sell at {dest}"
                         + ("" if o.kind == "vendor" else f" for {gold(o.sell_price)}"))
    return "\n".join(lines)
