"""Database connections: a SQLite file (local use) or a Postgres URL (hosted use).

Everything in fah talks to the database with SQLite-style SQL and `?` parameters.
For Postgres, `PgConnection` wraps pg8000 and translates the few SQLite-only bits:
`?` placeholders, INSERT OR REPLACE / OR IGNORE, and executemany (sent as multi-row
INSERTs so a snapshot is a handful of round trips, not tens of thousands).
"""

from __future__ import annotations

import re
import sqlite3
import ssl
from urllib.parse import parse_qs, unquote, urlparse

PG_PREFIXES = ("postgres://", "postgresql://")

# Primary key and column order of each table, for INSERT OR REPLACE on Postgres.
TABLES = {
    "prices": (("house_id", "item_key", "ts"),
               ("house_id", "ts", "item_key", "item_id", "listings", "quantity", "min_price", "p25",
                "median_price", "market", "est_sold_per_day")),
    "auction_items": (("house_id", "ts", "item_id"),
                      ("house_id", "ts", "item_id", "listings", "units", "data")),
    "items": (("item_id",), ("item_id", "name", "quality", "sell_price", "purchase_price", "missing", "fetched")),
    "recipes": (("recipe_id",), ("recipe_id", "name", "profession", "category", "product", "yield",
                                 "reagents", "fetched")),
    "meta": (("key",), ("key", "value")),
    "snapshot_summary": (("house_id", "ts"), ("house_id", "ts", "prev_ts", "sales", "q25")),
    "archive": (("house_id", "ts"), ("house_id", "ts", "base_ts", "kind", "auctions", "data")),
}

_INSERT = re.compile(r"^\s*INSERT\s+OR\s+(REPLACE|IGNORE)\s+INTO\s+(\w+)\s*(\(([^)]*)\))?\s*VALUES\s*(\(.*\))\s*$",
                     re.I | re.S)
_ROW_CHUNK = 1000  # rows per multi-row INSERT (stays under Postgres' 65,535 parameters)


def is_pg(target: str) -> bool:
    return isinstance(target, str) and target.startswith(PG_PREFIXES)


def _translate_insert(sql: str) -> tuple[str, str, str] | None:
    """(head, row_template, tail) for an INSERT OR ..., in Postgres syntax, else None."""
    m = _INSERT.match(sql)
    if not m:
        return None
    mode, table, _, cols, row = m.groups()
    pk, all_cols = TABLES[table.lower()]
    cols = [c.strip() for c in cols.split(",")] if cols else list(all_cols)
    head = f"INSERT INTO {table} ({', '.join(cols)}) VALUES "
    if mode.upper() == "IGNORE":
        tail = " ON CONFLICT DO NOTHING"
    else:
        upd = [c for c in cols if c not in pk]
        tail = (f" ON CONFLICT ({', '.join(pk)}) DO UPDATE SET "
                + ", ".join(f"{c} = EXCLUDED.{c}" for c in upd)) if upd else " ON CONFLICT DO NOTHING"
    return head, row, tail


def _params(sql: str) -> str:
    """SQLite `?` placeholders to pg8000's `%s` (and literal % to %%)."""
    return sql.replace("%", "%%").replace("?", "%s")


class _Cursor:
    """pg8000 cursor with sqlite3-shaped results: rows are tuples, fetchall is a list."""

    def __init__(self, cur):
        self.cur = cur

    @property
    def description(self):
        return self.cur.description

    @property
    def rowcount(self) -> int:
        return self.cur.rowcount

    def fetchone(self):
        row = self.cur.fetchone()
        return tuple(row) if row is not None else None

    def fetchall(self) -> list[tuple]:
        return [tuple(r) for r in self.cur.fetchall()]

    def __iter__(self):
        return (tuple(r) for r in self.cur)


class PgConnection:
    """The slice of the sqlite3.Connection API that fah uses, on top of pg8000."""

    def __init__(self, url: str, autocommit: bool = False):
        import pg8000.dbapi
        u = urlparse(url)
        q = parse_qs(u.query)
        ssl_ctx = None
        if q.get("sslmode", ["require"])[0] != "disable":
            ssl_ctx = ssl.create_default_context()
            # Hosted poolers often present certificates for their own host names.
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
        # The host may be a comma list (e.g. two possible pooler names): first that works.
        hosts = (u.netloc.rpartition("@")[2].rsplit(":", 1)[0] if u.port else
                 u.netloc.rpartition("@")[2]).split(",")
        errors = []
        for host in hosts:
            try:
                self.raw = pg8000.dbapi.connect(
                    user=unquote(u.username or "postgres"), password=unquote(u.password or ""),
                    host=host or "localhost", port=u.port or 5432,
                    database=(u.path or "/postgres").lstrip("/") or "postgres",
                    ssl_context=ssl_ctx, timeout=60, application_name="fah")
                break
            except Exception as e:  # wrong host, auth refused: try the next one
                errors.append(f"{host}: {e}")
        else:
            raise ConnectionError("could not connect to Postgres: " + " | ".join(errors))
        self.raw.autocommit = autocommit
        self.is_pg = True

    def execute(self, sql: str, params=()):
        cur = self.raw.cursor()
        ins = _translate_insert(sql)
        if ins:
            sql = ins[0] + ins[1] + ins[2]
        cur.execute(_params(sql), tuple(params))
        return _Cursor(cur)

    def executemany(self, sql: str, seq):
        rows = [tuple(r) for r in seq]
        cur = self.raw.cursor()
        if not rows:
            return _Cursor(cur)
        ins = _translate_insert(sql)
        if not ins:
            for r in rows:
                cur.execute(_params(sql), r)
            return _Cursor(cur)
        head, row, tail = ins
        for i in range(0, len(rows), _ROW_CHUNK):
            chunk = rows[i:i + _ROW_CHUNK]
            cur.execute(_params(head + ",".join([row] * len(chunk)) + tail),
                        tuple(v for r in chunk for v in r))
        return _Cursor(cur)

    def executescript(self, script: str) -> None:
        cur = self.raw.cursor()
        for stmt in (s.strip() for s in script.split(";")):
            if stmt and not all(l.strip().startswith("--") for l in stmt.splitlines() if l.strip()):
                cur.execute(stmt)
        self.commit()

    def commit(self) -> None:
        if not self.raw.autocommit:
            self.raw.commit()

    def rollback(self) -> None:
        if not self.raw.autocommit:
            self.raw.rollback()

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception:
            pass


def connect(target: str, readonly: bool = False):
    """Open a database: a Postgres URL, or a SQLite file path."""
    if is_pg(target):
        return PgConnection(target, autocommit=readonly)
    if readonly:
        from pathlib import Path
        path = Path(target).resolve()
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    return sqlite3.connect(target, timeout=30)
