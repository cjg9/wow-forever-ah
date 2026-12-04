"""Command line entry point: python -m fah <command>."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .config import load_config
from .pipeline import fetch
from .store import Store


def _houses(arg: str | None) -> list[int] | None:
    return [int(x) for x in arg.split(",")] if arg else None


def cmd_houses(args, cfg) -> None:
    from .api import ForeverClient
    client = ForeverClient(cfg)
    for h in client.houses():
        print(f"{h['id']:>4}  {h.get('name', '')}  ({cfg.label(h['id'])})")


def cmd_fetch(args, cfg) -> None:
    from .api import ForeverClient
    client = ForeverClient(cfg)
    store = Store(cfg.db_path)
    print(f"Fetching {cfg.region.upper()} auction houses into {cfg.db_path}")
    fetch(client, store, cfg, _houses(args.houses), args.item_lookups,
          log=lambda *a, **k: print(*a, **k))


def _keep_awake(on: bool) -> bool:
    """Ask Windows not to sleep while collecting (the display may still turn off).

    Only stops idle sleep; closing a laptop lid or choosing Sleep still suspends.
    Returns False on other systems or if the call fails."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


def _disable_quick_edit() -> bool:
    """Turn off the Windows console's QuickEdit mode for this window.

    With QuickEdit on, clicking or selecting text in the console freezes the program
    at its next print until Esc/Enter/right-click, which silently stalls collection."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        k = ctypes.windll.kernel32
        handle = k.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
        return bool(k.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE)
                                     | ENABLE_EXTENDED_FLAGS))
    except Exception:
        return False


def cmd_collect(args, cfg) -> None:
    """Fetch on a timer (hourly by default), printing one line per round."""
    from .service import collect_loop
    houses = _houses(args.houses) or cfg.houses
    every = args.every or cfg.collect_minutes
    Store(cfg.db_path).db.close()  # upgrade an older database before the first round
    print(f"Collecting {', '.join(cfg.label(h) for h in houses) or 'all houses'} every "
          f"{every} min into {cfg.db_path}, keeping {cfg.retention_hours:g}h of snapshots. "
          f"Press Ctrl+C to stop.", flush=True)
    if _keep_awake(True):
        print("Keeping Windows from going to sleep while this runs.", flush=True)
    if _disable_quick_edit():
        print("Clicking in this window no longer pauses collection (QuickEdit off).", flush=True)
    try:
        collect_loop(cfg, houses, every, args.item_lookups, args.rounds,
                     out=lambda line: print(line, flush=True))
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        _keep_awake(False)


def cmd_serve(args, cfg) -> None:
    """Web app plus the collector in one process: what a hosting service runs."""
    from .service import start_collector
    from .web import serve
    houses = _houses(args.houses) or cfg.houses or [110]
    Store(cfg.db_path).db.close()  # creates or upgrades the database before anything reads it
    if not args.no_collect:
        every = args.every or cfg.collect_minutes
        start_collector(cfg, houses, every, args.item_lookups)
        print(f"Collector: house {', '.join(map(str, houses))} every {every} min, "
              f"keeping {cfg.retention_hours:g}h.", flush=True)
    serve(cfg.db_path, houses[0], args.host, args.port, open_browser=False)


def cmd_compact(args, cfg) -> None:
    """Upgrade the database to the compact layout, drop old snapshots and shrink the file."""
    path = Path(cfg.db_path)
    if not path.exists():
        sys.exit(f"No database at {path}.")
    before = path.stat().st_size
    store = Store(cfg.db_path, migrate=False)
    store.migrate(log=lambda m: print(" ", m))
    hours = cfg.retention_hours if args.hours is None else args.hours
    n = store.prune(hours)
    print(f"  dropped {n} snapshot(s) older than {hours:g}h" if hours else "  kept every snapshot")
    store.db.execute("VACUUM")
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.close()
    print(f"{path}: {before / 1e6:.1f} MB -> {path.stat().st_size / 1e6:.1f} MB")


def cmd_items(args, cfg) -> None:
    """Look up every item listed in the stored snapshots that isn't in the items table yet."""
    from .api import ForeverClient
    from .pipeline import lookup_items
    client = ForeverClient(cfg)
    client._auth()  # get the token once before the threads start
    store = Store(cfg.db_path)
    houses = _houses(args.houses) or cfg.houses or store.houses()
    start = time.time()
    n = lookup_items(client, store, houses, args.limit, workers=args.workers)
    print(f"Done in {time.time() - start:.0f}s ({n / max(time.time() - start, 0.001):.0f} items/s). "
          f"Run it again to retry any that failed.")


def cmd_recipes(args, cfg) -> None:
    """Import every profession recipe from the static API into the database."""
    from .api import ForeverClient
    from .recipes import import_all
    client = ForeverClient(cfg)
    client._auth()  # get the token once before the threads start
    start = time.time()
    import_all(client, Store(cfg.db_path), workers=args.workers)
    print(f"Done in {time.time() - start:.0f}s. The heatmap in 'python -m fah web' uses them now.")


def _gold(copper: int) -> str:
    sign = "-" if copper < 0 else ""
    g, rem = divmod(abs(int(copper)), 10000)
    s, c = divmod(rem, 100)
    if g:
        return f"{sign}{g:,}g {s:02d}s"
    return f"{sign}{s}s {c:02d}c" if s else f"{sign}{c}c"


def cmd_plot(args, cfg) -> None:
    from .plot import plot_item
    store = Store(cfg.db_path)
    path, series = plot_item(store, args.item, args.out, cfg.label, _houses(args.houses) or cfg.houses, args.name)
    for h, rows in sorted(series.items()):
        print(f"{cfg.label(h)}: {len(rows)} snapshots, latest min {_gold(rows[-1][1])}")
    print(f"Chart saved to {path}")


def cmd_web(args, cfg) -> None:
    from .web import serve
    house = int(args.house) if args.house else (cfg.houses[0] if cfg.houses else 110)
    if Path(cfg.db_path).exists():
        Store(cfg.db_path).db.close()  # upgrade an older database to the compact layout
    serve(cfg.db_path, house, args.host, args.port, not args.no_browser)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="fah", description="WoW: Forever auction house crafting profit heatmap")
    p.add_argument("--config", help="path to config.toml (default ./config.toml or $FAH_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("houses", help="list auction houses")
    sp = sub.add_parser("fetch", help="snapshot auction houses into the database")
    sp.add_argument("--houses", help="comma list of house ids (default: config, which defaults to 110)")
    sp.add_argument("--item-lookups", type=int, default=1000, help="max new item names to resolve")
    sp = sub.add_parser("collect", help="fetch on a timer (hourly); skips unchanged data")
    sp.add_argument("--houses")
    sp.add_argument("--every", type=int, default=0,
                    help="minutes between fetches (default: config / $FAH_COLLECT_MINUTES, 60)")
    sp.add_argument("--rounds", type=int, default=0, help="stop after N rounds (0 = run until Ctrl+C)")
    sp.add_argument("--item-lookups", type=int, default=5000,
                    help="max item lookups per round (also limited to the round's spare time)")
    sp = sub.add_parser("items", help="look up names for every stored item in one parallel pass")
    sp.add_argument("--houses")
    sp.add_argument("--workers", type=int, default=20, help="parallel requests (Blizzard allows ~100/s)")
    sp.add_argument("--limit", type=int, default=100000)
    sp = sub.add_parser("recipes", help="import every profession recipe from the API (for the heatmap)")
    sp.add_argument("--all", action="store_true", help="accepted for older instructions; always imports all")
    sp.add_argument("--workers", type=int, default=20)

    sp = sub.add_parser("plot", help="chart an item's price history (needs matplotlib)")
    sp.add_argument("item", help="item id, or an item name already cached in the database")
    sp.add_argument("--houses")
    sp.add_argument("--name", help="title to use when the item's name isn't cached")
    sp.add_argument("--out", help="image path (default charts/<item-name>.png)")

    sp = sub.add_parser("web", help="the crafting profit heatmap in your browser")
    sp.add_argument("--house", help="auction house id (default: first configured, 110)")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to reach it from other devices")
    sp.add_argument("--no-browser", action="store_true", help="don't open a browser tab")

    sp = sub.add_parser("serve", help="web app plus the collector in one process (for hosting)")
    sp.add_argument("--host", default=os.environ.get("FAH_HOST", "0.0.0.0"))
    sp.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    sp.add_argument("--houses", help="house ids to collect; the first is shown (default 110)")
    sp.add_argument("--every", type=int, default=0, help="minutes between fetches (default 60)")
    sp.add_argument("--item-lookups", type=int, default=5000)
    sp.add_argument("--no-collect", action="store_true", help="serve stored data only")

    sp = sub.add_parser("compact", help="shrink the database: compress, drop old snapshots, vacuum")
    sp.add_argument("--hours", type=float, help="keep this many hours (default: retention, 24; 0 = all)")

    args = p.parse_args(argv)
    cfg = load_config(args.config)
    {"houses": cmd_houses, "fetch": cmd_fetch,
     "recipes": cmd_recipes, "plot": cmd_plot,
     "collect": cmd_collect, "items": cmd_items, "web": cmd_web,
     "serve": cmd_serve, "compact": cmd_compact}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
