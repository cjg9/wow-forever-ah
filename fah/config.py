"""Configuration: a TOML file plus environment variables for secrets."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# Community-observed house mapping (unconfirmed by Blizzard, Nov 2026).
DEFAULT_HOUSES = {
    110: ("Alliance", "PvP"), 111: ("Alliance", "Normal"), 112: ("Alliance", "Hardcore"),
    113: ("Horde", "PvP"), 114: ("Horde", "Normal"), 115: ("Horde", "Hardcore"),
    116: ("Blackwater", "PvP"), 117: ("Blackwater", "Normal"), 118: ("Blackwater", "Hardcore"),
    119: ("Alliance", "RP"), 120: ("Horde", "RP"), 121: ("Blackwater", "RP"),
    123: ("Alliance", "RP-PvP"), 124: ("Horde", "RP-PvP"), 125: ("Blackwater", "RP-PvP"),
}


@dataclass
class Config:
    client_id: str = ""
    client_secret: str = ""
    region: str = "us"
    locale: str = "en_US"
    # Ruleset used in the URL. All rulesets list the same houses, so any valid id works.
    ruleset: int = 2
    # Houses to use by default (CJ focuses on house 110 only); empty means every house.
    houses: list[int] = field(default_factory=lambda: [110])
    db_path: str = "fah.sqlite"
    # Snapshots older than this are deleted after each collection round (0 keeps all).
    retention_hours: float = 24
    # Every saved snapshot is also archived, compactly, for this many days for later
    # analysis (the app reads only the last retention_hours). 0 turns the archive off.
    archive_days: float = 7
    # Minutes between collection rounds (collect, and serve's built-in collector).
    collect_minutes: int = 60
    recipes_path: str = "recipes.json"

    # Economics. Forever's exact AH cut is not published; these are Classic-era defaults.
    faction_cut: float = 0.05
    neutral_cut: float = 0.15
    deposit_rate: float = 0.15  # share of vendor sell price lost per unsold 24h listing
    sell_through_floor: float = 0.0  # ignore items with lower estimated daily sales

    # Opportunity thresholds.
    min_profit_copper: int = 5000  # 50 silver
    min_margin: float = 0.15
    max_spend_copper: int = 0  # 0 = unlimited
    history_days: int = 14
    # Cross-house sanity checks.
    # A sell price more than this many times the item's median price in the other
    # houses is treated as a troll or placeholder listing (seen live: 9,999,999g).
    cross_house_max_ratio: float = 3.0
    # Alliance and Horde characters can't trade or mail each other, so by default
    # cross-house routes must start or end on a Blackwater (neutral) house.
    allow_alliance_horde: bool = False

    house_names: dict[int, tuple[str, str]] = field(default_factory=lambda: dict(DEFAULT_HOUSES))

    def cut_for(self, house_id: int) -> float:
        faction, _ = self.house_names.get(house_id, ("?", "?"))
        return self.neutral_cut if faction == "Blackwater" else self.faction_cut

    def label(self, house_id: int) -> str:
        faction, ruleset = self.house_names.get(house_id, ("House", str(house_id)))
        return f"{faction} {ruleset} ({house_id})"

    def ruleset_of(self, house_id: int) -> str:
        return self.house_names.get(house_id, ("?", "?"))[1]


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: str | os.PathLike | None = None) -> Path | None:
    """Load KEY=VALUE lines from a .env file into os.environ.

    Looks in the current folder, then the project folder. Variables already set
    in the environment win, and blank values are skipped so an unfilled
    placeholder never hides a real setting. Returns the file it loaded, if any.
    """
    candidates = [Path(path)] if path else [Path.cwd() / ".env", PROJECT_ROOT / ".env"]
    for p in candidates:
        if not p.is_file():
            continue
        for raw in p.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if key and value and not os.environ.get(key):
                os.environ[key] = value
        return p
    return None


def load_config(path: str | os.PathLike | None = None) -> Config:
    load_dotenv()
    cfg = Config()
    p = Path(path) if path else Path(os.environ.get("FAH_CONFIG", "config.toml"))
    if p.exists():
        data = tomllib.loads(p.read_text())
        for section in ("api", "economy", "thresholds", "paths"):
            data.update(data.pop(section, {}))
        names = data.pop("house_names", None)
        for k, v in data.items():
            if hasattr(cfg, k):
                setattr(cfg, k, v)
        if names:
            cfg.house_names.update({int(k): tuple(v) for k, v in names.items()})
    # Secrets always win from the environment so they never need to live in the file.
    cfg.client_id = os.environ.get("BLIZZARD_CLIENT_ID") or cfg.client_id
    cfg.client_secret = os.environ.get("BLIZZARD_CLIENT_SECRET") or cfg.client_secret
    cfg.region = os.environ.get("FAH_REGION") or cfg.region
    # Deployment settings, so a host can configure everything without a config file.
    hosted = os.environ.get("DATABASE_URL", "")
    cfg.db_path = os.environ.get("FAH_DB") or (hosted if hosted.startswith(("postgres://", "postgresql://"))
                                               else "") or cfg.db_path
    if os.environ.get("FAH_HOUSES"):
        cfg.houses = [int(x) for x in os.environ["FAH_HOUSES"].split(",") if x.strip()]
    if os.environ.get("FAH_RETENTION_HOURS"):
        cfg.retention_hours = float(os.environ["FAH_RETENTION_HOURS"])
    if os.environ.get("FAH_ARCHIVE_DAYS"):
        cfg.archive_days = float(os.environ["FAH_ARCHIVE_DAYS"])
    if os.environ.get("FAH_COLLECT_MINUTES"):
        cfg.collect_minutes = int(os.environ["FAH_COLLECT_MINUTES"])
    return cfg
