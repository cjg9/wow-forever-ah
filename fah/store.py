"""SQLite storage for price history, item metadata and the previous snapshot."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import time
import zlib
from pathlib import Path

from .market import ensure_schema as ensure_market_schema
from .stats import ItemStats, Listing

try:
    import lzma
except ImportError:  # some Python builds lack it; the archive falls back to zlib
    lzma = None

SCHEMA = """
-- Per-item aggregates per snapshot. WITHOUT ROWID: the primary key is the table,
-- so there is no second copy of every row in a separate index.
CREATE TABLE IF NOT EXISTS prices (
    house_id INTEGER, ts INTEGER, item_key TEXT, item_id INTEGER,
    listings INTEGER, quantity INTEGER, min_price INTEGER, p25 INTEGER,
    median_price INTEGER, market INTEGER, est_sold_per_day REAL,
    PRIMARY KEY (house_id, item_key, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items (
    item_id INTEGER PRIMARY KEY, name TEXT, quality TEXT,
    sell_price INTEGER, purchase_price INTEGER, missing INTEGER DEFAULT 0, fetched INTEGER
);
-- Raw listings, compressed: one row per item per saved snapshot (see pack_listings).
-- listings/units are stored plainly so counts need no decompression.
CREATE TABLE IF NOT EXISTS auction_items (
    house_id INTEGER, ts INTEGER, item_id INTEGER, listings INTEGER, units INTEGER, data BLOB,
    PRIMARY KEY (house_id, ts, item_id)
);
CREATE INDEX IF NOT EXISTS auction_items_item ON auction_items(item_id, house_id, ts);
-- Archive of every saved snapshot's listings, kept longer than the tables above (7 days
-- by default) for later analysis; the app itself never reads it. See archive_snapshot.
CREATE TABLE IF NOT EXISTS archive (
    house_id INTEGER, ts INTEGER, base_ts INTEGER, kind TEXT, auctions INTEGER, data BLOB,
    PRIMARY KEY (house_id, ts)
);
-- Small per-snapshot results worked out by the collector while the snapshot and the
-- one before it are in memory, so the web app never has to read listing blobs for them:
-- sales = inferred sales since prev_ts {item_id: {unit_price: units}} (NULL for the
-- first snapshot), q25 = {item_id: q25 of listed unit prices}. See pack_summary.
CREATE TABLE IF NOT EXISTS snapshot_summary (
    house_id INTEGER, ts INTEGER, prev_ts INTEGER, sales BLOB, q25 BLOB,
    PRIMARY KEY (house_id, ts)
);
-- Small key/value settings, e.g. when the hosted collector last ran.
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- Every profession recipe from Blizzard's static API (python -m fah recipes --all).
-- reagents is JSON {item_id: quantity}; yield is the average number of items made.
CREATE TABLE IF NOT EXISTS recipes (
    recipe_id INTEGER PRIMARY KEY, name TEXT, profession TEXT, category TEXT,
    product INTEGER, yield REAL, reagents TEXT, fetched INTEGER
);
"""

# The same tables on Postgres (hosted use; see fah/db.py). Listing blobs are stored
# already compressed, so the column is set to skip Postgres' own compression attempt.
SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS prices (
    house_id INTEGER, ts BIGINT, item_key TEXT, item_id INTEGER,
    listings INTEGER, quantity BIGINT, min_price BIGINT, p25 BIGINT,
    median_price BIGINT, market BIGINT, est_sold_per_day DOUBLE PRECISION,
    PRIMARY KEY (house_id, item_key, ts)
);
CREATE INDEX IF NOT EXISTS prices_ts ON prices(house_id, ts);
CREATE TABLE IF NOT EXISTS items (
    item_id INTEGER PRIMARY KEY, name TEXT, quality TEXT,
    sell_price BIGINT, purchase_price BIGINT, missing INTEGER DEFAULT 0, fetched BIGINT
);
CREATE TABLE IF NOT EXISTS auction_items (
    house_id INTEGER, ts BIGINT, item_id INTEGER, listings INTEGER, units BIGINT, data BYTEA,
    PRIMARY KEY (house_id, ts, item_id)
);
ALTER TABLE auction_items ALTER COLUMN data SET STORAGE EXTERNAL;
CREATE INDEX IF NOT EXISTS auction_items_item ON auction_items(item_id, house_id, ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS recipes (
    recipe_id INTEGER PRIMARY KEY, name TEXT, profession TEXT, category TEXT,
    product INTEGER, yield DOUBLE PRECISION, reagents TEXT, fetched BIGINT
)
"""

SCHEMA_PG_ARCHIVE = """
CREATE TABLE IF NOT EXISTS archive (
    house_id INTEGER, ts BIGINT, base_ts BIGINT, kind TEXT, auctions INTEGER, data BYTEA,
    PRIMARY KEY (house_id, ts)
);
ALTER TABLE archive ALTER COLUMN data SET STORAGE EXTERNAL
"""

SCHEMA_PG_SUMMARY = """
CREATE TABLE IF NOT EXISTS snapshot_summary (
    house_id INTEGER, ts BIGINT, prev_ts BIGINT, sales BYTEA, q25 BYTEA,
    PRIMARY KEY (house_id, ts)
)
"""

# --- listing blobs -------------------------------------------------------------------
# Format 2 (current): b"\x02" + zlib(level 9) of columnar JSON
#   [auction_id deltas, item_keys, quantities, unit_prices, time_left codes]
# sorted by auction id. Columns compress far better than row tuples (about 30% smaller
# on live house-110 data). Format 1 (Dec 1 2026): zlib of JSON rows
#   [[auction_id, item_key, quantity, unit_price, time_left], ...]; still readable.
_V2 = b"\x02"
TIME_LEFT = ("SHORT", "MEDIUM", "LONG", "VERY_LONG")
_TL_CODE = {t: i for i, t in enumerate(TIME_LEFT)}


def pack_listings(rows: list) -> bytes:
    """Compress [[auction_id, item_key, quantity, unit_price, time_left], ...]."""
    rows = sorted(rows, key=lambda r: r[0])
    aids, prev = [], 0
    for r in rows:
        aids.append(r[0] - prev)
        prev = r[0]
    cols = [aids, [r[1] for r in rows], [r[2] for r in rows], [r[3] for r in rows],
            [_TL_CODE.get(r[4], r[4]) for r in rows]]
    return _V2 + zlib.compress(json.dumps(cols, separators=(",", ":")).encode(), 9)


def _unpack(blob: bytes) -> list:
    """Rows [auction_id, item_key, quantity, unit_price, time_left] from either format."""
    if blob[:1] != _V2:
        return json.loads(zlib.decompress(blob))
    aids, keys, qtys, units, tls = json.loads(zlib.decompress(blob[1:]))
    out, aid = [], 0
    for k in range(len(aids)):
        aid += aids[k]
        tl = tls[k]
        out.append([aid, keys[k], qtys[k], units[k], TIME_LEFT[tl] if isinstance(tl, int) else tl])
    return out


class Store:
    def __init__(self, path: str, migrate: bool = True):
        from .db import connect, is_pg
        self.pg = is_pg(path)
        if self.pg:  # hosted: Postgres URL
            self.db = connect(path)
            # Create tables only once: DDL takes locks that would wait on the web app's reads.
            if self.db.execute("SELECT to_regclass('recipes')").fetchone()[0] is None:
                self.db.executescript(SCHEMA_PG)
            if self.db.execute("SELECT to_regclass('archive')").fetchone()[0] is None:
                self.db.executescript(SCHEMA_PG_ARCHIVE)
            if self.db.execute("SELECT to_regclass('snapshot_summary')").fetchone()[0] is None:
                self.db.executescript(SCHEMA_PG_SUMMARY)
            ensure_market_schema(self.db, pg=True)
            self.db.commit()
            return
        new = path == ":memory:" or not Path(path).exists() or Path(path).stat().st_size == 0
        self.db = connect(path)
        if new:  # must be set before the first table exists; lets prune() return space
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        if path != ":memory:":
            # WAL: the web app's readers never block (or get blocked by) the collector.
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        ensure_market_schema(self.db)
        if migrate and not new:
            self.migrate()

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))
        self.db.commit()

    # --- storage upkeep -----------------------------------------------------------
    def _tables(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def migrate(self, log=lambda *a: None) -> bool:
        """Bring an older database to the current compact layout. Returns True if it changed.

        Moves the legacy uncompressed `auctions` rows into compressed `auction_items`,
        repacks format-1 blobs as format 2, rebuilds `prices` WITHOUT ROWID, drops the
        unused prices index and the old last_snapshot table, then VACUUMs once."""
        if self.pg:
            return False
        changed = False
        tables = self._tables()
        if "auctions" in tables:
            n = add_listing_rows(self.db, self.db.execute(
                "SELECT house_id, ts, auction_id, item_id, item_key, quantity, unit_price, "
                "time_left FROM auctions").fetchall())
            self.db.execute("DROP TABLE auctions")
            log(f"moved {n:,} legacy listings into compressed storage")
            changed = True
        if "last_snapshot" in tables:
            self.db.execute("DROP TABLE last_snapshot")
            changed = True
        old = self.db.execute("SELECT house_id, ts, item_id, data FROM auction_items "
                              "WHERE substr(data, 1, 1) != ?", (_V2,)).fetchall()
        if old:
            self.db.executemany("UPDATE auction_items SET data=? WHERE house_id=? AND ts=? AND item_id=?",
                                [(pack_listings(_unpack(d)), h, ts, iid) for h, ts, iid, d in old])
            log(f"repacked {len(old):,} listing blobs in the tighter format")
            changed = True
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name='prices'").fetchone()[0]
        if "WITHOUT ROWID" not in sql.upper():
            self.db.executescript(
                "DROP INDEX IF EXISTS prices_item;"
                "ALTER TABLE prices RENAME TO prices_old;" + SCHEMA.split("CREATE TABLE IF NOT EXISTS items")[0]
                + "INSERT OR REPLACE INTO prices SELECT * FROM prices_old; DROP TABLE prices_old;")
            log("rebuilt the prices table without a duplicate index")
            changed = True
        self.db.commit()
        if changed or self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self.db.execute("VACUUM")
            log("vacuumed the database")
            changed = True
        return changed

    def prune(self, hours: float, now: int | None = None) -> int:
        """Delete snapshots older than `hours` (0 keeps everything). Returns snapshots dropped.

        Each house's newest snapshot is always kept, so after a long outage the web app
        still has something to show and the collector can still tell if data changed."""
        if not hours or hours <= 0:
            return 0
        cutoff = int((now or time.time()) - hours * 3600)
        dropped = 0
        for (house,) in self.db.execute("SELECT DISTINCT house_id FROM auction_items "
                                        "UNION SELECT DISTINCT house_id FROM prices").fetchall():
            keep = max(latest_snapshot(self.db, house) or 0, self.latest_ts(house) or 0)
            limit = min(cutoff, keep)
            dropped += self.db.execute(
                "SELECT count(DISTINCT ts) FROM auction_items WHERE house_id=? AND ts<?",
                (house, limit)).fetchone()[0]
            self.db.execute("DELETE FROM auction_items WHERE house_id=? AND ts<?", (house, limit))
            self.db.execute("DELETE FROM prices WHERE house_id=? AND ts<?", (house, limit))
            self.db.execute("DELETE FROM snapshot_summary WHERE house_id=? AND ts<?", (house, limit))
            # items not seen on the AH for 30 days leave the market outlook
            self.db.execute("DELETE FROM market_state WHERE house_id=? AND last_ts<?",
                            (house, limit - 30 * 86400))
        self.db.commit()
        if dropped and not self.pg:
            self.db.execute("PRAGMA incremental_vacuum")
            self.db.commit()
        return dropped

    # --- snapshots --------------------------------------------------------------
    def save_snapshot(self, house_id: int, ts: int, stats: dict[str, ItemStats],
                      listings: list[Listing]) -> None:
        self.db.executemany(
            "INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(house_id, ts, s.key, s.item_id, s.listings, s.quantity, s.min_price, s.p25,
              s.median_price, s.market, s.est_sold_per_day) for s in stats.values()],
        )
        by_item: dict[int, list] = {}
        for l in listings:
            by_item.setdefault(l.item_id, []).append(
                [l.auction_id, l.key, l.quantity, l.unit_price, l.time_left])
        self.db.executemany(
            "INSERT OR REPLACE INTO auction_items VALUES (?,?,?,?,?,?)",
            [(house_id, ts, iid, len(rows), sum(r[2] for r in rows), pack_listings(rows))
             for iid, rows in by_item.items()])
        self.db.commit()

    def save_summary(self, house_id: int, ts: int, prev_ts: int | None,
                     sales: dict | None, q25: dict) -> None:
        """Store a snapshot's precomputed sales (since prev_ts) and listing q25s."""
        self.db.execute("INSERT OR REPLACE INTO snapshot_summary VALUES (?,?,?,?,?)",
                        (house_id, ts, prev_ts, None if sales is None else pack_summary(sales),
                         pack_summary(q25)))
        self.db.commit()

    def archive_snapshot(self, house_id: int, ts: int, listings: list[Listing],
                         prev_ts: int = 0, prev: dict[int, tuple] | None = None) -> str:
        """Add a snapshot to the long-term archive. prev is the previous saved snapshot
        ({auction_id: (key, qty, time_left, item_id, unit_price)}, as previous_snapshot
        returns); when it is also the newest archived one and from the same UTC day, only
        the changes are stored. Returns "full" or "delta"."""
        rows = [(l.item_id, l.auction_id, l.key, l.quantity, l.unit_price, l.time_left) for l in listings]
        last = self.db.execute("SELECT ts, base_ts FROM archive WHERE house_id=? ORDER BY ts DESC LIMIT 1",
                               (house_id,)).fetchone()
        delta = bool(prev) and last is not None and last[0] == prev_ts and last[1] // 86400 == ts // 86400
        if delta:
            put = [r for r in rows if prev.get(r[1]) != (r[2], r[3], r[5], r[0], r[4])]
            gone = set(prev) - {r[1] for r in rows}
            kind, base, obj = "delta", last[1], {"put": _pack_block(put), "del": _deltas(list(gone))}
        else:
            kind, base, obj = "full", ts, _pack_block(rows)
        self.db.execute("INSERT OR REPLACE INTO archive VALUES (?,?,?,?,?,?)",
                        (house_id, ts, base, kind, len(rows), _pack_archive(obj)))
        self.db.commit()
        return kind

    def prune_archive(self, days: float, now: int | None = None) -> int:
        """Drop archived snapshots older than `days` (0 keeps all). A day is dropped only
        as a whole, once every snapshot in it is older than the cutoff, because later
        snapshots of a day are stored as changes from its first. Returns rows dropped."""
        if not days or days <= 0:
            return 0
        cutoff = int((now or time.time()) - days * 86400)
        dropped = 0
        for (house,) in self.db.execute("SELECT DISTINCT house_id FROM archive").fetchall():
            keep = self.db.execute("SELECT MIN(base_ts) FROM archive WHERE house_id=? AND ts>=?",
                                   (house, cutoff)).fetchone()[0]
            if keep is None:  # nothing recent: keep the newest day anyway
                keep = self.db.execute("SELECT base_ts FROM archive WHERE house_id=? ORDER BY ts DESC "
                                       "LIMIT 1", (house,)).fetchone()[0]
            dropped += self.db.execute("SELECT count(*) FROM archive WHERE house_id=? AND base_ts<?",
                                       (house, keep)).fetchone()[0]
            self.db.execute("DELETE FROM archive WHERE house_id=? AND base_ts<?", (house, keep))
        self.db.commit()
        return dropped

    def previous_snapshot(self, house_id: int) -> tuple[int, dict[int, tuple]]:
        """Latest stored listings as {auction_id: (key, qty, time_left, item_id, unit_price)}."""
        ts = latest_snapshot(self.db, house_id)
        if ts is None:
            return 0, {}
        return ts, {aid: (key, qty, tl, iid, unit)
                    for iid, aid, key, qty, unit, tl in snapshot_listings(self.db, house_id, ts)}

    def latest_listings(self, house_id: int) -> tuple[int, list[Listing]]:
        """Rebuild the most recent snapshot's listings, so analysis can run offline."""
        ts, raw = self.previous_snapshot(house_id)
        return ts, [Listing(aid, key, item_id, qty, unit, tl)
                    for aid, (key, qty, tl, item_id, unit) in raw.items()]

    def houses(self) -> list[int]:
        return [r[0] for r in self.db.execute(
            "SELECT house_id FROM auction_items UNION SELECT house_id FROM prices ORDER BY 1")]

    def latest_ts(self, house_id: int) -> int | None:
        row = self.db.execute("SELECT MAX(ts) FROM prices WHERE house_id=?", (house_id,)).fetchone()
        return row[0]

    def latest(self, house_id: int) -> dict[str, dict]:
        ts = self.latest_ts(house_id)
        if ts is None:
            return {}
        cur = self.db.execute("SELECT * FROM prices WHERE house_id=? AND ts=?", (house_id, ts))
        cols = [c[0] for c in cur.description]
        return {r[2]: dict(zip(cols, r)) for r in cur}

    def history(self, house_id: int, days: int, now: int | None = None) -> dict[str, dict]:
        """Per item: median of past market values and mean estimated daily sales."""
        since = (now or int(time.time())) - days * 86400
        rows = self.db.execute(
            "SELECT item_key, market, est_sold_per_day, quantity FROM prices "
            "WHERE house_id=? AND ts>=? AND market>0", (house_id, since))
        acc: dict[str, dict] = {}
        for key, market, sold, qty in rows:
            a = acc.setdefault(key, {"markets": [], "sold": [], "qty": []})
            a["markets"].append(market)
            a["qty"].append(qty)
            if sold is not None:
                a["sold"].append(sold)
        out = {}
        for key, a in acc.items():
            m = sorted(a["markets"])
            out[key] = {
                "hist_market": m[len(m) // 2],
                "samples": len(m),
                "sold_per_day": (sum(a["sold"]) / len(a["sold"])) if a["sold"] else None,
                "avg_qty": sum(a["qty"]) / len(a["qty"]),
            }
        return out

    # --- item metadata ------------------------------------------------------------
    def item(self, item_id: int) -> dict | None:
        cur = self.db.execute("SELECT * FROM items WHERE item_id=?", (item_id,))
        row = cur.fetchone()
        return dict(zip([c[0] for c in cur.description], row)) if row else None

    def save_item(self, item_id: int, data: dict | None) -> None:
        if data is None:
            self.db.execute("INSERT OR REPLACE INTO items (item_id, missing, fetched) VALUES (?,1,?)",
                            (item_id, int(time.time())))
        else:
            name = data.get("name")
            if isinstance(name, dict):
                name = name.get("en_US") or next(iter(name.values()), None)
            quality = (data.get("quality") or {}).get("type")
            self.db.execute(
                "INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,0,?)",
                (item_id, name, quality, data.get("sell_price"), data.get("purchase_price"),
                 int(time.time())))
        self.db.commit()

    def save_recipe(self, recipe_id: int, name: str, profession: str, category: str,
                    product: int, yield_: float, reagents: dict[int, int]) -> None:
        self.db.execute("INSERT OR REPLACE INTO recipes VALUES (?,?,?,?,?,?,?,?)",
                        (recipe_id, name, profession, category, product, yield_,
                         json.dumps({str(k): v for k, v in reagents.items()}), int(time.time())))

    def save_name(self, item_id: int, name: str) -> None:
        """Fill in a name seen elsewhere (e.g. in a recipe) for an item row that has none."""
        if not name:
            return
        self.db.execute("UPDATE items SET name=? WHERE item_id=? AND (name IS NULL OR name='')",
                        (name, item_id))

    def names(self) -> dict[int, str]:
        return {i: n for i, n in self.db.execute("SELECT item_id, name FROM items WHERE name IS NOT NULL")}

    def vendor_prices(self) -> dict[int, int]:
        return {i: p for i, p in self.db.execute(
            "SELECT item_id, sell_price FROM items WHERE sell_price > 0")}


# --- raw listing readers (work on any connection, e.g. the web app's read-only one) ---
# --- archive ---------------------------------------------------------------------------
# One row per saved snapshot, kept for FAH_ARCHIVE_DAYS (7) while the tables the app
# reads keep only 24 hours. To stay small, the first snapshot of each UTC day is stored
# whole ("full") and the rest of that day only as changes from the snapshot before
# ("delta": listings added or changed, auction ids gone). That is about 0.5 MB an hour
# for house 110 instead of 1.6 MB. archive_listings() rebuilds any archived snapshot.
#
# data = b"x" + lzma(JSON) (b"z" + zlib(JSON) where Python has no lzma). Columns of a listing block: [auction_id deltas, item_ids,
# item_keys (0 when the key is just the item id), quantities, unit_prices, time_left codes].
# full: listing block. delta: {"put": listing block, "del": auction_id deltas}.
def _pack_block(rows: list) -> list:
    rows = sorted(rows, key=lambda r: r[1])
    aids, prev = [], 0
    for r in rows:
        aids.append(r[1] - prev)
        prev = r[1]
    return [aids, [r[0] for r in rows], [0 if r[2] == str(r[0]) else r[2] for r in rows],
            [r[3] for r in rows], [r[4] for r in rows], [_TL_CODE.get(r[5], r[5]) for r in rows]]


def _unpack_block(cols: list) -> list:
    out, aid = [], 0
    for k, (d, iid, key, qty, unit, tl) in enumerate(zip(*cols)):
        aid += d
        out.append((iid, aid, str(iid) if key == 0 else key, qty, unit,
                    TIME_LEFT[tl] if isinstance(tl, int) else tl))
    return out


def _deltas(xs: list[int]) -> list[int]:
    xs = sorted(xs)
    return [x - (xs[i - 1] if i else 0) for i, x in enumerate(xs)]


def _pack_archive(obj) -> bytes:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    if lzma is None:
        return b"z" + zlib.compress(raw, 9)
    return b"x" + lzma.compress(raw, preset=6)


def _unpack_archive(blob: bytes):
    blob = bytes(blob)
    if blob[:1] == b"x":
        return json.loads(lzma.decompress(blob[1:]))
    return json.loads(zlib.decompress(blob[1:]))


def archive_times(db: sqlite3.Connection, house_id: int) -> list[int]:
    """Times of archived snapshots, oldest first."""
    return [r[0] for r in db.execute("SELECT ts FROM archive WHERE house_id=? ORDER BY ts", (house_id,))]


def archive_listings(db: sqlite3.Connection, house_id: int, ts: int) -> list[tuple]:
    """(item_id, auction_id, item_key, quantity, unit_price, time_left) for an archived
    snapshot, rebuilt from its day's full snapshot and the changes since."""
    row = db.execute("SELECT base_ts FROM archive WHERE house_id=? AND ts=?", (house_id, ts)).fetchone()
    if row is None:
        raise KeyError(f"no archived snapshot at {ts} for house {house_id}")
    state: dict[int, tuple] = {}
    for kind, blob in db.execute("SELECT kind, data FROM archive WHERE house_id=? AND base_ts=? "
                                 "AND ts<=? ORDER BY ts", (house_id, row[0], ts)):
        obj = _unpack_archive(blob)
        if kind == "full":
            state = {r[1]: r for r in _unpack_block(obj)}
            continue
        aid = 0
        for d in obj["del"]:
            aid += d
            state.pop(aid, None)
        state.update({r[1]: r for r in _unpack_block(obj["put"])})
    return sorted(state.values(), key=lambda r: r[1])


def snapshot_times(db: sqlite3.Connection, house_id: int, since: int = 0) -> list[int]:
    """Times of saved snapshots with raw listings, oldest first."""
    return [r[0] for r in db.execute(
        "SELECT DISTINCT ts FROM auction_items WHERE house_id=? AND ts>=? ORDER BY 1",
        (house_id, since))]


def latest_snapshot(db: sqlite3.Connection, house_id: int) -> int | None:
    return db.execute("SELECT MAX(ts) FROM auction_items WHERE house_id=?", (house_id,)).fetchone()[0]


def _blob(db, col: str) -> str:
    """Select expression for a blob column. pg8000 receives bytea as hex text, twice the
    stored size on the wire (and Supabase bills that egress); base64 is 1.33x."""
    return f"encode({col}, 'base64')" if getattr(db, "is_pg", False) else col


def _bytes(v) -> bytes | None:
    """A blob read with _blob() back to bytes (base64 text on Postgres)."""
    if v is None or isinstance(v, (bytes, bytearray, memoryview)):
        return v
    return base64.b64decode(v)  # skips the newlines Postgres puts every 76 characters


def snapshot_listings(db: sqlite3.Connection, house_id: int, ts: int):
    """Yield (item_id, auction_id, item_key, quantity, unit_price, time_left) for one snapshot."""
    for iid, blob in db.execute(
            f"SELECT item_id, {_blob(db, 'data')} FROM auction_items WHERE house_id=? AND ts=?",
            (house_id, ts)):
        for aid, key, qty, unit, tl in _unpack(_bytes(blob)):
            yield iid, aid, key, qty, unit, tl


def item_counts(db: sqlite3.Connection, house_id: int, ts: int) -> dict[int, tuple[int, int]]:
    """{item_id: (listings, units)} for one snapshot."""
    return {iid: (n, u) for iid, n, u in db.execute(
        "SELECT item_id, listings, units FROM auction_items WHERE house_id=? AND ts=?",
        (house_id, ts))}


def item_listings(db: sqlite3.Connection, house_id: int, item_id: int, start: int, end: int):
    """Yield (ts, unit_price, quantity) for every listing of one item between two times."""
    for ts, blob in db.execute(
            f"SELECT ts, {_blob(db, 'data')} FROM auction_items WHERE item_id=? AND house_id=? "
            "AND ts BETWEEN ? AND ?", (item_id, house_id, start, end)):
        for _aid, _key, qty, unit, _tl in _unpack(_bytes(blob)):
            yield ts, unit, qty


def item_auctions(db: sqlite3.Connection, house_id: int, item_id: int, start: int, end: int):
    """Yield (ts, auction_id, quantity, unit_price, time_left) for one item's listings
    between two times (what sale inference needs, without unpacking whole snapshots)."""
    for ts, blob in db.execute(
            f"SELECT ts, {_blob(db, 'data')} FROM auction_items WHERE item_id=? AND house_id=? "
            "AND ts BETWEEN ? AND ?", (item_id, house_id, start, end)):
        for aid, _key, qty, unit, tl in _unpack(_bytes(blob)):
            yield ts, aid, qty, unit, tl


# --- snapshot summaries -----------------------------------------------------------------
def pack_summary(obj: dict) -> bytes:
    """zlib(JSON) of {item_id: value}; values are numbers or {unit_price: units}."""
    return zlib.compress(json.dumps(obj, separators=(",", ":")).encode(), 9)


def unpack_summary(blob) -> dict:
    out = {}
    for k, v in json.loads(zlib.decompress(_bytes(blob))).items():
        out[int(k)] = {int(p): n for p, n in v.items()} if isinstance(v, dict) else v
    return out


def summary_times(db: sqlite3.Connection, house_id: int) -> set[int]:
    """Snapshots that already have a summary row."""
    try:
        return {r[0] for r in db.execute("SELECT ts FROM snapshot_summary WHERE house_id=?", (house_id,))}
    except sqlite3.OperationalError:  # older database opened read-only, before the table existed
        return set()


def summary_sales(db: sqlite3.Connection, house_id: int, ts: int) -> tuple[int | None, dict] | None:
    """(prev_ts, sales) stored for a snapshot, or None when there is none."""
    try:
        row = db.execute(f"SELECT prev_ts, {_blob(db, 'sales')} FROM snapshot_summary "
                         "WHERE house_id=? AND ts=?", (house_id, ts)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or row[1] is None:
        return None
    return row[0], unpack_summary(row[1])


def summary_q25(db: sqlite3.Connection, house_id: int, ts: int) -> dict | None:
    try:
        row = db.execute(f"SELECT {_blob(db, 'q25')} FROM snapshot_summary WHERE house_id=? AND ts=?",
                         (house_id, ts)).fetchone()
    except sqlite3.OperationalError:
        return None
    return unpack_summary(row[0]) if row and row[0] is not None else None


def listings_signature(listings) -> str:
    """Fingerprint of a snapshot (auction id, quantity, unit price of every listing): the
    collector compares it with the stored one instead of reading the last snapshot back."""
    h = hashlib.sha1()
    for aid, qty, unit in sorted((l.auction_id, l.quantity, l.unit_price) for l in listings):
        h.update(f"{aid},{qty},{unit};".encode())
    return h.hexdigest()


def add_listing_rows(db: sqlite3.Connection, rows) -> int:
    """Store (house_id, ts, auction_id, item_id, item_key, quantity, unit_price, time_left)
    rows in compressed form, merged into any listings already saved for that item and time."""
    groups: dict[tuple[int, int, int], list] = {}
    for h, ts, aid, iid, key, qty, unit, tl in rows:
        groups.setdefault((h, ts, iid), []).append([aid, key, qty, unit, tl])
    for (h, ts, iid), new in groups.items():
        old = db.execute("SELECT data FROM auction_items WHERE house_id=? AND ts=? AND item_id=?",
                         (h, ts, iid)).fetchone()
        merged = {r[0]: r for r in (_unpack(old[0]) if old else [])}
        merged.update({r[0]: r for r in new})
        rs = list(merged.values())
        db.execute("INSERT OR REPLACE INTO auction_items VALUES (?,?,?,?,?,?)",
                   (h, ts, iid, len(rs), sum(r[2] or 0 for r in rs), pack_listings(rs)))
    return sum(len(v) for v in groups.values())


def load_recipes(db: sqlite3.Connection) -> list[dict]:
    """Recipes saved by 'fah recipes --all', as dicts with int reagent ids."""
    try:
        rows = db.execute("SELECT recipe_id, name, profession, category, product, yield, reagents "
                          "FROM recipes WHERE product IS NOT NULL "
                          "AND coalesce(profession, '') NOT LIKE '%[DNT]%'").fetchall()  # Blizzard's test profession
    except sqlite3.OperationalError:  # older database opened read-only, before the table existed
        return []
    return [{"recipe_id": rid, "name": name, "profession": prof, "category": cat, "product": prod,
             "yield": y or 1, "reagents": {int(k): int(v) for k, v in json.loads(rg).items()}}
            for rid, name, prof, cat, prod, y, rg in rows]
