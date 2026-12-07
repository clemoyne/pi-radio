#!/usr/bin/env python3
"""Store and dashboard for Green Button (ESPI) electricity-usage data.

Toronto Hydro's Honeywell/Elster A4 meter reports 15-minute interval energy,
and the sanctioned way to get it is Green Button "Download My Data": an ESPI
Atom-XML file the customer downloads from the utility. This service parses that
file into SQLite and serves a dashboard. (The meter's own 900 MHz RF LAN is
encrypted and not read here.)

    GET  /hydro/                     the page (www/index.html next to this file)
    GET  /hydro/api/summary          totals, range, latest interval, peak demand, uploads
    GET  /hydro/api/series           ?res=interval|hour|day&days=N (window from the latest data)
    GET  /hydro/api/days             ?days=N  per-day import/export/net/peak, newest first
    POST /hydro/api/upload           a Green Button .xml file as the request body; parsed and stored

Intervals are keyed by (start, duration, flow), so re-uploading an overlapping
file is harmless and a newer file overwrites an earlier estimate for the same
slot. flow is 0 for energy delivered to the house (import) and 1 for energy
sent back (export), read from each ReadingType's flowDirection, so net metering
shows both.

    python3 hydrostore.py [--port 8099] [--db /mnt/data/hydro/hydro.db]
    python3 hydrostore.py import FILE.xml [--db ...]      load a file from the Pi itself
"""
import argparse
import json
import os
import sqlite3
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "www", "index.html")
MAX_UPLOAD = 64 * 1024 * 1024        # a year of 15-min data is ~a few MB; cap generously
LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS intervals (
    start    INTEGER NOT NULL,       -- unix time the interval begins
    duration INTEGER NOT NULL,       -- seconds (900 for 15-minute data)
    flow     INTEGER NOT NULL,       -- 0 import (delivered), 1 export (received)
    wh       REAL    NOT NULL,       -- energy in watt-hours
    PRIMARY KEY (start, duration, flow)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS uploads (
    id       INTEGER PRIMARY KEY,
    received INTEGER NOT NULL,
    name     TEXT,
    added    INTEGER NOT NULL,       -- new intervals
    updated  INTEGER NOT NULL,       -- intervals whose value changed
    first    INTEGER,
    last     INTEGER,
    flows    TEXT                    -- e.g. "import" or "import,export"
);
"""


def localname(el):
    return el.tag.rsplit("}", 1)[-1]


def _int(el, default=None):
    try:
        return int((el.text or "").strip())
    except (AttributeError, ValueError):
        return default


def parse_espi(xml_bytes):
    """Return (rows, flows) from a Green Button / ESPI document.

    rows is a list of (start, duration, flow, wh). flows is the set of flow
    buckets seen. Namespaces vary between utilities, so elements are matched by
    their local tag name.
    """
    root = ET.fromstring(xml_bytes)
    reading_types = {}   # self-href -> {"mult", "flow"}
    mr_related = {}      # MeterReading self-href -> [related hrefs]
    blocks = []          # (IntervalBlock element, [candidate reading-type hrefs])

    entries = [e for e in root.iter() if localname(e) == "entry"]
    for entry in entries:
        self_href, related = None, []
        for link in entry:
            if localname(link) == "link":
                if link.get("rel") == "self":
                    self_href = link.get("href")
                elif link.get("rel") == "related":
                    related.append(link.get("href"))
        content = next((c for c in entry if localname(c) == "content"), None)
        for obj in (content if content is not None else []):
            name = localname(obj)
            if name == "ReadingType":
                mult = flow = None
                for child in obj:
                    cn = localname(child)
                    if cn == "powerOfTenMultiplier":
                        mult = _int(child, 0)
                    elif cn == "flowDirection":
                        flow = _int(child)
                reading_types[self_href] = {"mult": mult if mult is not None else 0, "flow": flow}
            elif name == "MeterReading":
                mr_related[self_href] = related
            elif name == "IntervalBlock":
                cands = list(related)
                # An IntervalBlock href is ".../MeterReading/x/IntervalBlock/y";
                # its MeterReading's related links name the ReadingType.
                if self_href and "/IntervalBlock" in self_href:
                    cands += mr_related.get(self_href.split("/IntervalBlock")[0], [])
                blocks.append((obj, cands))

    # Fallback: documents that are a bare IntervalBlock with no <entry> wrapper.
    if not blocks:
        for obj in root.iter():
            if localname(obj) == "IntervalBlock":
                blocks.append((obj, []))
        if not reading_types:
            for obj in root.iter():
                if localname(obj) == "ReadingType":
                    mult = flow = None
                    for child in obj:
                        cn = localname(child)
                        if cn == "powerOfTenMultiplier":
                            mult = _int(child, 0)
                        elif cn == "flowDirection":
                            flow = _int(child)
                    reading_types[None] = {"mult": mult if mult is not None else 0, "flow": flow}

    def reading_type_for(cands):
        for href in cands:
            if href in reading_types:
                return reading_types[href]
        for href in cands:                                   # match on the ReadingType id alone
            for rt_href, rt in reading_types.items():
                if rt_href and href and rt_href.rstrip("/").endswith(href.rstrip("/").rsplit("/", 1)[-1]):
                    return rt
        if len(reading_types) == 1:
            return next(iter(reading_types.values()))
        return {"mult": 0, "flow": None}

    rows, flows = [], set()
    for block, cands in blocks:
        rt = reading_type_for(cands)
        mult, fd = rt["mult"], rt["flow"]
        flow = 1 if fd == 19 else 0                          # 19 = reverse (export); else delivered
        scale = 10.0 ** mult
        for ir in block:
            if localname(ir) != "IntervalReading":
                continue
            start = duration = value = None
            for child in ir:
                cn = localname(child)
                if cn == "timePeriod":
                    for g in child:
                        if localname(g) == "start":
                            start = _int(g)
                        elif localname(g) == "duration":
                            duration = _int(g)
                elif cn == "value":
                    value = _int(child)
            if start is None or not duration or value is None:
                continue
            rows.append((start, duration, flow, value * scale))
            flows.add(flow)
    return rows, flows


def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.executescript(SCHEMA)
    return db


def store_rows(db, rows, name, now):
    """Insert/update intervals. Returns (added, updated, first, last, flows)."""
    added = updated = 0
    first = last = None
    flows = set()
    with LOCK:
        for start, duration, flow, wh in rows:
            prev = db.execute("SELECT wh FROM intervals WHERE start=? AND duration=? AND flow=?",
                              (start, duration, flow)).fetchone()
            if prev is None:
                added += 1
            elif abs(prev[0] - wh) > 1e-6:
                updated += 1
            db.execute("INSERT OR REPLACE INTO intervals (start, duration, flow, wh) VALUES (?, ?, ?, ?)",
                       (start, duration, flow, wh))
            first = start if first is None else min(first, start)
            last = start if last is None else max(last, start)
            flows.add(flow)
        flow_txt = ",".join(n for f, n in ((0, "import"), (1, "export")) if f in flows)
        db.execute("INSERT INTO uploads (received, name, added, updated, first, last, flows) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (now, name, added, updated, first, last, flow_txt))
        db.commit()
    return added, updated, first, last, flow_txt


def latest(db):
    return db.execute("SELECT MAX(start + duration) FROM intervals").fetchone()[0]


def summary(db):
    now = int(time.time())
    count, first, last_start = db.execute(
        "SELECT COUNT(DISTINCT start), MIN(start), MAX(start) FROM intervals").fetchone()
    imp = db.execute("SELECT COALESCE(SUM(wh),0) FROM intervals WHERE flow=0").fetchone()[0]
    exp = db.execute("SELECT COALESCE(SUM(wh),0) FROM intervals WHERE flow=1").fetchone()[0]
    has_export = db.execute("SELECT 1 FROM intervals WHERE flow=1 LIMIT 1").fetchone() is not None
    res_s = db.execute("SELECT duration FROM intervals GROUP BY duration ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
    res_s = res_s[0] if res_s else None
    last_iv = None
    if last_start is not None:
        imp_wh = db.execute("SELECT wh FROM intervals WHERE start=? AND flow=0", (last_start,)).fetchone()
        exp_wh = db.execute("SELECT wh FROM intervals WHERE start=? AND flow=1", (last_start,)).fetchone()
        dur = db.execute("SELECT duration FROM intervals WHERE start=? LIMIT 1", (last_start,)).fetchone()[0]
        last_iv = {"start": last_start, "duration": dur,
                   "import_wh": imp_wh[0] if imp_wh else None, "export_wh": exp_wh[0] if exp_wh else None}
    # Peak demand: the highest-energy import interval, as average kW over the interval.
    peak = db.execute("SELECT start, duration, wh FROM intervals WHERE flow=0 ORDER BY wh DESC LIMIT 1").fetchone()
    peak_kw = None
    if peak and peak[1]:
        peak_kw = {"start": peak[0], "kw": peak[2] / (peak[1] / 3600.0) / 1000.0}
    ups = [dict(zip(("id", "received", "name", "added", "updated", "first", "last", "flows"), r))
           for r in db.execute("SELECT id, received, name, added, updated, first, last, flows FROM uploads ORDER BY id DESC LIMIT 20")]
    return {"now": now, "count": count, "first": first, "last_start": last_start, "last_end": latest(db),
            "import_kwh": imp / 1000.0, "export_kwh": exp / 1000.0, "net_kwh": (imp - exp) / 1000.0,
            "has_export": has_export, "resolution_s": res_s, "last_interval": last_iv,
            "peak_kw": peak_kw, "uploads": ups}


def series(db, res, t0, t1):
    """Buckets of import/export Wh in [t0, t1). res: interval | hour | day."""
    if res == "interval":
        rows = db.execute("SELECT start, duration, flow, wh FROM intervals WHERE start>=? AND start<? ORDER BY start",
                          (t0, t1)).fetchall()
        by = {}
        for start, dur, flow, wh in rows:
            b = by.setdefault(start, {"t": start, "duration": dur, "imp_wh": 0.0, "exp_wh": 0.0})
            b["exp_wh" if flow else "imp_wh"] += wh
        return sorted(by.values(), key=lambda b: b["t"])
    fmt = {"hour": "%Y-%m-%dT%H:00", "day": "%Y-%m-%d"}[res]
    rows = db.execute(
        "SELECT strftime(?, start, 'unixepoch', 'localtime') g, flow, SUM(wh) "
        "FROM intervals WHERE start>=? AND start<? GROUP BY g, flow", (fmt, t0, t1)).fetchall()
    by = {}
    for g, flow, wh in rows:
        b = by.setdefault(g, {"label": g, "imp_wh": 0.0, "exp_wh": 0.0})
        b["exp_wh" if flow else "imp_wh"] += wh
    parse = "%Y-%m-%dT%H:00" if res == "hour" else "%Y-%m-%d"
    out = []
    for g, b in by.items():
        b["t"] = int(time.mktime(time.strptime(g, parse)))     # local-time bucket start, DST-aware
        out.append(b)
    return sorted(out, key=lambda b: b["t"])


def days_table(db, days):
    last = db.execute("SELECT MAX(start) FROM intervals").fetchone()[0]
    if last is None:
        return []
    t0 = last - days * 86400
    rows = db.execute(
        "SELECT strftime('%Y-%m-%d', start, 'unixepoch', 'localtime') d, "
        "COALESCE(SUM(CASE WHEN flow=0 THEN wh END),0), "
        "COALESCE(SUM(CASE WHEN flow=1 THEN wh END),0), "
        "MAX(CASE WHEN flow=0 THEN wh/(duration/3600.0) END), COUNT(DISTINCT start) "
        "FROM intervals WHERE start>=? GROUP BY d ORDER BY d DESC", (t0,)).fetchall()
    return [{"day": d, "import_kwh": imp / 1000.0, "export_kwh": exp / 1000.0,
             "net_kwh": (imp - exp) / 1000.0, "peak_kw": (pk / 1000.0) if pk else None, "n": n}
            for d, imp, exp, pk, n in rows]


def make_handler(db_path):
    local = threading.local()

    def db():
        if not hasattr(local, "db"):
            local.db = connect(db_path)
        return local.db

    class Handler(BaseHTTPRequestHandler):
        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            params = dict(p.partition("=")[::2] for p in query.split("&") if p)
            if path == "/hydro":
                self.send_response(302)
                self.send_header("Location", "/hydro/")
                self.end_headers()
            elif path == "/hydro/":
                try:
                    with open(PAGE, "rb") as f:
                        body = f.read()
                except OSError:
                    return self._json(500, {"error": "page missing"})
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/hydro/api/summary":
                self._json(200, summary(db()))
            elif path == "/hydro/api/series":
                res = params.get("res", "day")
                if res not in ("interval", "hour", "day"):
                    return self._json(400, {"error": "res must be interval, hour or day"})
                try:
                    days = max(1, int(params.get("days") or 7))
                except ValueError:
                    return self._json(400, {"error": "days must be a number"})
                last = latest(db()) or int(time.time())
                self._json(200, {"now": int(time.time()), "res": res, "from": last - days * 86400,
                                 "to": last, "series": series(db(), res, last - days * 86400, last)})
            elif path == "/hydro/api/days":
                try:
                    days = max(1, int(params.get("days") or 60))
                except ValueError:
                    return self._json(400, {"error": "days must be a number"})
                self._json(200, {"now": int(time.time()), "days": days_table(db(), days)})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.partition("?")[0]
            if path not in ("/hydro/api/upload", "/hydro"):
                return self._json(404, {"error": "not found"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self._json(400, {"error": "no file in the request body"})
            if n > MAX_UPLOAD:
                return self._json(413, {"error": "file too large"})
            raw = self.rfile.read(n)
            name = self.headers.get("X-Filename", "")[:120]
            try:
                rows, _ = parse_espi(raw)
            except ET.ParseError as e:
                return self._json(400, {"error": "not valid XML: %s" % e})
            if not rows:
                return self._json(400, {"error": "no interval readings found; is this a Green Button usage file?"})
            added, updated, first, last, flows = store_rows(db(), rows, name, int(time.time()))
            log("upload %s: %d readings, %d new, %d changed, %s–%s, flows %s" % (
                name or "(unnamed)", len(rows), added, updated,
                day(first), day(last), flows or "import"))
            self._json(200, {"ok": True, "readings": len(rows), "added": added, "updated": updated,
                             "first": first, "last": last, "flows": flows})

        def log_message(self, fmt, *args):
            pass

    return Handler


def day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t)) if t else "–"


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    sys.stdout.flush()


def import_file(db_path, path):
    with open(path, "rb") as f:
        rows, _ = parse_espi(f.read())
    if not rows:
        print("no interval readings found in", path)
        return
    db = connect(db_path)
    added, updated, first, last, flows = store_rows(db, rows, os.path.basename(path), int(time.time()))
    print("imported %d reading(s) from %s: %d new, %d changed, %s–%s, flows %s"
          % (len(rows), path, added, updated, day(first), day(last), flows or "import"))


def main():
    ap = argparse.ArgumentParser(description="Store and dashboard for Green Button electricity data.")
    ap.add_argument("command", nargs="?", choices=["serve", "import"], default="serve")
    ap.add_argument("file", nargs="?", help="for import: a Green Button .xml file")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--db", default="hydro.db")
    a = ap.parse_args()
    if a.command == "import":
        if not a.file:
            ap.error("import needs a file")
        return import_file(a.db, a.file)
    connect(a.db).close()
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(a.db))
    log("listening on port %d, database %s" % (a.port, a.db))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
