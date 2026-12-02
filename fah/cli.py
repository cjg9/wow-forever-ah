"""Command line entry point: python -m fah <command>."""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

from .config import load_config
from .pipeline import KINDS, analyze, fetch, ingest
from .report import buy_list, gold, shopping_list, table, to_csv, to_json
from .store import Store


def _houses(arg: str | None) -> list[int] | None:
    return [int(x) for x in arg.split(",")] if arg else None


def _emit(opps, cfg, args) -> None:
    fmt = args.format
    out = {"table": lambda: table(opps, cfg), "csv": lambda: to_csv(opps),
           "json": lambda: to_json(opps), "list": lambda: buy_list(opps, cfg)}[fmt]()
    print(out)
    if args.shopping_list:
        Path(args.shopping_list).write_text(shopping_list(opps) + "\n")
        print(f"\nShopping list import string written to {args.shopping_list}", file=sys.stderr)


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


def cmd_scan(args, cfg) -> None:
    store = Store(cfg.db_path)
    if not store.houses():
        sys.exit(f"No snapshots in {cfg.db_path}. Run 'fetch' first (or try 'demo').")
    kinds = tuple(args.kinds.split(",")) if args.kinds else KINDS
    _emit(analyze(store, cfg, _houses(args.houses), kinds, args.limit), cfg, args)


def cmd_watch(args, cfg) -> None:
    from .api import ForeverClient
    client = ForeverClient(cfg)
    store = Store(cfg.db_path)
    kinds = tuple(args.kinds.split(",")) if args.kinds else KINDS
    while True:
        print(time.strftime("\n=== %Y-%m-%d %H:%M ==="))
        try:
            fetch(client, store, cfg, _houses(args.houses), args.item_lookups)
            _emit(analyze(store, cfg, _houses(args.houses), kinds, args.limit), cfg, args)
        except Exception as e:  # keep watching through transient API errors
            print(f"error: {e}", file=sys.stderr)
        time.sleep(args.every * 60)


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
    """Import recipes from the static API: all of them into the database, or ids into recipes.json."""
    from .api import ForeverClient
    client = ForeverClient(cfg)
    if args.all:
        from .recipes import import_all
        client._auth()  # get the token once before the threads start
        start = time.time()
        import_all(client, Store(cfg.db_path), workers=args.workers)
        print(f"Done in {time.time() - start:.0f}s. The heatmap in 'python -m fah web' uses them now.")
        return
    if not args.ids:
        sys.exit("Give recipe ids, or --all to import every profession recipe.")
    path = Path(cfg.recipes_path)
    recipes = json.loads(path.read_text()) if path.exists() else []
    for rid in args.ids:
        r = client.recipe(rid)
        if not r:
            print(f"recipe {rid}: not found", file=sys.stderr)
            continue
        crafted = r.get("crafted_item") or r.get("alliance_crafted_item") or {}
        if not crafted:
            print(f"recipe {rid}: no crafted item (enchant?), skipped", file=sys.stderr)
            continue
        name = r.get("name")
        if isinstance(name, dict):
            name = name.get("en_US")
        entry = {
            "name": name, "recipe_id": rid, "product": crafted["id"],
            "yield": int((r.get("crafted_quantity") or {}).get("value", 1)),
            "reagents": {str(x["reagent"]["id"]): x["quantity"] for x in r.get("reagents", [])},
        }
        recipes = [e for e in recipes if e.get("recipe_id") != rid] + [entry]
        print(f"recipe {rid}: {name} -> item {crafted['id']}")
    path.write_text(json.dumps(recipes, indent=2) + "\n")


def cmd_demo(args, cfg) -> None:
    """Run the full pipeline on synthetic data: 24 hourly snapshots of 3 houses."""
    from . import demo
    rng = random.Random(args.seed)
    db = Path(tempfile.gettempdir()) / f"fah-demo-{os.getpid()}.sqlite"
    store = Store(str(db))
    for item_id, name, _f, _n, vendor, _s in demo.CATALOG:
        store.save_item(item_id, {"name": name, "sell_price": vendor})
    now = int(time.time())
    aid = 0
    for hour in range(24, -1, -1):
        for house in demo.HOUSES:
            snap, aid = demo.make_snapshot(rng, house, hour, aid)
            ingest(store, house, snap, now - hour * 3600)
    recipes = Path(tempfile.gettempdir()) / f"fah-demo-recipes-{os.getpid()}.json"
    recipes.write_text(json.dumps(demo.RECIPES))
    cfg.recipes_path = str(recipes)
    cfg.min_profit_copper = 2000
    print(f"Demo: 25 hourly snapshots of {', '.join(cfg.label(h) for h in demo.HOUSES)}\n", file=sys.stderr)
    kinds = tuple(args.kinds.split(",")) if args.kinds else KINDS
    _emit(analyze(store, cfg, list(demo.HOUSES), kinds, args.limit, now), cfg, args)
    db.unlink(missing_ok=True)
    recipes.unlink(missing_ok=True)


def cmd_plot(args, cfg) -> None:
    from .plot import plot_item
    store = Store(cfg.db_path)
    path, series = plot_item(store, args.item, args.out, cfg.label, _houses(args.houses) or cfg.houses, args.name)
    for h, rows in sorted(series.items()):
        print(f"{cfg.label(h)}: {len(rows)} snapshots, latest min {gold(rows[-1][1])}")
    print(f"Chart saved to {path}")


def cmd_web(args, cfg) -> None:
    from .web import serve
    house = int(args.house) if args.house else (cfg.houses[0] if cfg.houses else 110)
    if Path(cfg.db_path).exists():
        Store(cfg.db_path).db.close()  # upgrade an older database to the compact layout
    serve(cfg.db_path, house, args.host, args.port, not args.no_browser)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="fah", description="WoW: Forever auction house profit finder")
    p.add_argument("--config", help="path to config.toml (default ./config.toml or $FAH_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def out_opts(sp):
        sp.add_argument("--format", choices=["table", "csv", "json", "list"], default="table")
        sp.add_argument("--limit", type=int, default=40)
        sp.add_argument("--kinds", help=f"comma list of {','.join(KINDS)}")
        sp.add_argument("--shopping-list", metavar="FILE", help="also write a shopping list import string")

    sub.add_parser("houses", help="list auction houses")
    sp = sub.add_parser("fetch", help="snapshot auction houses into the database")
    sp.add_argument("--houses", help="comma list of house ids (default: config, which defaults to 110)")
    sp.add_argument("--item-lookups", type=int, default=1000, help="max new item names to resolve")
    sp = sub.add_parser("scan", help="rank opportunities from stored snapshots")
    sp.add_argument("--houses")
    out_opts(sp)
    sp = sub.add_parser("watch", help="fetch and scan on a timer")
    sp.add_argument("--houses")
    sp.add_argument("--every", type=int, default=60, help="minutes between runs")
    sp.add_argument("--item-lookups", type=int, default=100)
    out_opts(sp)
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
    sp = sub.add_parser("recipes", help="import recipes from the API (--all: every profession recipe)")
    sp.add_argument("ids", type=int, nargs="*", help="recipe ids to add to recipes.json")
    sp.add_argument("--all", action="store_true", help="import every profession recipe into the database")
    sp.add_argument("--workers", type=int, default=20)
    sp = sub.add_parser("demo", help="try it on synthetic data, no credentials needed")
    sp.add_argument("--seed", type=int, default=7)
    out_opts(sp)

    sp = sub.add_parser("plot", help="chart an item's price history (needs matplotlib)")
    sp.add_argument("item", help="item id, or an item name already cached in the database")
    sp.add_argument("--houses")
    sp.add_argument("--name", help="title to use when the item's name isn't cached")
    sp.add_argument("--out", help="image path (default charts/<item-name>.png)")

    sp = sub.add_parser("web", help="interactive price graphs in your browser")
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
    {"houses": cmd_houses, "fetch": cmd_fetch, "scan": cmd_scan, "watch": cmd_watch,
     "recipes": cmd_recipes, "demo": cmd_demo, "plot": cmd_plot,
     "collect": cmd_collect, "items": cmd_items, "web": cmd_web,
     "serve": cmd_serve, "compact": cmd_compact}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
