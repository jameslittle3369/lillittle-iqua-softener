#!/usr/bin/env python3
"""
iqua_softener.py -- Rheem / iQua water softeners -> sensors-backend-fastapi.

Talks to the iQua cloud API (https://api.myiquaapp.com/v1, the one the iQua
phone app uses; spec at /v1/openapi.json). The older apioem.ecowater.com
API used by the `iqua-softener` PyPI package is not used.

Modes:
  --login     one-time interactive login. Handles the emailed login code
              when iQua asks for one, then saves the tokens to IQUA_TOKEN_FILE.
  --dump      write the full JSON of every read endpoint for every softener
              to iqua_dump.json (for checking which fields a unit reports).
  --push-api  (timer mode, every 5 min) per softener: POST raw properties +
              enriched data to /water-softeners/<serial>/log; once an hour
              also settings, alerts and regeneration events. The first run
              for a softener backfills its whole alert/regen history.

Polling is read-only and kept slow on purpose: iQua has locked accounts
that polled every few seconds.

Config comes from .env -- see .env.example.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency guard
    sys.exit("Missing dependency 'python-dotenv'.  Run: pip install -r requirements.txt")

try:
    import requests
except ImportError:  # pragma: no cover - dependency guard
    sys.exit("Missing dependency 'requests'.  Run: pip install -r requirements.txt")


API_BASE = "https://api.myiquaapp.com/v1"
TIMEOUT = 20
# Ask for long-lived refresh tokens so the timer rarely needs a full login
# (which may need an emailed code).
REFRESH_HOURS = 24 * 90


class IquaError(Exception):
    pass


class IquaClient:
    def __init__(self, email: str, password: str, token_file: Path):
        self.email = email
        self.password = password
        self.token_file = token_file
        self.session = requests.Session()
        self.session.headers["Accept"] = "application/json"
        self.tokens: dict[str, Any] = {}
        if token_file.exists():
            try:
                self.tokens = json.loads(token_file.read_text())
            except (OSError, ValueError):
                self.tokens = {}

    # ---- tokens ----------------------------------------------------------

    def _save_tokens(self, access: str, refresh: str) -> None:
        self.tokens.update(access_token=access, refresh_token=refresh, saved_at=int(time.time()))
        self.token_file.write_text(json.dumps(self.tokens, indent=2))
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

    def login(self, interactive: bool) -> None:
        """Full email/password login; prompts for the emailed code if asked."""
        resp = self.session.post(
            f"{API_BASE}/auth/login",
            json={"email": self.email, "password": self.password, "refresh_hours": REFRESH_HOURS},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            raise IquaError(f"login failed: HTTP {resp.status_code} {resp.text[:200]}")
        body = resp.json()
        if body.get("login_code_required"):
            if not interactive:
                raise IquaError(
                    "iQua emailed a login code; run `iqua_softener.py --login` interactively once"
                )
            code = input(f"iQua emailed a login code to {self.email}. Code: ").strip()
            resp = self.session.post(
                f"{API_BASE}/auth/login/code",
                json={
                    "email": self.email,
                    "code": code,
                    "login_code_token": body["login_code_token"],
                    "refresh_hours": REFRESH_HOURS,
                },
                timeout=TIMEOUT,
            )
            if resp.status_code != 200:
                raise IquaError(f"login code failed: HTTP {resp.status_code} {resp.text[:200]}")
            body = resp.json()
        self._save_tokens(body["access_token"], body["refresh_token"])

    def refresh(self) -> bool:
        refresh_token = self.tokens.get("refresh_token")
        if not refresh_token:
            return False
        resp = self.session.post(
            f"{API_BASE}/auth/refresh",
            json={"refresh_token": refresh_token, "refresh_hours": REFRESH_HOURS},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return False
        body = resp.json()
        self._save_tokens(body["access_token"], body.get("refresh_token") or refresh_token)
        return True

    def ensure_auth(self, interactive: bool = False) -> None:
        if self.tokens.get("access_token"):
            return
        if not self.refresh():
            self.login(interactive)

    # ---- requests --------------------------------------------------------

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.ensure_auth()
        for attempt in range(2):
            resp = self.session.get(
                f"{API_BASE}{path}",
                params=params,
                headers={"Authorization": f"Bearer {self.tokens['access_token']}"},
                timeout=TIMEOUT,
            )
            if resp.status_code == 401 and attempt == 0:
                # Access token expired: refresh, else full (non-interactive) login.
                if not self.refresh():
                    self.login(interactive=False)
                continue
            if resp.status_code != 200:
                raise IquaError(f"GET {path}: HTTP {resp.status_code} {resp.text[:200]}")
            return resp.json()
        raise IquaError(f"GET {path}: still unauthorized after refresh")

    def devices(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self.get("/devices", {"page": page, "per_page": 50})
            out.extend(body.get("data") or [])
            if len(out) >= (body.get("total") or 0) or not body.get("data"):
                return out
            page += 1


# ---- push-api ------------------------------------------------------------

HISTORY_EVERY_S = 3600  # settings / alerts / regen events: hourly is plenty


def _paged(client: IquaClient, path: str, key: str, all_pages: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        body = client.get(path, {"page": page, "per_page": 200 if all_pages else 20})
        items = body.get(key) or []
        out.extend(items)
        if not all_pages or not items or len(out) >= (body.get("total") or 0):
            return out
        page += 1
        time.sleep(1)


def _post(api_base: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    resp = requests.post(f"{api_base}{path}", json=body, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def push_api(client: IquaClient) -> int:
    api_base = os.environ.get("API_BASE_URL", "http://10.0.0.13/v1").rstrip("/")
    history: dict[str, float] = client.tokens.setdefault("history_polled_at", {})
    failures = 0
    for dev in select_softeners(client.devices()):
        serial = dev.get("serial_number") or dev["id"]
        dev_id = dev["id"]
        try:
            props = client.get(f"/devices/{dev_id}/properties").get("properties") or {}
            enriched = client.get(f"/devices/{dev_id}/enriched-data").get("water_treatment") or {}
            body: dict[str, Any] = {
                "name": dev.get("nickname") or serial,
                "device_id": dev_id,
                "system_type": dev.get("system_type"),
                "is_online": dev.get("is_online"),
                "properties": {name: (p or {}).get("value") for name, p in props.items() if name != "$schema"},
                "enriched": enriched,
            }
            last = history.get(serial)
            due = last is None or time.time() - last >= HISTORY_EVERY_S
            if due:
                settings = client.get(f"/devices/{dev_id}/settings").get("settings") or []
                body["settings"] = {
                    item["name"]: item.get("current_value") for item in settings if isinstance(item, dict) and "name" in item
                }
            result = _post(api_base, f"/water-softeners/{serial}/log", body)
            print(f"{serial}: log created={result.get('created')}")

            if due:
                backfill = last is None
                regens = _paged(client, f"/devices/{dev_id}/regeneration-events", "data", backfill)
                result = _post(api_base, f"/water-softeners/{serial}/regenerations", {"events": regens})
                print(f"{serial}: regenerations +{result['inserted']} ~{result['updated']}")
                alerts = _paged(client, f"/devices/{dev_id}/alerts", "alerts", backfill)
                result = _post(api_base, f"/water-softeners/{serial}/alerts", {"alerts": alerts})
                print(f"{serial}: alerts +{result['inserted']} ~{result['updated']}")
                history[serial] = time.time()
                client._save_tokens(client.tokens["access_token"], client.tokens["refresh_token"])
        except (IquaError, requests.RequestException) as exc:
            failures += 1
            print(f"{serial}: failed: {exc}", file=sys.stderr)
    return 1 if failures else 0


def load_client() -> IquaClient:
    load_dotenv(Path(__file__).with_name(".env"))
    email = os.environ.get("IQUA_EMAIL", "")
    password = os.environ.get("IQUA_PASSWORD", "")
    if not email or not password:
        sys.exit("Set IQUA_EMAIL and IQUA_PASSWORD in .env")
    token_file = Path(os.environ.get("IQUA_TOKEN_FILE", "iqua_tokens.json"))
    if not token_file.is_absolute():
        token_file = Path(__file__).with_name(token_file.name)
    return IquaClient(email, password, token_file)


def wanted_serials() -> set[str]:
    raw = os.environ.get("IQUA_SERIALS", "")
    return {s.strip() for s in raw.split(",") if s.strip()}


def select_softeners(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    serials = wanted_serials()
    if serials:
        return [d for d in devices if d.get("serial_number") in serials]
    return [d for d in devices if "treatment" in (d.get("system_type") or "") or "soft" in (d.get("system_type") or "")] or devices


def dump(client: IquaClient, out_path: Path) -> None:
    devices = client.devices()
    result: dict[str, Any] = {"devices": devices, "per_device": {}}
    for dev in select_softeners(devices):
        dev_id = dev["id"]
        per: dict[str, Any] = {}
        for name, path, params in (
            ("device", f"/devices/{dev_id}", None),
            ("enriched_data", f"/devices/{dev_id}/enriched-data", None),
            ("properties", f"/devices/{dev_id}/properties", None),
            ("settings", f"/devices/{dev_id}/settings", None),
            ("alerts", f"/devices/{dev_id}/alerts", None),
            ("regeneration_events", f"/devices/{dev_id}/regeneration-events", {"per_page": 20}),
        ):
            try:
                per[name] = client.get(path, params)
            except IquaError as exc:
                per[name] = {"error": str(exc)}
            time.sleep(1)  # be gentle
        result["per_device"][dev.get("serial_number") or dev_id] = per
    out_path.write_text(json.dumps(result, indent=2, default=str))
    print(f"wrote {out_path} ({len(result['per_device'])} softener(s) of {len(devices)} device(s))")
    for dev in devices:
        print(f"  {dev.get('serial_number')}  {dev.get('nickname')!r}  {dev.get('system_type')}  online={dev.get('is_online')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--login", action="store_true", help="interactive login; saves tokens")
    parser.add_argument("--dump", action="store_true", help="write every endpoint's JSON to iqua_dump.json")
    parser.add_argument("--push-api", action="store_true", help="poll and POST to sensors-backend-fastapi")
    args = parser.parse_args(argv)

    client = load_client()
    try:
        if args.login:
            client.login(interactive=True)
            print(f"logged in; tokens saved to {client.token_file}")
        if args.dump:
            dump(client, Path(__file__).with_name("iqua_dump.json"))
        if args.push_api:
            return push_api(client)
        if not (args.login or args.dump or args.push_api):
            parser.print_help()
    except (IquaError, requests.RequestException) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
