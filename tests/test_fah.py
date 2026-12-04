import io
import json
import os
import tempfile
import unittest
from unittest import mock

from fah.config import Config, load_config
from fah.opportunities import find_crafts, find_cross_house, find_flips, find_vendor_flips
from fah.pipeline import analyze, ingest
from fah.report import gold, shopping_list
from fah.stats import estimate_sales, item_key, market_value, normalize, summarize
from fah.store import add_listing_rows
from fah.store import Store


def auction(aid, item, unit, qty=1, tl="VERY_LONG", commodity=True):
    a = {"id": aid, "item": {"id": item}, "quantity": qty, "time_left": tl}
    if commodity:
        a["unit_price"] = unit
    else:
        a["buyout"] = unit * qty
    return a


def cfg(**kw):
    c = Config(min_profit_copper=100, min_margin=0.1)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class StatsTests(unittest.TestCase):
    def test_gold_format(self):
        self.assertEqual(gold(1234567), "123g 45s")
        self.assertEqual(gold(4501), "45s 01c")
        self.assertEqual(gold(7), "7c")
        self.assertEqual(gold(-20000), "-2g 00s")

    def test_item_key_separates_suffixes(self):
        self.assertEqual(item_key({"id": 5}), "5")
        self.assertEqual(item_key({"id": 5, "bonus_lists": [9, 3]}), "5:3-9")
        self.assertNotEqual(item_key({"id": 5, "modifiers": [{"type": 6, "value": 1}]}),
                            item_key({"id": 5, "modifiers": [{"type": 6, "value": 2}]}))

    def test_normalize_buyout_and_bid_only(self):
        ls = normalize([
            {"id": 1, "item": {"id": 9}, "quantity": 4, "buyout": 400, "time_left": "LONG"},
            {"id": 2, "item": {"id": 9}, "quantity": 1, "bid": 50, "time_left": "LONG"},
            {"id": 3, "item": {"id": 9}, "quantity": 2, "unit_price": 70, "time_left": "LONG"},
        ])
        self.assertEqual([l.unit_price for l in ls], [100, 0, 70])

    def test_market_value_ignores_high_wall(self):
        ladder = [(100, 10), (105, 10), (110, 10), (5000, 100)]
        self.assertTrue(100 <= market_value(ladder) <= 110)

    def test_market_value_weights_quantity(self):
        # One cheap single shouldn't define the price of 200 units.
        self.assertGreater(market_value([(10, 1), (100, 200)]), 90)

    def test_summarize(self):
        st = summarize(normalize([auction(1, 7, 100, 5), auction(2, 7, 200, 5)]))["7"]
        self.assertEqual((st.listings, st.quantity, st.min_price), (2, 10, 100))

    def test_estimate_sales(self):
        prev = {1: ("7", 5, "VERY_LONG"), 2: ("7", 3, "SHORT"), 3: ("8", 1, "LONG")}
        cur = normalize([auction(3, 8, 10)])
        sales = estimate_sales(prev, cur, 1.0)
        self.assertEqual(sales, {"7": 5 * 24.0})  # SHORT listing may have expired
        self.assertEqual(estimate_sales(prev, cur, 12), {})


class OpportunityTests(unittest.TestCase):
    def test_flip_found_and_sized(self):
        stats = summarize(normalize(
            [auction(1, 7, 300, 2)] + [auction(10 + i, 7, 1000 + i, 5) for i in range(10)]))
        opps = find_flips(111, stats, {}, cfg())
        self.assertEqual(len(opps), 1)
        o = opps[0]
        self.assertEqual((o.units, o.max_buy_price), (2, 300))
        self.assertLess(o.sell_price, 1000)  # undercuts the next listing
        self.assertAlmostEqual(o.net, int(2 * o.sell_price * 0.95), delta=1)

    def test_no_flip_in_tight_market(self):
        stats = summarize(normalize([auction(i, 7, 1000 + i, 5) for i in range(10)]))
        self.assertEqual(find_flips(111, stats, {}, cfg()), [])

    def test_flip_respects_sales_cap(self):
        hist = {"7": {"hist_market": 1000, "samples": 10, "sold_per_day": 2, "avg_qty": 75}}
        wall = [auction(10 + i, 7, 1000, 5) for i in range(5)]
        # 4 cheap units fit inside 3 days of sales (6): flip them all.
        stats = summarize(normalize([auction(1, 7, 100, 4)] + wall))
        self.assertEqual(find_flips(111, stats, hist, cfg())[0].units, 4)
        # 50 cheap units: we could only buy 6, and the other 44 would undercut us.
        stats = summarize(normalize([auction(1, 7, 100, 50)] + wall))
        self.assertEqual(find_flips(111, stats, hist, cfg()), [])

    def test_vendor_flip(self):
        stats = summarize(normalize([auction(1, 7, 40, 10), auction(2, 7, 200, 10)]))
        o = find_vendor_flips(111, stats, {7: 100}, cfg(min_profit_copper=0))
        self.assertEqual((o[0].units, o[0].profit), (10, 600))

    def test_cross_house_same_ruleset_only(self):
        cheap = summarize(normalize([auction(i, 7, 100, 5) for i in range(5)]))
        dear = summarize(normalize([auction(i, 7, 500, 5) for i in range(5)]))
        c = cfg(allow_alliance_horde=True)
        o = find_cross_house({111: cheap, 114: dear}, {}, c)
        self.assertTrue(any(x.buy_house == 111 and x.sell_house == 114 for x in o))
        self.assertEqual(find_cross_house({111: cheap, 113: dear}, {}, c), [])  # Normal vs PvP

    def test_blackwater_cut_is_higher(self):
        c = Config()
        self.assertEqual(c.cut_for(117), c.neutral_cut)
        self.assertEqual(c.cut_for(111), c.faction_cut)

    def test_craft(self):
        stats = summarize(normalize(
            [auction(i, 1, 100, 20) for i in range(3)] + [auction(10 + i, 2, 500, 5) for i in range(3)]))
        recipes = [{"name": "Thing", "product": 2, "yield": 1, "reagents": {"1": 2, "3": 1},
                    "vendor_reagents": {"3": 10}}]
        o = find_crafts(111, stats, {}, recipes, cfg())
        self.assertEqual(len(o), 1)
        self.assertEqual(o[0].cost, 5 * (2 * 100 + 10))

    def test_craft_skipped_when_reagent_missing(self):
        stats = summarize(normalize([auction(1, 2, 500, 5)]))
        recipes = [{"product": 2, "reagents": {"99": 1}}]
        self.assertEqual(find_crafts(111, stats, {}, recipes, cfg()), [])


class StoreAndPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "t.sqlite"))

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_history_and_sales_flow(self):
        t0 = 1_000_000
        snap1 = [auction(i, 7, 1000, 5) for i in range(10)]
        ingest(self.store, 111, snap1, t0)
        snap2 = snap1[3:] + [auction(99, 7, 200, 2)]  # 3 listings sold, one cheap appears
        ingest(self.store, 111, snap2, t0 + 3600)
        latest = self.store.latest(111)
        self.assertEqual(latest["7"]["est_sold_per_day"], 15 * 24)
        hist = self.store.history(111, 14, now=t0 + 3600)
        self.assertEqual(hist["7"]["samples"], 2)
        self.store.save_item(7, {"name": {"en_US": "Widget"}, "sell_price": 1})
        opps = analyze(self.store, cfg(), [111], now=t0 + 3600)
        self.assertEqual(opps[0].name, "Widget")
        self.assertEqual(opps[0].kind, "flip")
        self.assertIn("Widget", shopping_list(opps))

    def test_raw_auctions_table(self):
        ingest(self.store, 110, [auction(1, 7, 1000, 5), auction(2, 8, 50, 1)], 1000)
        ingest(self.store, 110, [auction(1, 7, 900, 5)], 2000)
        from fah.store import item_counts, item_listings, snapshot_times
        self.assertNotIn("auctions", {r[0] for r in self.store.db.execute("SELECT name FROM sqlite_master")})
        self.assertEqual(snapshot_times(self.store.db, 110), [1000, 2000])
        self.assertEqual(item_counts(self.store.db, 110, 1000), {7: (1, 5), 8: (1, 1)})
        self.assertEqual(sorted(item_listings(self.store.db, 110, 7, 0, 5000)),
                         [(1000, 1000, 5), (2000, 900, 5)])
        ts, prev = self.store.previous_snapshot(110)
        self.assertEqual((ts, prev[1][1], prev[1][4]), (2000, 5, 900))
        self.assertEqual(self.store.houses(), [110])

    def test_pack_round_trip(self):
        import json, zlib
        from fah.store import _unpack, pack_listings
        rows = [[30, "7", 2, 500, "LONG"], [10, "7:1:2", 1, 400, "VERY_LONG"], [20, "7", 5, 0, "ODD"]]
        self.assertEqual(_unpack(pack_listings(rows)), sorted(rows))
        # Format 1 blobs (plain zlib JSON rows) still read.
        self.assertEqual(_unpack(zlib.compress(json.dumps(rows).encode())), rows)

    def test_migrate_legacy_database(self):
        import json, sqlite3, zlib
        from fah.store import item_listings, snapshot_times
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        old = sqlite3.connect(tmp.name)
        old.executescript("""
            CREATE TABLE prices (house_id INTEGER, ts INTEGER, item_key TEXT, item_id INTEGER,
                listings INTEGER, quantity INTEGER, min_price INTEGER, p25 INTEGER,
                median_price INTEGER, market INTEGER, est_sold_per_day REAL,
                PRIMARY KEY (house_id, item_key, ts));
            CREATE INDEX prices_item ON prices(item_key, house_id, ts);
            CREATE TABLE auction_items (house_id INTEGER, ts INTEGER, item_id INTEGER,
                listings INTEGER, units INTEGER, data BLOB, PRIMARY KEY (house_id, ts, item_id));
            CREATE TABLE auctions (house_id INTEGER, ts INTEGER, auction_id INTEGER, item_id INTEGER,
                item_key TEXT, quantity INTEGER, unit_price INTEGER, time_left TEXT,
                PRIMARY KEY (house_id, ts, auction_id));
            CREATE TABLE last_snapshot (house_id INTEGER PRIMARY KEY, ts INTEGER, blob BLOB);
            INSERT INTO prices VALUES (110, 2000, '7', 7, 1, 5, 900, 900, 900, 900, 0);
            INSERT INTO auctions VALUES (110, 500, 3, 7, '7', 2, 700, 'LONG');
        """)
        old.execute("INSERT INTO auction_items VALUES (110, 2000, 7, 1, 5, ?)",
                    (zlib.compress(json.dumps([[1, "7", 5, 900, "LONG"]]).encode()),))
        old.commit()
        old.close()
        st = Store(tmp.name)
        tables = {r[0] for r in st.db.execute("SELECT name FROM sqlite_master")}
        self.assertFalse({"auctions", "last_snapshot", "prices_item"} & tables)
        self.assertIn("WITHOUT ROWID", st.db.execute(
            "SELECT sql FROM sqlite_master WHERE name='prices'").fetchone()[0])
        self.assertEqual(st.db.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        self.assertEqual(snapshot_times(st.db, 110), [500, 2000])
        self.assertEqual(sorted(item_listings(st.db, 110, 7, 0, 5000)), [(500, 700, 2), (2000, 900, 5)])
        self.assertEqual(st.db.execute("SELECT count(*) FROM auction_items "
                                       "WHERE substr(data,1,1)!=x'02'").fetchone()[0], 0)
        self.assertEqual(st.latest(110)["7"]["min_price"], 900)
        self.assertFalse(st.migrate())  # nothing left to do

    def test_prune_keeps_24_hours_and_latest(self):
        for k, ts in enumerate((0, 50_000, 90_000, 100_000)):
            ingest(self.store, 110, [auction(k, 7, 1000 + k, 5)], ts)
        from fah.store import snapshot_times
        self.assertEqual(self.store.prune(24, now=100_000), 1)   # cutoff 13,600
        self.assertEqual(snapshot_times(self.store.db, 110), [50_000, 90_000, 100_000])
        self.assertEqual(self.store.db.execute("SELECT min(ts) FROM prices").fetchone()[0], 50_000)
        # Collector stopped for days: everything is old, but the newest snapshot stays.
        self.assertEqual(self.store.prune(24, now=10**6), 2)
        self.assertEqual(snapshot_times(self.store.db, 110), [100_000])
        self.assertEqual(self.store.prune(0, now=10**7), 0)      # 0 keeps everything

    def test_archive_rebuilds_every_snapshot_and_keeps_7_days(self):
        from fah.store import archive_listings, archive_times, snapshot_listings
        day = 86400
        snaps = [  # (ts, auctions): same-day changes, a new day, a pet-style item key
            (10 * day + 100, [auction(1, 7, 100, 5), auction(2, 7, 120, 3), auction(3, 8, 50, 1, "SHORT")]),
            (10 * day + 3700, [auction(1, 7, 100, 4), auction(3, 8, 50, 1, "SHORT"), auction(4, 9, 999)]),
            (10 * day + 7300, [auction(4, 9, 999), auction(5, 7, 90, 2, "MEDIUM", commodity=False)]),
            (11 * day + 60, [auction(4, 9, 999), auction(6, 82800, 5000, 1, "LONG", commodity=False)]),
            (11 * day + 3660, [auction(6, 82800, 5000, 1, "LONG", commodity=False)]),
        ]
        snaps[3][1][1]["item"]["pet_species_id"] = 42
        snaps[4][1][0]["item"]["pet_species_id"] = 42
        expected = {}
        for ts, auctions in snaps:
            ingest(self.store, 110, auctions, ts, archive=True)
            expected[ts] = sorted(snapshot_listings(self.store.db, 110, ts), key=lambda r: r[1])
        kinds = [k for (k,) in self.store.db.execute("SELECT kind FROM archive ORDER BY ts")]
        self.assertEqual(kinds, ["full", "delta", "delta", "full", "delta"])
        self.assertEqual(archive_times(self.store.db, 110), [ts for ts, _ in snaps])
        for ts, _ in snaps:
            self.assertEqual([tuple(r) for r in archive_listings(self.store.db, 110, ts)],
                             [tuple(r) for r in expected[ts]], ts)
        # Unchanged data is not archived again.
        self.assertIsNone(ingest(self.store, 110, snaps[-1][1], 11 * day + 7000, archive=True))
        self.assertEqual(len(archive_times(self.store.db, 110)), 5)
        # A day goes only once all of it is past the cutoff; the latest day always stays.
        self.assertEqual(self.store.prune_archive(7, now=17 * day + 7300), 0)
        self.assertEqual(self.store.prune_archive(7, now=17 * day + 7301), 3)
        self.assertEqual(archive_times(self.store.db, 110), [11 * day + 60, 11 * day + 3660])
        self.assertEqual(self.store.prune_archive(7, now=40 * day), 0)
        self.assertEqual(len(archive_listings(self.store.db, 110, 11 * day + 3660)), 1)
        # The app's own tables still keep only their retention.
        self.store.prune(24, now=11 * day + 3660)
        self.assertEqual(self.store.db.execute("SELECT count(DISTINCT ts) FROM auction_items").fetchone()[0], 4)

    def test_item_lookups_resume_and_record_misses(self):
        from fah.pipeline import lookup_items
        ingest(self.store, 110, [auction(i, 100 + i, 50, 1) for i in range(5)], 1000)

        class Client:
            calls = 0
            def item(self, iid):
                Client.calls += 1
                if Client.calls == 3:
                    raise RuntimeError("HTTP 429")
                return None if iid == 101 else {"name": {"en_US": f"I{iid}"}}

        c = Client()
        self.assertEqual(lookup_items(c, self.store, [110], 100, log=lambda *a: None), 2)
        self.assertEqual(lookup_items(c, self.store, [110], 100, log=lambda *a: None), 3)
        rows = dict(self.store.db.execute("SELECT item_id, missing FROM items"))
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[101], 1)
        self.assertEqual(lookup_items(c, self.store, [110], 100, log=lambda *a: None), 0)

    def test_item_lookups_parallel(self):
        from fah.pipeline import lookup_items
        ingest(self.store, 110, [auction(i, 200 + i, 50, 1) for i in range(50)], 1000)

        class Client:
            def item(self, iid):
                return None if iid % 10 == 0 else {"name": {"en_US": f"I{iid}"}}

        self.assertEqual(lookup_items(Client(), self.store, [110], 1000, log=lambda *a: None,
                                      workers=8), 50)
        names = self.store.names()
        self.assertEqual(len(names), 45)
        self.assertEqual(names[201], "I201")

    def test_unchanged_snapshot_not_saved(self):
        snap = [auction(i, 7, 1000, 5) for i in range(3)]
        self.assertIsNotNone(ingest(self.store, 110, snap, 1000))
        self.assertIsNone(ingest(self.store, 110, list(snap), 1060))
        self.assertEqual(self.store.latest_ts(110), 1000)
        snap[0] = auction(0, 7, 900, 5)  # a price change counts as new data
        self.assertIsNotNone(ingest(self.store, 110, snap, 1120))
        self.assertEqual(self.store.latest_ts(110), 1120)

    def test_missing_item_cached(self):
        self.store.save_item(5, None)
        self.assertEqual(self.store.item(5)["missing"], 1)


class ConfigAndApiTests(unittest.TestCase):
    def test_env_overrides_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('[api]\nregion = "eu"\nclient_id = "file"\n[economy]\nneutral_cut = 0.2\n'
                    '[house_names]\n"999" = ["Goblin", "Test"]\n')
        try:
            with mock.patch.dict(os.environ, {"BLIZZARD_CLIENT_ID": "env"}, clear=False):
                c = load_config(f.name)
            self.assertEqual((c.client_id, c.region, c.neutral_cut), ("env", "eu", 0.2))
            self.assertEqual(c.label(999), "Goblin Test (999)")
        finally:
            os.unlink(f.name)

    def test_api_paths_and_namespace(self):
        from fah.api import ForeverClient
        calls = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            calls.append(url)
            if "oauth" in url:
                body = {"access_token": "tok", "expires_in": 86400}
            elif url.split("?")[0].endswith("/auctions/"):
                body = {"auctions": [{"id": 111, "name": "Alliance"}]}
            else:
                body = {"auctions": [auction(1, 7, 10)]}
            return io.BytesIO(json.dumps(body).encode())

        c = ForeverClient(Config(client_id="a", client_secret="b", region="eu"))
        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(c.houses()[0]["id"], 111)
            self.assertEqual(len(c.commodities(111)), 1)
        self.assertIn("https://eu.api.blizzard.com/data/wow/ruleset/2/auctions/?", calls[1])
        self.assertIn("namespace=dynamic-forever-eu", calls[1])
        self.assertIn("/data/wow/ruleset/2/auctions/111/commodities?", calls[2])


if __name__ == "__main__":
    unittest.main()



class DotenvTest(unittest.TestCase):
    def test_skips_blanks_and_keeps_existing(self):
        from fah.config import load_dotenv
        with tempfile.TemporaryDirectory() as d:
            env = os.path.join(d, ".env")
            with open(env, "w") as f:
                f.write('BLIZZARD_CLIENT_ID=\nexport FAH_X="abc"\n# c\nFAH_Y=keep\n')
            clean = {k: v for k, v in os.environ.items() if k not in ("BLIZZARD_CLIENT_ID", "FAH_X")}
            clean["FAH_Y"] = "env"
            with mock.patch.dict(os.environ, clean, clear=True):
                load_dotenv(env)
                self.assertNotIn("BLIZZARD_CLIENT_ID", os.environ)
                self.assertEqual(os.environ["FAH_X"], "abc")
                self.assertEqual(os.environ["FAH_Y"], "env")


class CrossHouseSanityTest(unittest.TestCase):
    def _stats(self, ladder):
        from fah.stats import ItemStats, market_value
        st = ItemStats("1", 1, len(ladder), sum(q for _, q in ladder))
        st.ladder, st.min_price, st.market = ladder, ladder[0][0], market_value(ladder)
        return st

    def test_placeholder_price_and_faction_rules(self):
        cfg = Config(min_profit_copper=100, min_margin=0.1)
        cheap = self._stats([(100, 5)])
        normal = self._stats([(150, 5)])
        troll = self._stats([(99999999999, 1)])
        # Alliance 111 cheap, Horde 114 normal, Blackwater 117 at a placeholder price.
        opps = find_cross_house({111: {"1": cheap}, 114: {"1": normal}, 117: {"1": troll}}, {}, cfg)
        self.assertEqual(opps, [])  # 117 is a troll price; 111 -> 114 is cross-faction
        cfg.allow_alliance_horde = True
        opps = find_cross_house({111: {"1": cheap}, 114: {"1": self._stats([(400, 5)])}}, {}, cfg)
        self.assertEqual([(o.buy_house, o.sell_house) for o in opps], [(111, 114)])
        self.assertLessEqual(opps[0].units, 5)  # capped at what the target house holds


class WebTests(unittest.TestCase):
    def test_lower_half_median_by_unit_and_listing(self):
        from fah.web import lower_half_median
        # 10 units: 1,2,3,4,5 | 6..10 -> lower half median is 3
        self.assertEqual(lower_half_median([(p, 1) for p in range(10, 0, -1)]), 3)
        # 4 units -> lower half [1, 2] -> 1.5
        self.assertEqual(lower_half_median([(1, 1), (2, 1), (3, 1), (4, 1)]), 1.5)
        # A cheap stack of 8 dominates when weighting by unit, not by listing.
        lst = [(100, 8), (500, 1), (600, 1), (700, 1)]
        self.assertEqual(lower_half_median(lst, "unit"), 100)
        self.assertEqual(lower_half_median([(p, 1) for p, _ in lst], "listing"), 300)
        self.assertEqual(lower_half_median([(42, 1)]), 42)          # single listing
        self.assertIsNone(lower_half_median([(0, 5)]))              # bid-only ignored
        self.assertIsNone(lower_half_median([]))

    def _store(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        st = Store(tmp.name)
        st.save_item(5, {"name": "Cerulean Dye"})
        rows = []
        for i, ts in enumerate((1000, 4600, 8200)):
            rows += [(110, ts, i * 10 + 1, 5, "5", 4, 100 + i, "LONG"),
                     (110, ts, i * 10 + 2, 5, "5", 4, 300, "LONG"),
                     (110, ts, i * 10 + 3, 7, "7", 1, 50, "LONG")]
        rows.append((110, 8200, 99, 5, "5", 1, 0, "LONG"))  # bid-only, ignored
        rows.append((111, 8200, 98, 5, "5", 1, 1, "LONG"))  # other house, ignored
        add_listing_rows(st.db, rows)
        st.db.commit()
        st.db.close()
        return tmp.name

    def test_series_search_and_gaps(self):
        from fah.web import connect, search, series, status
        db = connect(self._store())
        s = series(db, 110, 5)  # all data by default
        self.assertEqual([p["ts"] for p in s["points"]], [1000, 4600, 8200])
        self.assertEqual([p["q25"] for p in s["points"]], [100, 101, 102])
        self.assertEqual(s["points"][0]["listing_groups"], [[100, 4, 1], [300, 4, 1]])
        self.assertEqual(s["points"][-1]["listings"], 2)
        self.assertEqual(series(db, 110, 5, hours=1)["points"][0]["ts"], 4600)  # window ends at latest
        gap = series(db, 110, 12345)
        self.assertEqual([p["q25"] for p in gap["points"]], [None, None, None])
        self.assertEqual(status(db, 110)["snapshots"], 3)
        self.assertEqual(search(db, 110, "cerul")[0]["id"], 5)
        self.assertEqual(search(db, 110, "5"), [])  # names only, never ids
        self.assertEqual([r["id"] for r in search(db, 110, "")], [5])  # unnamed item 7 left out
        db.close()

    def test_item_history(self):
        from fah.craft import item_history
        from fah.web import connect
        db = connect(self._store())
        h = item_history(db, 110, 5)
        self.assertEqual([s["q25"] for s in h["snapshots"]], [100, 101, 102])
        self.assertEqual([s["listings"] for s in h["snapshots"]], [2, 2, 2])   # bid-only left out
        # Both LONG listings vanished within an hour each time, but a new 4-stack at 300
        # replaced the one at 300: a relist. Only the 4 @ low sold.
        self.assertEqual([(x["start"], x["end"]) for x in h["hours"]], [(1000, 4600), (4600, 8200)])
        self.assertEqual([x["units_sold"] for x in h["hours"]], [4, 4])
        self.assertEqual([x["sale_median"] for x in h["hours"]], [100, 101])
        self.assertEqual(item_history(db, 110, 5, hours=1)["start"], 4600)
        none = item_history(db, 110, 12345)
        self.assertEqual([s["q25"] for s in none["snapshots"]], [None, None, None])
        self.assertEqual([x["units_sold"] for x in none["hours"]], [0, 0])
        db.close()

    def test_http_endpoints(self):
        import threading, urllib.error, urllib.request
        from http.server import ThreadingHTTPServer
        from fah.web import make_handler
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self._store(), 110))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        self.assertIn(b"Crafting heatmap", urllib.request.urlopen(base + "/").read())
        self.assertIn(b"price graphs", urllib.request.urlopen(base + "/chart").read())
        hm = json.loads(urllib.request.urlopen(base + "/api/heatmap?hours=2").read())
        self.assertEqual(hm["recipes"], 0)
        item = json.loads(urllib.request.urlopen(base + "/api/item?item=5").read())
        self.assertEqual((item["name"], item["crafts"]), ("Cerulean Dye", []))
        hist = json.loads(urllib.request.urlopen(base + "/api/history?item=5").read())
        self.assertEqual(len(hist["snapshots"]), 3)
        data = json.loads(urllib.request.urlopen(base + "/api/series?item=5&weight=listing").read())
        self.assertEqual(data["points"][0]["q25"], 100)
        data = json.loads(urllib.request.urlopen(base + "/api/series?item=5&hours=1").read())
        self.assertEqual(len(data["points"]), 2)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/api/series?item=abc")
        self.assertEqual(urllib.request.urlopen(base + "/healthz").read(), b"ok")
        import gzip
        req = urllib.request.Request(base + "/", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.headers["Content-Encoding"], "gzip")
            self.assertIn(b"Crafting heatmap", gzip.decompress(r.read()))


class CollectTimingTests(unittest.TestCase):
    def test_collect_loop_saves_prunes_and_reports(self):
        import time
        from fah.service import STATE, collect_loop
        from fah.store import snapshot_times
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = cfg()
        c.db_path = os.path.join(tmp.name, "live.sqlite")
        st = Store(c.db_path)
        ingest(st, 110, [auction(1, 7, 500, 1)], int(time.time()) - 30 * 3600)  # 30h old
        st.db.close()

        class Client:
            def houses(self):
                return [{"id": 110, "name": "Alliance"}]
            def item_auctions(self, hid):
                return [auction(2, 7, 600, 1)]
            def commodities(self, hid):
                return []
            def item(self, iid):
                return {"name": {"en_US": "Widget"}}

        lines = []
        collect_loop(c, [110], 60, rounds=1, out=lines.append, client=Client())
        self.assertEqual(len(lines), 1)
        self.assertIn("dropped 1 snapshot", lines[0])
        st = Store(c.db_path)
        self.assertEqual(len(snapshot_times(st.db, 110)), 1)
        self.assertEqual(st.names()[7], "Widget")
        st.db.close()
        self.assertEqual((STATE["rounds"], STATE["running"]), (1, False))

    def test_env_deploy_settings(self):
        env = {"FAH_DB": "/data/x.sqlite", "FAH_HOUSES": "110,111", "FAH_RETENTION_HOURS": "12",
               "FAH_COLLECT_MINUTES": "30"}
        with mock.patch.dict(os.environ, env, clear=False):
            c = load_config("/nonexistent.toml")
        self.assertEqual((c.db_path, c.houses, c.retention_hours, c.collect_minutes),
                         ("/data/x.sqlite", [110, 111], 12.0, 30))

    def test_wait_until_reports_clock_jumps(self):
        import fah.service as cli
        clock = [1000.0]
        real_time, real_sleep = cli.time.time, cli.time.sleep

        def fake_sleep(s):
            clock[0] += s + (3600 if clock[0] < 1001 else 0)  # first nap: the PC sleeps an hour

        cli.time.time, cli.time.sleep = (lambda: clock[0]), fake_sleep
        try:
            jump = cli.wait_until(1600)
        finally:
            cli.time.time, cli.time.sleep = real_time, real_sleep
        self.assertGreaterEqual(clock[0], 1600)
        self.assertLess(clock[0], 1000 + 30 + 3600 + 1)  # no extra 10 min wait after waking
        self.assertEqual(jump, 3600)



class CraftTests(unittest.TestCase):
    def test_sales_between_respects_time_left(self):
        from fah.craft import sales_between
        prev = {1: (5, 10, 100, "LONG"), 2: (5, 4, 200, "SHORT"), 3: (5, 6, 300, "VERY_LONG"),
                4: (5, 3, 150, "MEDIUM"), 5: (6, 1, 0, "LONG")}
        cur = {3: 2}  # 4 of auction 3's stack were bought
        self.assertEqual(sales_between(prev, cur, 1.0), {5: {100: 10, 300: 4}})   # MEDIUM may have expired in 1h
        self.assertEqual(sales_between(prev, cur, 0.4), {5: {100: 10, 300: 4, 150: 3}})
        self.assertEqual(sales_between(prev, cur, 3.0), {5: {300: 4}})          # only VERY_LONG is safe

    def test_medians(self):
        from fah.craft import lower_half_median, weighted_median
        self.assertEqual(weighted_median({100: 1, 200: 1, 900: 1}), 200)
        self.assertEqual(weighted_median({100: 3, 200: 1}), 100)
        self.assertEqual(weighted_median({100: 1, 200: 1}), 150)
        from fah.craft import weighted_mean
        self.assertEqual(weighted_mean({100: 3, 200: 1}), 125)   # units weighted: 500 / 4
        self.assertIsNone(weighted_mean({}))
        self.assertEqual(lower_half_median({p: 1 for p in range(1, 11)}), 3)

    def test_parse_recipe(self):
        from fah.recipes import parse_recipe
        r = {"name": "Cerulean Dye", "crafted_item": {"id": 9, "name": "Cerulean Dye"},
             "crafted_quantity": {"minimum": 1, "maximum": 3},
             "reagents": [{"reagent": {"id": 7, "name": "Frilled Lichen"}, "quantity": 2},
                          {"reagent": {"id": 3371, "name": "Empty Vial"}, "quantity": 1}]}
        p = parse_recipe(r)
        self.assertEqual((p["product"], p["yield"], p["reagents"]), (9, 2.0, {7: 2, 3371: 1}))
        self.assertIsNone(parse_recipe({"name": "Enchant Boots", "reagents": []}))

    def test_heatmap_profit(self):
        from fah.craft import _cache, heatmap
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        st = Store(tmp.name)
        st.save_recipe(1, "Cerulean Dye", "Alchemy", "Dyes", 9, 1, {7: 2, 3371: 1})
        st.save_recipe(2, "Unsold Thing", "Alchemy", "Dyes", 8, 1, {7: 1})
        st.save_item(3371, {"name": "Empty Vial", "purchase_price": 20})
        rows = [  # snapshot 1 at t=0, snapshot 2 at t=3600
            (110, 0, 1, 9, "9", 1, 12000, "LONG"), (110, 0, 2, 9, "9", 1, 13000, "LONG"),
            (110, 0, 3, 7, "7", 5, 5000, "VERY_LONG"), (110, 0, 4, 3371, "3371", 20, 5, "LONG"),
            (110, 0, 5, 8, "8", 1, 900, "LONG"),
            (110, 3600, 2, 9, "9", 1, 13000, "LONG"), (110, 3600, 3, 7, "7", 3, 5000, "VERY_LONG"),
            (110, 3600, 5, 8, "8", 1, 900, "LONG")]
        add_listing_rows(st.db, rows)
        st.db.commit()
        _cache.clear()
        hm = heatmap(st.db, 110, 2)
        self.assertEqual((hm["pairs"], hm["no_sales"]), (1, 1))
        (t,) = hm["tiles"]
        self.assertEqual((t["units"], t["sale_median"]), (1, 12000))
        # 2 lichen at their 5000 mean sale + vial: sold at 5c on the AH, cheaper than the 20c vendor.
        self.assertEqual(t["unit_cost"], 10005)
        self.assertEqual({r["id"]: r["source"] for r in t["reagents"]}, {7: "sales", 3371: "sales"})
        # Net of the 5% AH cut: 12000 * 0.95 = 11400 received, minus 10005.
        self.assertEqual((t["sale_net"], t["profit"]), (11400, 1395))
        self.assertEqual([d for d in hm["deltas"]], [[0, 3600]])
        self.assertEqual(heatmap(st.db, 110, None, at=3600)["start"], 0)

        from fah.craft import item_detail
        d = item_detail(st.db, 110, 9, 2)
        self.assertEqual((d["units_sold"], d["listings_now"], d["min_now"]), (1, 1, 13000))
        self.assertEqual(d["crafts"][0]["profit"], 1395)
        lichen = item_detail(st.db, 110, 7, 2)  # not craftable, but a reagent
        self.assertEqual((lichen["crafts"], lichen["units_sold"]), ([], 2))
        self.assertEqual([u["product"] for u in lichen["used_in"]], [9, 8])  # by name
        unsold = item_detail(st.db, 110, 8, 2)  # craftable, no sales: priced from its listings
        self.assertEqual(unsold["crafts"][0]["sale_source"], "listings")

    def test_nested_crafting_paths(self):
        from fah.craft import Pricer
        # Free Action Potion (1) = Blackmouth Oil (2) + Stranglekelp (3) + vial (3371)
        # Blackmouth Oil (2) = 2 x Oily Blackmouth (4) + vial; also a cycle 5 <-> 6.
        recipes = [
            {"recipe_id": 1, "name": "Free Action Potion", "profession": "Alchemy", "category": "", "product": 1,
             "yield": 1, "reagents": {2: 2, 3: 1, 3371: 1}},
            {"recipe_id": 2, "name": "Blackmouth Oil", "profession": "Alchemy", "category": "", "product": 2,
             "yield": 2, "reagents": {4: 2, 3371: 1}},
            {"recipe_id": 3, "name": "A", "profession": "X", "category": "", "product": 5, "yield": 1, "reagents": {6: 1}},
            {"recipe_id": 4, "name": "B", "profession": "X", "category": "", "product": 6, "yield": 1, "reagents": {5: 1}},
            {"recipe_id": 5, "name": "Needs unknown", "profession": "X", "category": "", "product": 7, "yield": 1, "reagents": {99: 1}},
        ]
        p = Pricer.__new__(Pricer)
        p.names, p.vendor, p.listed = {}, {3371: 20}, {}
        p.sales = {1: {5000: 3}, 2: {400: 5}, 3: {100: 4}, 4: {50: 9}, 5: {1000: 1}}
        p.medians = {k: next(iter(v)) for k, v in p.sales.items()}
        p.recipes, p.by_product, p._memo = recipes, {}, {}
        for r in recipes:
            p.by_product.setdefault(r["product"], []).append(r)
        oil = p.acquire(2)
        # crafting 2 oil costs 2*50 + 20 = 120, so 60 each, cheaper than 400 on the AH
        self.assertEqual((oil["source"], oil["price"]), ("craft", 60))
        self.assertEqual(oil["buy"]["price"], 400)
        c = p.craft(recipes[0])
        self.assertEqual(c["unit_cost"], 2 * 60 + 100 + 20)
        self.assertEqual(c["profit"], 5000 * 0.95 - 240)  # after the AH cut
        self.assertEqual([r["source"] for r in c["reagents"]], ["craft", "sales", "vendor"])
        self.assertEqual(p.acquire(5)["source"], "sales")   # cycle 5 <-> 6 terminates
        six = p.acquire(6)  # not sold; crafted from 5, which is bought because 5 <- 6 is a cycle
        self.assertEqual((six["source"], six["price"]), ("craft", 1000))
        bad = p.craft(recipes[4])
        self.assertIsNone(bad["unit_cost"])
        self.assertEqual(bad["missing"], ["Item 99"])

    def test_hourly_window(self):
        from fah.craft import deltas, window
        times = [0, 3600, 7200, 10800]
        self.assertEqual(window(times, 2), [(3600, 7200), (7200, 10800)])
        self.assertEqual(window(times, None, at=7200), [(3600, 7200)])   # one delta
        self.assertEqual(window(times, None, at=7300), [(3600, 7200)])   # last pair ending by then
        self.assertEqual(window(times, None, at=0), [(0, 3600)])
        self.assertEqual(deltas(times, 2), [[3600, 7200], [7200, 10800]])

    def test_hour_buckets_merge_short_gaps(self):
        from fah.craft import deltas, hour_buckets, window
        H, M = 3600, 600
        # Live pattern: hourly snapshots, then a run of 10-minute changes, then hourly again.
        times = [0, H, H + M, H + 2 * M, H + 3 * M, H + 4 * M, H + 5 * M, 2 * H, 3 * H, 3 * H + M]
        spans = [[bk[0][0], bk[-1][1]] for bk in hour_buckets(times)]
        self.assertEqual(spans, [[0, H], [H, 2 * H], [2 * H, 3 * H], [3 * H, 3 * H + M]])  # last still filling
        self.assertEqual(deltas(times), spans)
        self.assertEqual(len(window(times, None, at=2 * H)), 6)        # the six 10-minute gaps together
        # A long gap after a short run closes the run early.
        self.assertEqual([[b[0][0], b[-1][1]] for b in hour_buckets([0, M, 2 * H])], [[0, M], [M, 2 * H]])

    def test_ladder_and_plan(self):
        from fah.craft import _cache, ladder_cost, plan
        self.assertEqual(ladder_cost([(10, 5), (12, 5), (50, 10)], 8), (110, 20))   # whole stacks
        self.assertEqual(ladder_cost([(10, 5)], 8), (None, 5))                       # not enough listed
        self.assertEqual(ladder_cost([(10, 5), (30, 5)], 8, vendor=20), (50 + 3 * 20, 10))  # rest from vendor
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        st = Store(tmp.name)
        # Potion (1) = 2 oil (2) + vial (3371, vendor 20); oil makes 2 from 3 fish (4).
        st.save_recipe(1, "Potion", "Alchemy", "", 1, 1, {2: 2, 3371: 1})
        st.save_recipe(2, "Oil", "Alchemy", "", 2, 2, {4: 3})
        rows = [(110, 0, 1, 1, "1", 1, 1000, "LONG"), (110, 0, 2, 2, "2", 1, 500, "LONG"),
                (110, 0, 3, 4, "4", 1, 10, "LONG"), (110, 3600, 4, 4, "4", 100, 10, "LONG")]
        add_listing_rows(st.db, rows)
        st.db.commit()
        _cache.clear()
        p = plan(st.db, 110, 1, 500, 2)
        # one potion: 2 oil = 1 oil craft = 3 fish (30) + vial 20 = 50 per craft
        self.assertEqual(p["one_craft_cost"], 50)
        self.assertEqual(p["crafts"], 10)               # 10 potions: 10 oil crafts (30 fish) + 10 vials = 500
        self.assertEqual(p["spend"], 500)
        self.assertEqual({b["name"]: b["units"] for b in p["buys"]}, {"Item 4": 30, "Item 3371": 10})
        self.assertEqual(p["steps"][0]["crafts"], 10)
        self.assertEqual((p["revenue"], p["profit"]), (9500, 9000))  # 10 x 1000, less the 5% cut
        n = plan(st.db, 110, 1, None, 2, count=15)  # target a number of potions instead of gold
        self.assertEqual((n["mode"], n["crafts"], n["made"], n["spend"], n["leftover"]),
                         ("count", 15, 15, 750, None))
        self.assertEqual({b["name"]: b["units"] for b in n["buys"]}, {"Item 4": 45, "Item 3371": 15})
        self.assertEqual(plan(st.db, 110, 1)["error"], "Give a gold budget or a number of items.")
        self.assertEqual(plan(st.db, 110, 4, 500, 2)["error"], "No profession recipe makes this item.")
