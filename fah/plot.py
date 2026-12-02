"""Chart an item's price history from stored snapshots (needs matplotlib)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .store import Store


def resolve_item(store: Store, item: str) -> tuple[int, str]:
    """Accept a numeric item id or an exact (case-insensitive) cached item name."""
    if item.isdigit():
        iid = int(item)
        row = store.item(iid)
        return iid, (row or {}).get("name") or f"Item {iid}"
    rows = store.db.execute("SELECT item_id, name FROM items WHERE lower(name)=lower(?)",
                            (item,)).fetchall()
    if not rows:
        raise SystemExit(f"No cached item named {item!r}. Pass its numeric item id instead.")
    return rows[0][0], rows[0][1]


def price_series(store: Store, item_id: int, houses: list[int] | None = None) -> dict[int, list[tuple]]:
    """Per house: (ts, min_price, median_price, quantity) rows, oldest first."""
    sql = ("SELECT house_id, ts, min(min_price), min(median_price), sum(quantity) FROM prices "
           "WHERE item_id=? AND min_price>0 GROUP BY house_id, ts ORDER BY house_id, ts")
    out: dict[int, list[tuple]] = {}
    for h, ts, lo, med, qty in store.db.execute(sql, (item_id,)):
        if houses and h not in houses:
            continue
        out.setdefault(h, []).append((ts, lo, med, qty))
    return out


def plot_item(store: Store, item: str, out: str | None, label=str,
              houses: list[int] | None = None, name: str | None = None) -> tuple[Path, dict[int, list[tuple]]]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError:
        raise SystemExit("Plotting needs matplotlib: pip install matplotlib") from None

    item_id, cached = resolve_item(store, item)
    name = name or cached
    series = price_series(store, item_id, houses)
    if not series:
        raise SystemExit(f"No stored prices for {name} ({item_id}).")

    fig, ax = plt.subplots(figsize=(10, 5.5), dpi=120)
    colors = ["#2a6fdb", "#d1495b", "#3a9d5d", "#e0a100", "#7a4fbf", "#555555"]
    for i, (h, rows) in enumerate(sorted(series.items())):
        c = colors[i % len(colors)]
        t = [datetime.fromtimestamp(r[0], timezone.utc) for r in rows]
        ax.plot(t, [r[1] / 100 for r in rows], "-o", color=c, lw=2, ms=5,
                label=f"{label(h)} min buyout")
        ax.plot(t, [r[2] / 100 for r in rows], "--", color=c, lw=1.2, alpha=0.6,
                label=f"{label(h)} median")
    n = max(len(r) for r in series.values())
    ax.set_title(f"{name} ({item_id}): price per unit, {n} snapshot{'s' if n != 1 else ''}")
    ax.set_ylabel("silver per unit")
    ax.set_xlabel("snapshot time (UTC)")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M", tz=timezone.utc))
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8, ncol=2)
    fig.autofmt_xdate()
    fig.tight_layout()

    path = Path(out) if out else Path("charts") / f"{name.lower().replace(' ', '-')}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path, series
