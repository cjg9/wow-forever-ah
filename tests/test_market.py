import unittest

from fah import market
from fah.pipeline import ingest
from fah.store import Store


def lot(iid, unit, qty=1, tl="VERY_LONG", key=None):
    return (iid, key or str(iid), qty, unit, tl)


class ClassifyTests(unittest.TestCase):
    def test_relist_and_passed_over_are_not_sales(self):
        prev = {1: lot(7, 100), 2: lot(7, 100), 3: lot(7, 120), 4: lot(7, 90)}
        # 1 and 2 relisted lower as 10 and 11; 3 vanished while a cheaper identical
        # lot (4) stayed: cancelled; nothing really sold.
        cur = {4: lot(7, 90), 10: lot(7, 99), 11: lot(7, 99)}
        d = market.classify(prev, cur, 1.0)[7]
        self.assertEqual(d["relisted"], 2)
        self.assertEqual(d["cancelled"], 1)
        self.assertEqual(d["sold"], 0)
        self.assertEqual(d["posted"], 0)

    def test_cheapest_bought_is_a_sale_and_new_supply_counts(self):
        prev = {1: lot(7, 90), 2: lot(7, 100), 3: lot(7, 50, qty=20, key="7:5")}
        cur = {2: lot(7, 100), 3: lot(7, 50, qty=15, key="7:5"), 20: lot(7, 80, qty=2), 21: lot(7, 200)}
        d = market.classify(prev, cur, 1.0)[7]
        self.assertEqual(d["sales"], {90: 1, 50: 5})
        self.assertEqual(d["events"], 2)
        self.assertEqual(d["posted"], 3)
        self.assertEqual(d["posted_below"], 0)  # both new lots are dearer than the old floor (50)
        self.assertEqual(d["floor0"], 50)

    def test_expired_and_positions(self):
        prev = {1: lot(7, 100, tl="SHORT"), 2: lot(7, 100), 3: lot(7, 130)}
        cur = {3: lot(7, 130)}
        d = market.classify(prev, cur, 1.0)[7]
        self.assertEqual(d["expired"], 1)
        self.assertEqual(d["sold"], 1)
        self.assertEqual(d["sold_pos"], [1, 0, 0, 0])
        self.assertEqual(d["off"], [2.0, 0, 0, 1.0])
        self.assertEqual((d["floor1"], d["units1"], d["at_floor1"]), (130, 1, 1))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")

    def test_update_is_order_free_and_outlook_reads(self):
        t0 = market.EPOCH + 86400
        snaps = [{i: lot(7, 100 + i) for i in range(1, 6)}]
        for h in range(1, 6):  # one cheapest lot sells every hour
            cur = dict(snaps[-1])
            cur.pop(min(cur, key=lambda a: cur[a][3]))
            snaps.append(cur)
        pairs = [(t0 + i * 3600, snaps[i], t0 + (i + 1) * 3600, snaps[i + 1]) for i in range(4)]
        for a, p, b, c in reversed(pairs):  # newest first: backfill order
            market.record_pair(self.store.db, 110, a, p, b, c)
        o = market.outlook(self.store.db, 110, [7])[7]
        self.assertAlmostEqual(o["sold_per_day"], 24.0, places=0)
        self.assertEqual(o["units"], 1)
        self.assertEqual(o["floor"], 105)
        self.assertEqual(o["events_total"], 4)
        self.assertEqual(o["confidence"], "low")
        self.assertGreater(o["hazard"][0], o["hazard"][3])
        adv = market.listing_advice(o, 104, 0, 24)
        self.assertGreater(adv["safe_qty"], 5)
        crowded = market.listing_advice(o, 104, 40, 24)
        self.assertEqual(crowded["safe_qty"], 0)
        self.assertLess(crowded["p_one"], 0.5)
        prof = market.hour_profile(self.store.db, 110)
        self.assertEqual(len(prof["hours"]), 24)

    def test_ingest_records_pairs_and_backfills_from_archive(self):
        def auctions(n, start):
            return [{"id": start + i, "item": {"id": 7}, "quantity": 1, "unit_price": 100 + i,
                     "time_left": "VERY_LONG"} for i in range(n)]
        t = market.EPOCH + 3 * 86400
        ingest(self.store, 110, auctions(6, 1), t, archive=True)
        ingest(self.store, 110, auctions(5, 2), t + 3600, archive=True)   # id 1 bought
        ingest(self.store, 110, auctions(4, 3), t + 7200, archive=True)   # id 2 bought
        o = market.outlook(self.store.db, 110, [7])[7]
        self.assertEqual(o["events_total"], 2)
        # a fresh outlook built only from the archive gives the same counts
        self.store.db.execute("DELETE FROM market_state")
        self.store.db.execute("DELETE FROM market_hours")
        pairs, last = market.backfill_day(self.store.db, 110, t + 7200, 0)
        self.assertEqual((pairs, last), (2, t + 7200))
        self.assertEqual(market.outlook(self.store.db, 110, [7])[7]["events_total"], 2)



class UndercutTests(unittest.TestCase):
    def test_bottom_lot_bought_while_competitor_undercuts(self):
        # The cheapest lot sold, and someone else posted one a copper lower: a sale,
        # not a relist, because the group is still listed.
        prev = {1: lot(7, 100), 2: lot(7, 110)}
        cur = {2: lot(7, 110), 9: lot(7, 99)}
        d = market.classify(prev, cur, 1.0)[7]
        self.assertEqual((d["sold"], d["relisted"], d["posted"], d["posted_below"]), (1, 0, 1, 1))

    def test_whole_tier_relisted_under_a_cheaper_one(self):
        # Devilsaur-style: a tier vanished while a cheaper tier stayed, and as many new
        # lots appeared below it.
        prev = {i: lot(7, 417595) for i in range(1, 6)}
        prev.update({10: lot(7, 417593), 11: lot(7, 417593)})
        cur = {10: lot(7, 417593), 11: lot(7, 417593)}
        cur.update({20 + i: lot(7, 417397) for i in range(5)})
        d = market.classify(prev, cur, 1.0)[7]
        self.assertEqual((d["sold"], d["relisted"], d["cancelled"], d["posted"]), (0, 5, 0, 0))
