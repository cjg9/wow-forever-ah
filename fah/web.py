"""Local web app: the crafting profit heatmap.

    python -m fah web            -> http://127.0.0.1:8765

Standard library only. One page:
    /        heatmap.html: crafting profit by profession (see fah/craft.py)
and the JSON endpoints behind it:
    /api/heatmap?hours=2                crafted items sold, with profit per item
    /api/item?item=249409&hours=2       one item: sales, listings, recipes that make it
    /api/plan?item=249409&gold=100      shopping list for crafting it with a budget
    /api/history?item=249409&hours=24   one item's hourly sale price and listing q25 (panel chart)
    /api/search?q=dye                   items by name, most listed first
    /api/status                         latest snapshot, snapshot count, collector state
    /healthz                            "ok" (for a host's health check)
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .store import item_counts, latest_snapshot, snapshot_times

HERE = Path(__file__).parent
PAGES = {"/": "heatmap.html", "/index.html": "heatmap.html"}


# --- queries ---------------------------------------------------------------------
def connect(db_path: str):
    """Read-only connection, so the page never blocks or alters a running collect.

    db_path is a SQLite file, or a Postgres URL when hosted (see fah/db.py)."""
    from .db import connect as open_db, is_pg
    if not is_pg(db_path):
        path = Path(db_path).resolve()
        if not path.exists():
            raise SystemExit(f"No database at {path}. Run 'python -m fah fetch' first.")
    return open_db(db_path, readonly=True)


def snapshots(db: sqlite3.Connection, house: int, since: int = 0) -> list[int]:
    return snapshot_times(db, house, since)


def status(db: sqlite3.Connection, house: int) -> dict:
    ts = snapshots(db, house)
    names = db.execute("SELECT count(*) FROM items WHERE name IS NOT NULL AND name!=''").fetchone()[0]
    from .service import STATE
    collector = dict(STATE)
    try:  # hosted collector rounds leave their trace in the meta table
        collector.update({k: v for k, v in db.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'collect%'").fetchall()})
    except Exception:  # an older local database without the meta table
        if hasattr(db, "rollback"):
            db.rollback()
    return {"house": house, "snapshots": len(ts), "first": ts[0] if ts else None,
            "latest": ts[-1] if ts else None, "named_items": names, "collector": collector}


def search(db: sqlite3.Connection, house: int, q: str, limit: int = 20) -> list[dict]:
    """Named items whose name contains q, most listed in the latest snapshot first.

    Matches names only, never ids. An empty query returns the most listed named items.
    """
    latest = latest_snapshot(db, house)
    counts = item_counts(db, house, latest) if latest is not None else {}
    rows = db.execute("SELECT item_id, name FROM items WHERE name IS NOT NULL AND name!='' "
                      "AND lower(name) LIKE ?", (f"%{q.strip().lower()}%",)).fetchall()
    rows.sort(key=lambda r: (-counts.get(r[0], (0, 0))[0], r[1]))
    return [{"id": iid, "name": name, "listings": counts.get(iid, (0, 0))[0],
             "units": counts.get(iid, (0, 0))[1] or 0} for iid, name in rows[:limit]]


# --- server ----------------------------------------------------------------------
def load_vendor_overrides(db_path: str) -> dict[int, int]:
    """Optional vendor_items.json next to the database: {"item_id": price_in_copper}."""
    from .db import is_pg
    if is_pg(db_path):
        return {}
    path = Path(db_path).resolve().with_name("vendor_items.json")
    if not path.exists():
        return {}
    return {int(k): int(v) for k, v in json.loads(path.read_text()).items()}


def _hours(q: dict) -> float | None:
    return float(q["hours"]) if q.get("hours") not in (None, "", "all") else None


def _at(q: dict) -> int | None:
    """Snapshot time that ends the one delta to show (hourly view), or None."""
    return int(q["at"]) if q.get("at") else None


def make_handler(db_path: str, house: int, collect_endpoint: bool = False):
    """Request handler class. collect_endpoint adds /api/collect (hosted: an hourly
    scheduler calls it to fetch a new snapshot; see fah/service.collect_once)."""
    local = threading.local()
    # Hosted: let Vercel's CDN answer repeat requests for 5 minutes (then serve the old
    # copy while refreshing it), so most page views never reach the database. The data
    # changes about once an hour.
    shared_cache = "public, max-age=0, s-maxage=300, stale-while-revalidate=600" if collect_endpoint else None

    def db():
        if getattr(local, "db", None) is None:
            local.db = connect(db_path)
        return local.db

    def drop_db() -> None:  # after a database error: reconnect on the next request
        conn, local.db = getattr(local, "db", None), None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str, cache: bool = False) -> None:
            self.send_response(code)
            if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
                body = gzip.compress(body, 6)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", shared_cache if cache and code == 200 and shared_cache
                             else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200, cache: bool = False) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json", cache)

        def do_GET(self) -> None:  # noqa: N802 (http.server naming)
            url = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            try:
                h = int(q.get("house", house))
                if url.path in PAGES:
                    self._send(200, (HERE / PAGES[url.path]).read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/heatmap":
                    from .craft import heatmap
                    self._json(heatmap(db(), h, _hours(q), load_vendor_overrides(db_path), _at(q)), cache=True)
                elif url.path == "/api/plan":
                    from .craft import plan
                    if not q.get("item", "").isdigit():
                        return self._json({"error": "item must be a numeric item id"}, 400)
                    if q.get("count"):
                        count = int(q["count"])
                        if not 0 < count <= 10**6:
                            return self._json({"error": "count must be between 1 and 1,000,000 items"}, 400)
                        self._json(plan(db(), h, int(q["item"]), None, _hours(q),
                                        load_vendor_overrides(db_path), count=count, at=_at(q)), cache=True)
                    else:
                        budget = float(q.get("gold", 0)) * 10000  # gold -> copper
                        if not 0 < budget < 1e12:
                            return self._json({"error": "budget must be a positive amount of gold"}, 400)
                        self._json(plan(db(), h, int(q["item"]), budget, _hours(q),
                                        load_vendor_overrides(db_path), at=_at(q)), cache=True)
                elif url.path == "/api/item":
                    from .craft import item_detail
                    if not q.get("item", "").isdigit():
                        return self._json({"error": "item must be a numeric item id"}, 400)
                    self._json(item_detail(db(), h, int(q["item"]), _hours(q),
                                           load_vendor_overrides(db_path), _at(q)), cache=True)
                elif url.path == "/api/history":
                    from .craft import item_history
                    if not q.get("item", "").isdigit():
                        return self._json({"error": "item must be a numeric item id"}, 400)
                    self._json(item_history(db(), h, int(q["item"]), float(q.get("hours") or 24)), cache=True)
                elif url.path == "/healthz":
                    self._send(200, b"ok", "text/plain")
                elif url.path == "/api/collect" and collect_endpoint:
                    from .service import collect_once
                    self._json(collect_once(db_path, house))
                elif url.path == "/api/status":
                    self._json(status(db(), h))
                elif url.path == "/api/search":
                    self._json(search(db(), h, q.get("q", "")), cache=True)
                else:
                    self._json({"error": "not found"}, 404)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:  # database errors (SQLite or Postgres) and the like
                drop_db()
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def log_message(self, fmt, *args) -> None:  # keep the console quiet
            pass

    return Handler


def serve(db_path: str, house: int, host: str = "127.0.0.1", port: int = 8765,
          open_browser: bool = True) -> None:
    connect(db_path).close()  # fail early with a clear message if the database is missing
    server = ThreadingHTTPServer((host, port), make_handler(db_path, house))
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/"
    print(f"Crafting heatmap for house {house} at {url}  (Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.server_close()
