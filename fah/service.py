"""The collector loop, shared by 'collect' (on its own) and 'serve' (beside the web app).

    python -m fah serve      -> web app on $PORT (default 8765) + hourly collector thread

'serve' is what a hosting service runs: one process, one SQLite file, no browser.
"""

from __future__ import annotations

import sys
import threading
import time

from .config import Config
from .store import Store

# Last round's outcome, shown by the web app's /api/status (and /healthz).
STATE: dict = {"running": False, "rounds": 0, "last_round": None, "last_line": None}


def wait_until(target: float, stop: threading.Event | None = None, step: float = 30.0) -> float:
    """Sleep until wall-clock `target` in short steps; return the largest jump seen.

    time.sleep doesn't count time the PC spends asleep, so one long sleep can end
    hours late. Short steps checked against the clock resume right after wake-up."""
    jump = 0.0
    while True:
        now = time.time()
        if now >= target or (stop and stop.is_set()):
            return jump
        nap = min(step, target - now)
        if stop:
            stop.wait(nap)
        else:
            time.sleep(nap)
        jump = max(jump, time.time() - now - nap)


def collect_loop(cfg: Config, houses: list[int], every_minutes: int, item_lookups: int = 5000,
                 rounds: int = 0, stop: threading.Event | None = None, out=print,
                 client=None) -> None:
    """Fetch on a timer, printing one line per round, until `rounds` or `stop`.

    Unchanged data is not stored again; snapshots older than cfg.retention_hours are
    dropped after each round. API errors and rate limits are logged and the next
    round tries again, so it can run unattended."""
    from .pipeline import fetch
    if client is None:
        from .api import ForeverClient
        client = ForeverClient(cfg)
    store = Store(cfg.db_path)  # created on this thread: sqlite connections are per-thread
    every = max(10, every_minutes * 60)
    STATE.update(running=True)
    n = 0
    next_round = time.time()
    try:
        while not (stop and stop.is_set()):
            start = time.time()
            parts: list[str] = []
            late = start - next_round
            if late > 120:
                parts.append(f"resumed {late / 60:.0f} min late (PC asleep or paused?)")
            try:
                fetch(client, store, cfg, houses, item_lookups,
                      log=lambda *a, **k: parts.append(" ".join(str(x).strip() for x in a)),
                      lookup_seconds=max(5, min(every - 15, 600)), workers=8)
            except Exception as e:  # network errors, 429s after retries, bad responses
                parts.append(f"error: {type(e).__name__}: {e}"[:300])
            n += 1
            took = time.time() - start
            if took > 120:
                parts.append(f"round took {took / 60:.0f} min")
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} #{n} " + " | ".join(parts)
            STATE.update(rounds=n, last_round=int(start), last_line=line)
            out(line)
            if rounds and n >= rounds:
                break
            next_round = start + every
            if next_round < time.time():  # a slow round: start the next one now
                next_round = time.time()
            wait_until(next_round, stop)
    finally:
        STATE.update(running=False)
        store.db.close()


def _import_recipes_once(cfg: Config) -> None:
    """A fresh hosted database has no recipes, so the heatmap would be empty: import them."""
    store = Store(cfg.db_path)
    try:
        if store.db.execute("SELECT count(*) FROM recipes").fetchone()[0]:
            return
        from .api import ForeverClient
        from .recipes import import_all
        client = ForeverClient(cfg)
        client._auth()
        print("[collect] no recipes stored yet: importing them (one-off, a few minutes)", flush=True)
        import_all(client, store, workers=8, log=lambda m: print(f"[recipes] {m}", flush=True))
    finally:
        store.db.close()


def start_collector(cfg: Config, houses: list[int], every_minutes: int,
                    item_lookups: int = 5000) -> tuple[threading.Thread, threading.Event]:
    """Run collect_loop on a daemon thread; set the returned event to stop it."""
    stop = threading.Event()

    def run() -> None:
        try:
            _import_recipes_once(cfg)
            collect_loop(cfg, houses, every_minutes, item_lookups, stop=stop,
                         out=lambda line: print(f"[collect] {line}", flush=True))
        except (Exception, SystemExit) as e:  # e.g. missing credentials: keep serving what is stored
            STATE.update(running=False, last_line=f"collector stopped: {type(e).__name__}: {e}")
            print(f"[collect] stopped: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    t = threading.Thread(target=run, name="collector", daemon=True)
    t.start()
    return t, stop


def collect_once(db_path: str, house: int, min_gap: int = 300, client=None) -> dict:
    """One collection round on request (hosted: a scheduler calls /api/collect every 10 min).

    Runs at most once per `min_gap` seconds however often it is called, so the public
    endpoint can't be used to hammer Blizzard's API (5 min, so a 10-minute schedule
    never trips over itself). A fresh database first gets the
    profession recipes. Returns the round's log lines."""
    import os
    from .api import ForeverClient
    from .config import load_config
    from .pipeline import fetch
    cfg = load_config()
    cfg.db_path = db_path
    if not os.environ.get("FAH_PRICES_HOURS"):
        cfg.prices_hours = 2  # hosted: the 500 MB database only needs the newest price rows
    start = time.time()
    store = Store(db_path)
    try:
        last = int(store.get_meta("collect_started") or 0)
        if start - last < min_gap:
            return {"ran": False, "reason": f"last round started {int(start - last)}s ago; "
                    f"rounds run at most every {min_gap // 60} min"}
        store.set_meta("collect_started", int(start))
        client = client or ForeverClient(cfg)
        lines: list[str] = []
        log = lambda *a, **k: lines.append(" ".join(str(x).strip() for x in a))  # noqa: E731
        if not store.db.execute("SELECT count(*) FROM recipes").fetchone()[0]:
            from .recipes import import_all
            client._auth()
            import_all(client, store, workers=16, log=log)
        budget = float(os.environ.get("FAH_LOOKUP_SECONDS", "60"))
        if time.time() - start < 150:
            fetch(client, store, cfg, [house], 5000, log=log, lookup_seconds=budget, workers=8)
        else:
            lines.append("recipes imported; the next round collects listings")
        took = round(time.time() - start, 1)
        store.set_meta("collect_done", int(time.time()))
        store.set_meta("collect_log", " | ".join(lines)[:2000])
        STATE.update(rounds=STATE["rounds"] + 1, last_round=int(start), last_line=" | ".join(lines))
        return {"ran": True, "took_seconds": took, "log": lines}
    finally:
        store.db.close()
