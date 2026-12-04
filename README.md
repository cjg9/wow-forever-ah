# Forever AH: gold finder for WoW: Forever

A small command-line tool that reads the WoW: Forever auction houses through
Blizzard's Battle.net API, keeps a price history, and ranks ways to make gold:

| Type | What it finds | Risk |
| --- | --- | --- |
| `vendor` | Listings priced below what a vendor pays for the item | None: buy and vendor |
| `flip` | Listings far under the item's normal price in the same house | Low to medium |
| `cross-house` | Items cheaper in one house than in another house of the same ruleset (for example Horde to Blackwater). Alliance to Horde routes are off by default, since those characters can't trade (set `allow_alliance_horde = true` to allow them) | Medium: slow to move goods |
| `craft` | Recipes whose product sells for more than buying the reagents costs right now | Medium: needs the profession |

Each result tells you where to buy, how many, the most to pay per unit, what to
list at, the expected profit after the AH cut, and a 0 to 1 confidence score.

Python 3.11+ with no third-party dependencies.

## Quick start

```bash
# 1. Try it on synthetic data, with no account needed
python -m fah demo

# 2. Get API credentials: https://develop.battle.net/access/clients (create a client)
#    and put them in a .env file in the project folder (it is git-ignored):
cp .env.example .env    # then fill in BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET
#    Real environment variables, if set, take priority over .env.

# 3. Optional: copy and edit settings
cp config.example.toml config.toml
cp recipes.example.json recipes.json

# 4. See the houses, take a snapshot, and scan
python -m fah houses
python -m fah fetch
python -m fah scan

# Or keep it running: fetch and scan every hour
python -m fah watch --every 60
```

Every command uses house 110 by default (the `houses` setting). Pass
`--houses` to use others; cross-house arbitrage needs two or more.

`pip install .` also gives you a `fah` command.

**Run `fetch` regularly.** One snapshot can only spot gaps in the current
listings. Hourly snapshots (the API refreshes about hourly) build the history
that makes reference prices trustworthy and lets the tool estimate how fast each
item sells. Confidence scores rise as history builds up.

## Commands

| Command | Does |
| --- | --- |
| `houses` | Lists the auction houses and their ids |
| `fetch [--houses ids] [--item-lookups N]` | Snapshots houses (items and commodities) into SQLite, and looks up names and vendor prices for new items |
| `scan [--houses ids] [--kinds flip,vendor,cross-house,craft] [--limit N] [--format table\|csv\|json\|list] [--shopping-list FILE]` | Ranks opportunities from the latest stored snapshot (works offline) |
| `watch --every MIN` | `fetch` then `scan` on a timer |
| `collect [--every MIN] [--rounds N]` | Fetches every 60 minutes and prints one line per round (`collect.bat` runs it). Data identical to the last snapshot is not stored again. Snapshots older than 24 hours are deleted after each round (`FAH_RETENTION_HOURS`, 0 keeps everything). API errors and rate limits are logged and retried next round. Each round also looks up item names until every listed item is known. On Windows it keeps the PC from idling into sleep while running, and logs when a round starts late |
| `items [--workers N]` | Looks up names and vendor prices for every stored item not yet in the `items` table, 20 requests at a time. Safe to re-run; it skips items already done |
| `recipes --all` | Imports every profession recipe from Blizzard's API into the `recipes` table (for the heatmap). `recipes ID [ID ...]` adds single recipes to `recipes.json` instead |
| `demo` | Runs everything on synthetic data |
| `plot ITEM [--houses ids] [--name NAME] [--out FILE]` | Charts an item's min buyout and median per snapshot into `charts/` (needs `pip install matplotlib`; ITEM is an id or a cached name) |
| `web [--port 8765] [--house ID] [--no-browser]` | Opens the crafting profit heatmap at http://127.0.0.1:8765/ and the price chart at /chart (no extra packages) |
| `serve [--port $PORT] [--no-collect]` | Web app and collector in one process, for hosting: listens on 0.0.0.0, never opens a browser, imports recipes on first start if the database has none. See [Deploying](#deploying-as-a-live-service) |
| `compact [--hours H]` | Upgrades an older database to the compact layout, drops snapshots older than H hours (default 24) and shrinks the file |

`--format list` prints a plain buy list. `--shopping-list FILE` writes a
`Title^Item^Item` string that shopping list addons such as Auctionator can
import (names only; use the buy list for price caps).

## Web app

`python -m fah web` starts a small local server (standard library only) and opens
it in your browser. It reads `fah.sqlite` read-only, so it can run next to
`collect`. `python -m fah serve` runs both in one process (see
[Deploying](#deploying-as-a-live-service)).

### Crafting heatmap (main page)

A treemap of crafted items grouped by profession ("sector"). Run
`python -m fah recipes --all` once first so the database has the recipes.

- **Sales.** Blizzard's API has no sale records, so sales are inferred from
  consecutive snapshots: a listing that disappeared, or whose stack shrank, while
  it still had too much time left to have expired. Time left gives a minimum
  (SHORT 0, MEDIUM 30 min, LONG 2 h, VERY_LONG 12 h); a vanished listing only
  counts if that minimum covers the gap between the snapshots. The sale price is
  the listing's unit price, the quantity the units that went. Two kinds of vanishing
  are left out because they are not sales (`fah/market.py`): **relists** (the lot is
  gone and a new lot of the same item variant and stack size appeared at or below its
  price in the same gap) and **passed-over lots** (gone while an identical cheaper lot
  stayed listed; buyers take the cheapest first). Plain cancellations with nothing
  posted back still look like sales.
- **Window.** Sales from snapshot gaps inside the last 2 hours by default (6h, 24h,
  All buttons). If the last gap alone is longer, that gap is used. **Hourly** shows a
  timeline of the last 24 hours on a real time axis, in your local time zone, with
  day and hour labels. Each segment is one hour of snapshots: a gap of 45 min or more
  is its own hour, and runs of shorter gaps (Blizzard sometimes updates every 10
  minutes) are merged until they add up to about an hour. Click or drag on the
  timeline, use the arrow keys (Home/End, Page Up/Down for 6 hours), the ‹ › buttons,
  Latest, or ▶ to play through the day. The map, the item panel and the planner then
  use that hour's sales.
- **Tile size** = units of the product sold. Recipes whose product had no sales are hidden.
- **Color** = profit per item made: median sale price minus reagent cost divided by
  the recipe's yield, as a margin of the cost (or in gold). The sale price is taken
  net of the 5% AH cut (`AH_CUT` in `fah/craft.py`): profit = 0.95 x median sale -
  reagent cost. Reagents are purchases, so they take no cut.
- **Reagent prices** = the cheapest of three paths: buy on the AH (median sale
  price in the window, or the q25 of its current listings if it had no sales), buy
  from an NPC vendor, or craft it, with the crafted reagent's own reagents priced
  the same way all the way down (up to 6 levels; recipe cycles are cut). Cost per
  unit divides by the recipe's yield. The choice is on raw cost, with no allowance
  for crafting time, and buying wins a tie. A base item with no sales, no listings,
  no vendor and no recipe has no price: the recipe is hidden from the map and the
  panel names the missing item. Vendor-sold
  reagents are a built-in Classic list in `fah/craft.py`; add Forever-only ones in
  `vendor_items.json` next to the database: `{"item_id": price_in_copper}`.
- Several recipes for one item: the cheapest is shown. Click a profession to zoom.
- **Search** (top right) finds any item by name. Picking one, or clicking a tile,
  highlights its tile and opens a panel with its sales in the window, what is on
  sale now, its crafting profit with each reagent's price and source, and the
  recipes it is a reagent in. Items no recipe makes show sales and prices only.
- **Plan a batch** (in the panel of a craftable item): choose Gold and type how much
  to invest, or Items and type how many to make (100 Cerulean Dye lists 200 Frilled
  Lichen and 100 vials). It lists how many whole crafts that takes, what to buy (AH or vendor, with
  crafted reagents broken down to what they are made from, crafted a whole number
  of times at each level), what to craft in which order, the spend (and, for gold,
  the leftover), and revenue and profit at the median sale price after the 5% cut. Each AH purchase is checked
  against the listings up right now; when buying that many from them would cost
  over 10% more (or not enough are listed), it is flagged with the real cost.

### Will it sell? (market outlook)

Built for the "it looked profitable, but nobody bought mine" problem. Every collect
round folds the snapshot pair it just compared into one small row per item
(`market_state`, `fah/market.py`), so it costs no extra database reads. The rows hold
running sums weighted toward the last ~3 days (a pair 3 days old counts e^-1 as much).
On first start the outlook is seeded from the 7-day archive, one archived day per
collect round.

- **Item panel, "Will it sell?"**: units and buyers per day with relists removed, the
  share of vanished lots that were relists, units listed now vs usual (a ⚠ surge when
  more than twice the usual), how long that supply lasts, new undercutting units a day,
  how often the lowest price drops and its trend, and a confidence badge from the
  number of recent buyers (solid 20+, some 5+, few below 5).
- **How many to list**: for three prices (a copper under the lowest, the q25, the
  median sale) the units ahead of you, the chance one of yours sells within 24 hours,
  and **safe to list**: the most you can post so that all of them sell within 24 hours
  with 80% odds. Buyers are modelled as a Poisson stream at the item's recent rate,
  each taking its usual number of units, cheapest first; undercutting lots that
  arrive meanwhile join the queue in front of you (half the horizon's worth). A
  listing above the lowest price sells at the rate measured for lots in that position.
  "Plan a batch of N" fills the planner with that number.
- **Planner**: the shopping list now says how many of the batch are likely to sell
  within 24 hours, and warns when the batch is more than the market absorbs in a day.
- **Risk-adjusted colour** on the map: (chance one sells within 24h at a copper under
  the lowest price) × (the lowest price carried forward by its recent downward drift
  over 12 hours) × 0.95, minus the reagent cost, as a margin of the cost. Unsold units
  count as no revenue within the day, so it is deliberately cautious. Hatched tiles
  have few recent buyers; ⚠ marks a supply surge.
- **Buyers are busiest**: sale events by hour of day across the whole house, in your
  time, weighted over two weeks. It firms up once two weeks are collected.

### Price chart (/chart)

Search an item by name (ids aren't matched; names fill in as `items` runs). The
chart shows every stored snapshot by default (3d and 24h buttons narrow it): each
dot is one listing's unit price, spread sideways within its snapshot's column.
**q25** is drawn as a dotted horizontal line across each snapshot. It is the
lower-half median: sort the listings by unit price, keep the cheaper half, and
take that half's median. For q25 every unit counts once by default (a stack of 20
counts 20 times); "Per listing" counts each listing once. Bid-only listings are
left out. Placeholder listings far above typical prices are drawn as triangles at
the top unless "Show outliers" is ticked.

JSON endpoints: `/api/heatmap?hours=2`, `/api/status`, `/healthz`, `/api/search?q=dye`,
`/api/series?item=249409[&hours=24][&weight=listing]`.

## Database

Everything lives in `fah.sqlite` (or `$FAH_DB`), in WAL mode so the web app's
reads never wait on the collector. Raw listings are stored compressed in
`auction_items`, one row per item per saved snapshot: `house_id, ts, item_id,
listings, units, data`. `data` is `0x02` followed by zlib (level 9) of columnar
JSON: `[auction_id deltas, item_keys, quantities, unit_prices, time_left codes]`,
prices in copper. Columns compress about 30% better than the earlier row format,
which is still readable. `fah.store` has the readers (`snapshot_listings`,
`item_listings`, `item_counts`) and `pack_listings` writes the format.
`prices` holds per-item summaries per snapshot (a `WITHOUT ROWID` table, so no
duplicate index), `items` holds cached names and `recipes` the imported recipes.

Only the last 24 hours of snapshots are kept in those tables (what the app reads);
each house's newest snapshot is always kept, even after a long outage. The database
uses incremental auto-vacuum, so pruned space is handed back to the file system.

**7-day archive (for later analysis; the app does not read it yet).** Every saved
snapshot also goes into the `archive` table, kept for 7 days (`FAH_ARCHIVE_DAYS`,
0 turns it off). Each UTC day's first snapshot is stored whole and the rest only as
the listings added or changed and the auction ids gone since the snapshot before,
lzma-compressed: about 1.1 MB for a full house-110 snapshot and 0.4 to 0.8 MB an
hour after that, so roughly 120 MB for 7 days. Days are dropped whole, once all of
their snapshots are past the cutoff. Read it back with
`fah.store.archive_times(db, house)` and `archive_listings(db, house, ts)`, which
rebuild the full listings of any archived snapshot.

Opening an older database with this version upgrades it once, automatically:
the uncompressed `auctions` rows from 1 Dec 2026 move into `auction_items`, old
blobs are repacked, `prices` is rebuilt, and the file is vacuumed. On CJ's copy
that took 4 seconds and shrank 52 MB to 22 MB with identical heatmap output.
Expect roughly 70 MB at steady state (24 hourly snapshots of house 110).

## Live on Vercel (hosted)

The live site runs on Vercel's free plan with a free Supabase Postgres database:

* `api/index.py` serves every page and JSON endpoint (the same code as
  `python -m fah web`), reading from Postgres. `vercel.json` routes all paths to it.
* `GET /api/collect` runs one collection round: fetch house 110, save the compressed
  snapshot, drop snapshots older than 24 hours, look up new item names, and on an
  empty database import the recipes first. It runs at most once per 5 minutes
  however often it is called. Supabase's `pg_cron` calls it every 10 minutes; a
  snapshot is saved only when Blizzard's data changed (Vercel's free cron, also
  configured, only runs once a day).
* Storage: `fah/db.py` lets the same SQLite-style SQL run on Postgres (pure-Python
  `pg8000` driver). Tables live in a `fah` schema that only the app's own database
  role (`fah_app`) can use; Supabase's public Data API cannot see them.

Vercel environment variables: `DATABASE_URL` (Supabase transaction pooler, port
6543, user `fah_app.<project-ref>`), `BLIZZARD_CLIENT_ID`, `BLIZZARD_CLIENT_SECRET`,
and optionally `FAH_HOUSES` (110), `FAH_RETENTION_HOURS` (24), `FAH_ARCHIVE_DAYS` (7),
`FAH_LOOKUP_SECONDS` (60).

Tests for the Postgres path run when `FAH_TEST_PG` points at a scratch database:
`FAH_TEST_PG=postgresql://user@host:5432/db python -m pytest`.

## Self-hosting with Docker (alternative)

`python -m fah serve` runs everything a host needs in one process: the web app
on `$PORT` and the collector on a background thread, writing to one SQLite file.
JSON responses are gzip-compressed (the heatmap goes from about 800 KB to 90 KB).
`/healthz` answers `ok` for health checks, and `/api/status` shows the
collector's last round.

Settings come from environment variables, so no config file is needed:

| Variable | Default | Meaning |
| --- | --- | --- |
| `BLIZZARD_CLIENT_ID`, `BLIZZARD_CLIENT_SECRET` | (required) | Battle.net API client. Set them as the host's secrets, never in the repo |
| `FAH_DB` | `fah.sqlite` (`/data/fah.sqlite` in Docker) | Database path. Must be on persistent disk |
| `FAH_HOUSES` | `110` | Houses to collect; the first is shown |
| `FAH_RETENTION_HOURS` | `24` | Snapshots older than this are deleted (0 keeps all) |
| `FAH_ARCHIVE_DAYS` | `7` | Days of compact snapshot archive kept for later analysis (0 = no archive) |
| `FAH_COLLECT_MINUTES` | `60` | Minutes between collection rounds |
| `PORT`, `FAH_HOST` | `8765`, `0.0.0.0` | Where the web app listens |

With Docker:

```bash
docker build -t fah .
docker run -d --restart unless-stopped -p 80:8765 -v fah-data:/data \
  -e BLIZZARD_CLIENT_ID=... -e BLIZZARD_CLIENT_SECRET=... fah
```

To start with the data you already have instead of an empty database, copy
`fah.sqlite` into the volume (as `/data/fah.sqlite`) before the first start.

### Hosting choice: Oracle Cloud Always Free

The chosen host is an Oracle Cloud Always Free VM: always on, with a real disk,
running the Docker image above. Step-by-step setup is in
[deploy/ORACLE.md](deploy/ORACLE.md), and `deploy/oracle-setup.sh` does the
install on the VM (re-run it after `git pull` to deploy new code).

### Why not Vercel as-is

Vercel's free (Hobby) plan runs code as short serverless functions: there is no
process that stays up to collect hourly, no disk that survives between requests,
and its own cron jobs run at most once a day on Hobby. Running there would mean
moving the database to a hosted one (Turso/libSQL or Supabase Postgres) and the
collector to a scheduled job elsewhere (for example an hourly GitHub Actions
workflow). The service above needs none of that: any host that keeps one small
container running with a persistent disk will do.

## How it works

1. **Normalize.** Every listing becomes a per-unit buyout price. Commodities use
   `unit_price`, other items use `buyout / quantity`, and bid-only listings are
   skipped. Items with different random suffixes ("of the Eagle") are kept apart.
2. **Market value.** For each item the tool averages the cheapest 15 to 30% of
   supply, weighted by quantity, stopping at any 20% price jump and dropping
   outliers. This ignores both a lone cheap listing and a wall of overpriced ones.
   With 3 or more snapshots in the last `history_days`, the median of past market
   values becomes the reference price.
3. **Sales rate.** Listings that vanish between two snapshots taken within 6 hours
   of each other, while they still had LONG or VERY_LONG time left, are counted
   as sold. Cancels count too, so treat it as an upper bound.
4. **Opportunities.**
   * *Flip:* buy cheapest-first while the price stays below
     `reference x (1 - AH cut) / (1 + min_margin)`. List just under the next
     seller you didn't buy out. Buy no more than about 3 days of sales. If cheap
     stock would be left over, there's no flip, since it would undercut you.
   * *Vendor:* any listing under the item's vendor sell price.
   * *Cross-house:* the same logic, buying in house A and pricing against house B
     with B's AH cut. Only houses of the same ruleset are paired.
   * *Craft:* reagents are priced by walking the real listings for a batch of
     about one day of the product's sales. Reagents from vendors use the fixed
     price from `recipes.json`.
5. **Rank** by `profit x confidence`. Confidence drops with little history, slow
   sales, or a supply spike that suggests a falling market.

## Recipes file

```json
[
  {"name": "Healing Potion", "product": 929, "yield": 1,
   "reagents": {"2453": 1, "2450": 1, "3372": 1},
   "vendor_reagents": {"3372": 40}}
]
```

`reagents` maps item id to quantity per craft. `vendor_reagents` maps item id to
the vendor's price in copper. `python -m fah recipes <recipe ids>` fills this in
from the API when the recipe endpoint has the data.

## About the WoW: Forever API

Blizzard hasn't documented the Forever API. This tool follows what the community
has observed as of late November 2026 (Blizzard API forum threads 60334 and
60822, wowdb.dev/forever-api, blizzard.pinta.land/forever):

* Namespaces are `dynamic-forever-{region}` and `static-forever-{region}`, for the regions us, eu, kr and tw.
* There are no connected realms. `GET /data/wow/ruleset/{id}/auctions/` lists the
  houses, and the trailing slash is required. Each house has
  `/auctions/{houseId}` (items) and `/auctions/{houseId}/commodities`.
* There are 15 houses: Alliance, Horde and Blackwater for each of PvP, Normal,
  Hardcore, RP and RP-PvP. The id to ruleset mapping in `config.py` is a
  community guess. Override it in `config.toml` under `[house_names]` if it turns
  out wrong. Hardcore houses currently return no auctions.
* About 40% of item ids have no static record yet, so some results show
  `item 12345` instead of a name. Missing lookups are cached and not retried.
* AH cuts default to Classic values (5% faction, 15% neutral). Change them if
  Forever's differ.

If Blizzard changes a path, the endpoint helpers in `fah/api.py` are the only
place to update.

## Tests

```bash
python -m unittest discover -s tests -t .
```

## Fair play

This tool only reads public API data and leaves every purchase to you. It does
not automate the game client, which would break Blizzard's Terms of Use.
