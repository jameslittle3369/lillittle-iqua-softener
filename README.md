# iqua-softener

Polls Rheem water softeners through the **iQua** cloud (the API behind the
iQua phone app, `https://api.myiquaapp.com/v1`; its spec is at
`/v1/openapi.json`) and posts everything to `sensors-backend-fastapi`.

It talks to the API directly. The `iqua-softener` package on PyPI targets
the older `apioem.ecowater.com` API and only exposes 14 fields.

## What gets logged

Every 5 minutes, per softener:

| Table | What |
|---|---|
| `water_softeners` | serial, nickname, model, firmware, and the current iQua settings (JSONB) |
| `water_softener_logs` | the readings, scaled to real units. One row per change. Signal and flow are stored but not deduped. |
| `water_softener_packets` | every poll as-is: all ~120 raw controller properties plus iQua's enriched block (JSONB) |

Once an hour:

| Table | What |
|---|---|
| `water_softener_regenerations` | regeneration history: start, end, duration |
| `water_softener_alerts` | alert history: flow monitor, salt, resin, disconnects, shutoff valve, ... |

A softener's first run backfills its whole regeneration and alert history.

The backend does the scaling (`routers/water_softener.py`
`extract_readings`), so the raw properties stay reprocessable. The controller
sends some values as scaled integers:
- `avg_days_between_regens` is in hundredths;
- `total_salt_use_lbs`, `total_rock_removed_lbs`, `capacity_remaining_percent`,
  `average_exhaustion_percent`, `peak_water_flow_gpm` and `current_water_flow_gpm`
  are in tenths;
- `avg_salt_per_regen_lbs` and `daily_avg_rock_removed_lbs` are in ten-thousandths.

## Setup

```sh
cp .env.example .env          # IQUA_EMAIL / IQUA_PASSWORD = the iQua app login
uv venv && uv pip install -r requirements.txt
.venv/bin/python iqua_softener.py --login     # once; asks for the emailed code if iQua sends one
.venv/bin/python iqua_softener.py --dump      # optional: every endpoint's JSON -> iqua_dump.json
.venv/bin/python iqua_softener.py --push-api  # what the timer runs
```

`--login` saves the access and refresh tokens to `iqua_tokens.json`. Later
runs refresh them silently. A full login only happens if the refresh token
is rejected.

If that full login needs an emailed code, the timer run fails with a message
saying so. Run `--login` by hand again to fix it.

On the Pi, Ansible deploys this app as `sensors-app-iqua-softener` (a
5-minute timer). If the first timer run reports that a login code is needed,
do one of these:

```sh
sudo -u sensors-app /srv/sensors-app/iqua-softener/.venv/bin/python \
  /srv/sensors-app/iqua-softener/iqua_softener.py --login
```

or copy a working `iqua_tokens.json` from your Mac into
`/srv/sensors-app/iqua-softener/`, owned by `sensors-app` with mode `600`.

## Be gentle

iQua has locked accounts that polled every few seconds, and its `/live`
websocket is explicitly throttled. Five minutes means about 6 calls per run
for two units, plus the hourly history. Polling is read-only: nothing here
sends commands or changes settings.

`IQUA_SERIALS` (comma-separated) limits polling to particular units. When
it's blank, every softener on the account is polled.
