# hydro — Green Button electricity dashboard

Tracks household electricity use from **Green Button** data, the utility's own
export of the meter's 15-minute interval readings. The Toronto Hydro meter here
is a Honeywell/Elster A4 (GridStream RF LAN); its over-the-air telemetry is
encrypted and is *not* read — Green Button is the sanctioned path to the same
numbers.

## Pieces

- `hydrostore.py` — stdlib-only HTTP service. Parses Green Button / ESPI
  Atom-XML into SQLite and serves the dashboard and API.
- `www/index.html` — the dashboard (SVG bar charts, per-day table, file upload).
- `hydrostore.service` — systemd unit (runs as `pi`, port 8099).

## Deploy (on sdrpi)

    sudo install -d -o pi -g pi /mnt/data/hydro /mnt/data/hydro/app
    rsync -a hydrostore.py www /mnt/data/hydro/app/
    sudo cp hydrostore.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now hydrostore

The scanner proxies `/hydro/` and `/hydro/api/<name>` to `127.0.0.1:8099`
(GET, plus POST for `upload`), so the page lives at
http://sdrpi.local:8080/hydro/ alongside the other services.

## Getting data in

1. Sign in to Toronto Hydro MyAccount → **My Usage** → **Green Button →
   Download My Data**, pick the date range, format **XML**.
2. On the dashboard, drop the `.xml` file on the **Add Green Button data** card
   (or `POST` it to `/hydro/api/upload`). Re-uploading overlapping ranges is
   safe — intervals are keyed by (start, duration, flow) and replaced, so a
   newer file just overwrites an earlier estimate.

Or load a file straight from the Pi:

    python3 /mnt/data/hydro/app/hydrostore.py import FILE.xml --db /mnt/data/hydro/hydro.db

## Data model

`intervals(start, duration, flow, wh)` — one row per interval and direction;
`flow` is 0 for energy delivered to the house (import) and 1 for energy sent
back (export / net metering), from each ReadingType's `flowDirection`.
`uploads` logs each file. Nothing is pruned (a decade of 15-min data is tiny).

## API

- `GET /hydro/api/summary` — totals, date range, latest interval, peak demand, uploads.
- `GET /hydro/api/series?res=interval|hour|day&days=N` — buckets of import/export Wh, windowed back from the latest data.
- `GET /hydro/api/days?days=N` — per-day import/export/net/peak, newest first.
- `POST /hydro/api/upload` — a Green Button `.xml` file as the request body.

## Privacy

Usage data is personal: like the scale, it's **not** on the friends site's
allow list. Through remotegate a signed-in owner can see it; uploads are a POST,
so they're owner-only automatically.
