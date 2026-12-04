"""Collector and web paths that keep database reads (hosted: billed egress) small."""

import os
import random
import tempfile
import unittest
from unittest import mock

from fah import craft
from fah.pipeline import backfill_summaries, ingest
from fah.store import Store, add_listing_rows, summary_times

URL = os.environ.get("FAH_TEST_PG", "")
T0 = 1_800_000_000  # snapshot times (0 would read as "no previous snapshot")


def auction(aid, item, unit, qty=1, tl="VERY_LONG"):
    return {"id": aid, "item": {"id": item}, "quantity": qty, "unit_price": unit, "time_left": tl}


def snapshots(seed=1, n=5):
    """n snapshots an hour apart: listings sell (vanish), get bought down, and new ones appear."""
    rng = random.Random(seed)
    live = {aid: [rng.choice((7, 9, 3371, 8)), rng.randint(5, 15) * 1000, rng.randint(1, 5),
                  rng.choice(("SHORT", "LONG", "VERY_LONG"))] for aid in range(60)}
    out, next_id = [], 1000
    for k in range(n):
        out.append((T0 + k * 3600, [auction(a, *v[:2], v[2], v[3]) for a, v in sorted(live.items())]))
        for aid in list(live):
            r = rng.random()
            if r < 0.15:
                del live[aid]
            elif r < 0.25 and live[aid][2] > 1:
                live[aid][2] -= 1
        for _ in range(8):
            live[next_id] = [rng.choice((7, 9, 3371)), rng.randint(5, 15) * 1000, rng.randint(1, 5), "VERY_LONG"]
            next_id += 1
    return out


def add_recipes(st):
    st.save_recipe(1, "Cerulean Dye", "Alchemy", "Dyes", 9, 1, {7: 2, 3371: 1})
    st.save_recipe(2, "Other Thing", "Alchemy", "Dyes", 8, 1, {7: 1})
    st.save_item(3371, {"name": "Empty Vial", "purchase_price": 20})
    st.db.commit()


def views(db):
    """Everything the web app shows that sales and q25s feed into."""
    craft._cache.clear()
    craft._static.clear()
    out = [craft.heatmap(db, 110, h) for h in (2, 6, None)]
    out.append(craft.heatmap(db, 110, None, at=T0 + 7200))
    out += [craft.item_detail(db, 110, i, None) for i in (7, 9, 3371)]
    craft._cache.clear()
    return out


class EgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.sqlite"))
        add_recipes(self.store)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_unchanged_round_reads_no_snapshot(self):
        snap = [auction(i, 7, 1000, 5) for i in range(3)]
        self.assertIsNotNone(ingest(self.store, 110, snap, 1000))
        with mock.patch.object(Store, "previous_snapshot", side_effect=AssertionError("read")):
            self.assertIsNone(ingest(self.store, 110, list(snap), 1600))
        # A change still saves (and reads the previous snapshot once, for sales).
        snap[0] = auction(0, 7, 900, 5)
        with mock.patch.object(Store, "previous_snapshot", wraps=self.store.previous_snapshot) as prev:
            self.assertIsNotNone(ingest(self.store, 110, snap, 2200))
        self.assertEqual(prev.call_count, 1)
        self.assertEqual(self.store.latest_ts(110), 2200)

    def test_summaries_give_the_same_views_as_raw_listings(self):
        for ts, snap in snapshots():
            ingest(self.store, 110, snap, ts)
        self.assertEqual(summary_times(self.store.db, 110), {T0 + k * 3600 for k in range(5)})
        with mock.patch("fah.craft.snapshot_listings", side_effect=AssertionError("blob read")):
            fast = views(self.store.db)
        self.store.db.execute("DELETE FROM snapshot_summary")
        self.store.db.commit()
        self.assertEqual(fast, views(self.store.db))
        self.assertTrue(fast[2]["tiles"])  # the data does produce tiles

    def test_backfill_older_snapshots(self):
        rows = [(110, ts, a["id"], a["item"]["id"], str(a["item"]["id"]), a["quantity"], a["unit_price"],
                 a["time_left"]) for ts, snap in snapshots(seed=2) for a in snap]
        add_listing_rows(self.store.db, rows)
        self.store.db.commit()
        slow = views(self.store.db)
        self.assertEqual(backfill_summaries(self.store, 110), 5)
        self.assertEqual(backfill_summaries(self.store, 110), 0)
        with mock.patch("fah.craft.snapshot_listings", side_effect=AssertionError("blob read")):
            self.assertEqual(views(self.store.db), slow)

    def test_prices_kept_shorter_than_listings(self):
        for ts, snap in snapshots():
            ingest(self.store, 110, snap, ts)
        last = T0 + 4 * 3600
        self.store.prune(24, now=last, prices_hours=2)
        price_ts = [r[0] for r in self.store.db.execute("SELECT DISTINCT ts FROM prices ORDER BY 1")]
        self.assertEqual(price_ts, [last - 7200, last - 3600, last])
        self.assertEqual(len(summary_times(self.store.db, 110)), 5)  # listings untouched
        self.store.prune(24, now=last + 10 * 3600, prices_hours=2)  # newest always kept
        self.assertEqual([r[0] for r in self.store.db.execute("SELECT DISTINCT ts FROM prices")], [last])

    def test_hosted_api_responses_are_cdn_cacheable(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from fah.web import make_handler
        for ts, snap in snapshots():
            ingest(self.store, 110, snap, ts)
        path = os.path.join(self.tmp.name, "t.sqlite")
        for hosted, want in ((True, "s-maxage=300"), (False, "no-store")):
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(path, 110, collect_endpoint=hosted))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                with urllib.request.urlopen(base + "/api/heatmap?hours=2") as r:
                    self.assertIn(want, r.headers["Cache-Control"])
                with urllib.request.urlopen(base + "/api/status") as r:
                    self.assertEqual(r.headers["Cache-Control"], "no-store")  # never cached
            finally:
                srv.shutdown()
                srv.server_close()


@unittest.skipUnless(URL.startswith(("postgres://", "postgresql://")), "set FAH_TEST_PG to run")
class PostgresEgressTests(unittest.TestCase):
    def test_summaries_and_base64_reads(self):
        st = Store(URL)
        try:
            for t in ("prices", "auction_items", "items", "recipes", "meta", "archive", "snapshot_summary"):
                st.db.execute(f"DELETE FROM {t}")
            add_recipes(st)
            for ts, snap in snapshots(seed=3):
                ingest(st, 110, snap, ts)
            with mock.patch("fah.craft.snapshot_listings", side_effect=AssertionError("blob read")):
                fast = views(st.db)
            st.db.execute("DELETE FROM snapshot_summary")
            st.db.commit()
            self.assertEqual(fast, views(st.db))  # recomputed from base64-read blobs
            self.assertEqual(backfill_summaries(st, 110), 5)
            self.assertEqual(views(st.db), fast)
        finally:
            st.db.close()


if __name__ == "__main__":
    unittest.main()
