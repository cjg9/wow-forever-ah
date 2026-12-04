"""The same storage and web paths on Postgres (the hosted setup).

Runs only when FAH_TEST_PG is a Postgres URL to a scratch database, e.g.
FAH_TEST_PG=postgresql://postgres@127.0.0.1:5433/fahtest?sslmode=disable
Every table is emptied first.
"""

import json
import os
import threading
import time
import unittest
import urllib.request

from fah.pipeline import ingest
from fah.store import Store, add_listing_rows, item_listings, snapshot_times

URL = os.environ.get("FAH_TEST_PG", "")


def auction(aid, item, unit, qty=1, tl="VERY_LONG"):
    return {"id": aid, "item": {"id": item}, "quantity": qty, "unit_price": unit, "time_left": tl}


@unittest.skipUnless(URL.startswith(("postgres://", "postgresql://")), "set FAH_TEST_PG to run")
class PostgresTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(URL)
        for t in ("prices", "auction_items", "items", "recipes", "meta", "archive", "snapshot_summary",
                  "market_state", "market_hours"):
            self.store.db.execute(f"DELETE FROM {t}")
        self.store.db.commit()

    def tearDown(self):
        self.store.db.close()

    def test_ingest_prune_and_readers(self):
        for k, ts in enumerate((0, 50_000, 90_000, 100_000)):
            ingest(self.store, 110, [auction(k, 7, 1000 + k, 5), auction(100 + k, 8, 20, 2)], ts)
        self.assertEqual(snapshot_times(self.store.db, 110), [0, 50_000, 90_000, 100_000])
        self.assertEqual(self.store.prune(24, now=100_000), 1)
        self.assertEqual(snapshot_times(self.store.db, 110), [50_000, 90_000, 100_000])
        self.assertEqual(sorted(item_listings(self.store.db, 110, 7, 0, 10**6)),
                         [(50_000, 1001, 5), (90_000, 1002, 5), (100_000, 1003, 5)])
        ts, prev = self.store.previous_snapshot(110)
        self.assertEqual((ts, prev[3][4]), (100_000, 1003))
        self.assertEqual(self.store.latest(110)["7"]["min_price"], 1003)
        self.store.save_item(7, {"name": {"en_US": "Widget"}, "sell_price": 3})
        self.store.save_item(7, {"name": {"en_US": "Widget 2"}, "sell_price": 4})  # upsert
        self.store.save_item(9, None)
        self.assertEqual(self.store.names(), {7: "Widget 2"})
        self.assertEqual(self.store.item(9)["missing"], 1)
        self.store.set_meta("x", 5)
        self.store.set_meta("x", 6)
        self.assertEqual(self.store.get_meta("x"), "6")

    def test_archive_on_postgres(self):
        from fah.store import archive_listings, archive_times, snapshot_listings
        # An existing database from before the archive gets the table on next open.
        self.store.db.execute("DROP TABLE archive")
        self.store.db.commit()
        self.store.db.close()
        self.store = Store(URL)
        day, expected = 86400, {}
        for ts, auctions in ((day + 10, [auction(1, 7, 100, 5), auction(2, 8, 20, 2)]),
                             (day + 3610, [auction(1, 7, 100, 4), auction(3, 9, 7)]),
                             (2 * day + 10, [auction(3, 9, 7)])):
            ingest(self.store, 110, auctions, ts, archive=True)
            expected[ts] = sorted(snapshot_listings(self.store.db, 110, ts), key=lambda r: r[1])
        self.assertEqual([k for (k,) in self.store.db.execute("SELECT kind FROM archive ORDER BY ts")],
                         ["full", "delta", "full"])
        for ts in expected:
            self.assertEqual([tuple(r) for r in archive_listings(self.store.db, 110, ts)],
                             [tuple(r) for r in expected[ts]])
        self.assertEqual(self.store.prune_archive(7, now=8 * day + 3611), 2)
        self.assertEqual(archive_times(self.store.db, 110), [2 * day + 10])

    def test_web_endpoints_and_collect(self):
        st = self.store
        st.save_item(9, {"name": "Cerulean Dye"})
        st.save_item(3371, {"name": "Empty Vial", "purchase_price": 20})
        st.save_recipe(1, "Cerulean Dye", "Alchemy", "Dyes", 9, 1, {7: 2, 3371: 1})
        st.db.commit()
        add_listing_rows(st.db, [
            (110, 0, 1, 9, "9", 1, 12000, "LONG"), (110, 0, 2, 9, "9", 1, 13000, "LONG"),
            (110, 0, 3, 7, "7", 5, 5000, "VERY_LONG"), (110, 0, 4, 3371, "3371", 20, 5, "LONG"),
            (110, 3600, 2, 9, "9", 1, 13000, "LONG"), (110, 3600, 3, 7, "7", 3, 5000, "VERY_LONG")])
        st.db.commit()
        from http.server import ThreadingHTTPServer
        from fah import craft
        from fah.web import make_handler
        craft._cache.clear()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(URL, 110, collect_endpoint=True))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        get = lambda p: json.loads(urllib.request.urlopen(base + p).read())  # noqa: E731
        hm = get("/api/heatmap?hours=2")
        (t,) = hm["tiles"]
        self.assertEqual((t["name"], t["units"], t["sale_median"]), ("Cerulean Dye", 1, 12000))
        self.assertEqual(get("/api/search?q=cerul")[0]["id"], 9)
        self.assertEqual(len(get("/api/history?item=9")["snapshots"]), 2)
        self.assertEqual(get("/api/status")["snapshots"], 2)
        self.assertIsNone(get("/api/plan?item=9&gold=100")["error"])

        from fah import service

        class Client:
            def houses(self):
                return [{"id": 110, "name": "Alliance"}]
            def item_auctions(self, hid):
                return [auction(50, 9, 13000)]
            def commodities(self, hid):
                return []
            def item(self, iid):
                return {"name": {"en_US": f"I{iid}"}}

        out = service.collect_once(URL, 110, client=Client())
        self.assertTrue(out["ran"], out)
        # The new snapshot is saved, and the test's 1970 snapshots fall outside 24 hours.
        (ts,) = snapshot_times(st.db, 110)
        self.assertGreater(ts, time.time() - 600)
        again = service.collect_once(URL, 110, client=Client())
        self.assertFalse(again["ran"])            # throttled: at most one round per 10 min
        self.assertIn("collect_done", get("/api/status")["collector"])
        # The throttle is per database: a round that started 11 minutes ago allows a new one.
        st.set_meta("collect_started", int(time.time()) - 660)
        self.assertTrue(service.collect_once(URL, 110, client=Client())["ran"])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(URL.startswith(("postgres://", "postgresql://")), "set FAH_TEST_PG to run")
class PostgresMarketTests(unittest.TestCase):
    def test_market_state_upserts_and_reads(self):
        from fah import market
        store = Store(URL)
        for t in ("market_state", "market_hours", "meta", "archive", "auction_items", "prices", "snapshot_summary"):
            store.db.execute(f"DELETE FROM {t}")
        store.db.commit()
        t = market.EPOCH + 86400
        ingest(store, 110, [auction(i, 7, 100 + i) for i in range(1, 7)], t, archive=True)
        ingest(store, 110, [auction(i, 7, 100 + i) for i in range(2, 7)], t + 3600, archive=True)
        ingest(store, 110, [auction(i, 7, 100 + i) for i in range(3, 7)], t + 7200, archive=True)
        o = market.outlook(store.db, 110, [7])[7]
        self.assertEqual((o["events_total"], o["floor"], o["units"]), (2, 103, 4))
        self.assertAlmostEqual(o["sold_per_day"], 24.0, places=0)
        store.db.execute("DELETE FROM market_state")
        store.db.execute("DELETE FROM market_hours")
        self.assertEqual(market.backfill_day(store.db, 110, t + 7200, 0), (2, t + 7200))
        self.assertEqual(market.outlook(store.db, 110, [7])[7]["events_total"], 2)
        store.db.close()
