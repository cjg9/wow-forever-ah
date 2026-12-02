"""Minimal Battle.net client for WoW: Forever (standard library only)."""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config


class ApiError(RuntimeError):
    def __init__(self, status: int, url: str, body: str = ""):
        super().__init__(f"HTTP {status} for {url} {body[:200]}")
        self.status = status


class ForeverClient:
    # Seconds a connection may sit silent (connecting or mid-download) before it is
    # abandoned and retried, so a stalled request can't hang a collector round.
    def __init__(self, cfg: Config, timeout: float = 60.0):
        if not cfg.client_id or not cfg.client_secret:
            raise SystemExit(
                "Missing Battle.net credentials. Set BLIZZARD_CLIENT_ID and "
                "BLIZZARD_CLIENT_SECRET in the .env file in the project folder "
                "(create them at https://develop.battle.net/access/clients)."
            )
        self.cfg = cfg
        self.timeout = timeout
        self._token: str | None = None
        self._token_expiry = 0.0
        self.host = f"https://{cfg.region}.api.blizzard.com"

    # --- auth ---------------------------------------------------------------
    def _auth(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        creds = base64.b64encode(f"{self.cfg.client_id}:{self.cfg.client_secret}".encode()).decode()
        req = urllib.request.Request(
            "https://oauth.battle.net/token",
            data=b"grant_type=client_credentials",
            headers={"Authorization": f"Basic {creds}",
                     "Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.load(r)
        self._token = data["access_token"]
        self._token_expiry = time.time() + int(data.get("expires_in", 3600))
        return self._token

    # --- transport ------------------------------------------------------------
    def get(self, path: str, kind: str = "dynamic", retries: int = 4) -> dict:
        ns = f"{kind}-forever-{self.cfg.region}"
        q = urllib.parse.urlencode({"namespace": ns, "locale": self.cfg.locale})
        url = f"{self.host}{path}?{q}"
        delay = 1.0
        for attempt in range(retries + 1):
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self._auth()}",
                "Accept-Encoding": "identity",
                "User-Agent": "forever-ah-helper/1.0",
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt < retries:
                    self._token = None
                    continue
                if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ApiError(e.code, url, e.read().decode(errors="replace")) from None
            except urllib.error.URLError:
                if attempt < retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
        raise RuntimeError("unreachable")

    # --- endpoints ------------------------------------------------------------
    def rulesets(self) -> dict:
        return self.get("/data/wow/ruleset/index")

    def houses(self, ruleset: int | None = None) -> list[dict]:
        # Trailing slash is required, otherwise the API answers 404.
        rs = ruleset or self.cfg.ruleset
        return self.get(f"/data/wow/ruleset/{rs}/auctions/").get("auctions", [])

    def item_auctions(self, house_id: int) -> list[dict]:
        data = self.get(f"/data/wow/ruleset/{self.cfg.ruleset}/auctions/{house_id}")
        return data.get("auctions") or []  # Hardcore houses omit the field

    def commodities(self, house_id: int) -> list[dict]:
        try:
            data = self.get(f"/data/wow/ruleset/{self.cfg.ruleset}/auctions/{house_id}/commodities")
        except ApiError as e:
            if e.status == 404:
                return []
            raise
        return data.get("auctions") or []

    def item(self, item_id: int) -> dict | None:
        try:
            return self.get(f"/data/wow/item/{item_id}", kind="static")
        except ApiError as e:
            if e.status == 404:  # ~40% of Forever items have no static record yet
                return None
            raise

    def recipe(self, recipe_id: int) -> dict | None:
        try:
            return self.get(f"/data/wow/recipe/{recipe_id}", kind="static")
        except ApiError as e:
            if e.status == 404:
                return None
            raise
