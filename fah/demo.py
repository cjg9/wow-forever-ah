"""Synthetic auction data so the tool can be tried without API credentials."""

from __future__ import annotations

import random

# (item id, name, fair price in copper, typical listings, vendor sell price, stackable)
CATALOG = [
    (2589, "Linen Cloth", 60, 40, 13, True),
    (2592, "Wool Cloth", 150, 35, 33, True),
    (4306, "Silk Cloth", 400, 30, 150, True),
    (4338, "Mageweave Cloth", 900, 30, 250, True),
    (14047, "Runecloth", 1500, 40, 400, True),
    (2840, "Copper Bar", 300, 20, 10, True),
    (3576, "Tin Bar", 500, 15, 25, True),
    (2841, "Bronze Bar", 900, 15, 50, True),
    (2770, "Copper Ore", 250, 25, 5, True),
    (2771, "Tin Ore", 450, 20, 25, True),
    (2447, "Peacebloom", 80, 20, 10, True),
    (785, "Mageroyal", 400, 20, 25, True),
    (2450, "Briarthorn", 500, 20, 25, True),
    (3820, "Stranglekelp", 700, 15, 30, True),
    (2453, "Bruiseweed", 900, 15, 40, True),
    (8831, "Purple Lotus", 2500, 15, 150, True),
    (13463, "Dreamfoil", 6000, 12, 200, True),
    (118, "Minor Healing Potion", 150, 10, 5, True),
    (858, "Lesser Healing Potion", 400, 10, 25, True),
    (929, "Healing Potion", 1200, 10, 100, True),
    (3371, "Empty Vial", 0, 0, 1, True),
    (3372, "Leaded Vial", 0, 0, 10, True),
    (2996, "Bolt of Linen Cloth", 300, 12, 25, True),
    (2997, "Bolt of Woolen Cloth", 900, 10, 100, True),
    (7909, "Aquamarine", 25000, 6, 1000, True),
    (12361, "Blue Sapphire", 60000, 5, 2500, True),
    (2459, "Swiftness Potion", 4000, 8, 50, True),
    (6149, "Greater Mana Potion", 9000, 8, 500, True),
    (14101, "Brightcloth Gloves", 180000, 3, 9000, False),
    (720, "Brawler Gloves", 250000, 2, 6000, False),
    (9407, "Stoneweaver Leggings", 120000, 2, 7000, False),
    (6585, "Robe of the Magi", 90000, 2, 5500, False),
]

RECIPES = [
    {"name": "Bolt of Linen Cloth", "product": 2996, "yield": 1, "reagents": {"2589": 2}},
    {"name": "Bolt of Woolen Cloth", "product": 2997, "yield": 1, "reagents": {"2592": 3}},
    {"name": "Bronze Bar", "product": 2841, "yield": 2, "reagents": {"2840": 1, "3576": 1}},
    {"name": "Minor Healing Potion", "product": 118, "yield": 1,
     "reagents": {"2447": 1, "3371": 1}, "vendor_reagents": {"3371": 4}},
    {"name": "Lesser Healing Potion", "product": 858, "yield": 1,
     "reagents": {"118": 1, "2450": 1, "3371": 1}, "vendor_reagents": {"3371": 4}},
    {"name": "Healing Potion", "product": 929, "yield": 1,
     "reagents": {"2453": 1, "2450": 1, "3372": 1}, "vendor_reagents": {"3372": 40}},
]

HOUSES = (111, 114, 117)  # Normal ruleset: Alliance, Horde, Blackwater


def make_snapshot(rng: random.Random, house: int, t: int, aid_start: int) -> tuple[list[dict], int]:
    """One house snapshot. House bias and a little noise make cross-house gaps."""
    bias = {111: 1.0, 114: 1.08, 117: 0.93}.get(house, 1.0)
    out = []
    aid = aid_start
    for item_id, _name, fair, n, vendor, stack in CATALOG:
        if not n:
            continue
        price = fair * bias * rng.uniform(0.95, 1.05)
        turnover = 0.4 if stack else 0.1  # share of listings that sold since last hour
        for i in range(max(1, int(n * rng.uniform(0.6, 1.3)))):
            unit = int(price * rng.lognormvariate(0.05, 0.12))
            qty = rng.choice([1, 5, 10, 20]) if stack else 1
            aid += 1
            # Listings that survive between snapshots keep their id; replaced ones look "sold".
            listing_id = house * 10_000_000 + item_id * 100 + i if rng.random() > turnover else aid
            tl = rng.choice(["LONG", "VERY_LONG", "VERY_LONG"])
            if stack:
                out.append({"id": listing_id, "item": {"id": item_id}, "quantity": qty,
                            "unit_price": unit, "time_left": tl})
            else:
                out.append({"id": listing_id, "item": {"id": item_id}, "quantity": 1,
                            "buyout": unit, "bid": int(unit * 0.8), "time_left": tl})
        # Plant some mispriced listings on the latest snapshot.
        if t == 0 and rng.random() < 0.3:
            aid += 1
            cheap = int(price * rng.uniform(0.2, 0.55))
            if rng.random() < 0.2:
                cheap = max(1, vendor // 2)  # below vendor price
            key = "unit_price" if stack else "buyout"
            out.append({"id": aid, "item": {"id": item_id}, "quantity": rng.choice([1, 5, 20]) if stack else 1,
                        key: cheap, "time_left": "VERY_LONG"})
    return out, aid
