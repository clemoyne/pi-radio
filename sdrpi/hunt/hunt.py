#!/usr/bin/env python3
"""Signal hunt: the scanner's "Signal hunt" radio mode. Run by the scanner as a child process that owns the HackRF
until the scanner stops it (SIGTERM).

Between sessions it sweeps 24-1800 MHz with hackrf_sweep and keeps, per 100 kHz bin and hour, how often the bin was
busy and how strong it got (survey.npz). That costs nothing. Every few days, as the monthly API budget allows, it runs
a session: Claude gets the strongest signals nothing has explained yet, and tools to capture IQ, look at spectrograms,
and run decoders (rtl_433, multimon-ng, DSD-FME, a bit slicer). It records what it works out as findings.

What leaves the house: frequencies, power figures, spectrogram images and decoder output. Message contents of pagers
and DTMF are cut out before Claude sees them, and device addresses (sensor IDs, pager capcodes, radio IDs) are
replaced with per-session aliases.

Usage: hunt.py run --budget DOLLARS"""
import argparse
import base64
import calendar
import datetime
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import threading
import time
import traceback
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import signal as sps

ROOT = Path(os.environ.get("HUNT_DATA", "/mnt/data/scanner/hunt"))
DB_PATH = ROOT / "hunt.db"
CAPTURES = ROOT / "captures"
IMAGES = ROOT / "img"
STATUS = ROOT / "status.json"
SURVEY_PATH = ROOT / "survey.npz"
KEY_FILE = ROOT / "anthropic.key"
RUN_NOW = ROOT / "run-now"  # the scanner page's "Run a session now" creates this
CHANNELS_FILE = Path("/mnt/data/scanner/app/channels.json")
SETTINGS_FILE = Path("/mnt/data/scanner/settings.json")  # hunt_budget, set on the scanner page
DSD_FME = Path("/mnt/data/scanner/decoders/bin/dsd-fme")

MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
EFFORT = "medium"
MAX_TOKENS = 6000
# $ per million tokens: input, output, cache read, cache write (5 minutes). A fallback model is billed at its own rates;
# anything not listed is priced at the dearest Opus rates so the budget errs on the safe side.
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.20, 5.0), "claude-opus-5": (5.0, 25.0, 0.50, 6.25),
          "claude-opus-4-8": (5.0, 25.0, 0.50, 6.25)}
DEAREST = (5.0, 25.0, 0.50, 6.25)
TYPICAL_OUTPUT = 1000  # tokens a tool step usually writes, thinking included (the first sessions averaged ~550); for pacing,
# not for the monthly cap, which assumes MAX_TOKENS
IMAGE_TOKENS = 1600  # upper bound for one of our PNGs
SESSION_MAX_USD = 0.75
SESSION_MIN_USD = 0.30  # an automatic session waits until the month's budget has accrued at least this much
SESSION_FLOOR_USD = 0.05  # no session starts with a smaller cap than this (scheduled ones share out what's left)
SKIP_BACKOFF_S = 600  # after a session is skipped, wait this long before trying again
SESSION_MIN_GAP_S = 12 * 3600
SESSION_MAX_TURNS = 24
SURVEY_MIN_S = 2 * 3600  # survey time needed before the first automatic session

SWEEP_MHZ = (24, 1800)
SWEEP_BIN_HZ = 100_000
SWEEP_COUNT = (SWEEP_MHZ[1] - SWEEP_MHZ[0]) * 1_000_000 // SWEEP_BIN_HZ
BUSY_DB = 10.0  # above the local floor (median of its 5 MHz sweep segment) counts as busy
GAINS = {"low": ["-a", "0", "-l", "16", "-g", "16"], "normal": ["-a", "0", "-l", "32", "-g", "30"],
         "high": ["-a", "0", "-l", "40", "-g", "40"]}
RATES = (2, 4, 8, 10)  # MS/s; each divides down to 1 MS/s and 50 kS/s exactly
MAX_SAMPLES = 40_000_000  # per capture: 80 MB on disk, 5 s at 8 MS/s or 20 s at 2 MS/s
CAPTURES_MAX_BYTES = 3 * 10**9
TEXT_LIMIT = 4000

stops = np.array([[8, 12, 28], [14, 40, 78], [22, 92, 140], [60, 160, 196], [150, 218, 232], [240, 252, 255]], np.float32)
LUT = np.stack([np.interp(np.linspace(0, 1, 256), np.linspace(0, 1, 6), stops[:, c]) for c in range(3)], 1).astype(np.uint8)


class Stop(Exception):
    """The scanner wants the radio back."""


def on_term(_sig, _frame):
    raise Stop()


def log(*parts):
    print(time.strftime("%F %T"), "hunt:", *parts, flush=True)


def reset_hackrf():
    """Resets the HackRF before a sweep. After any plain receive (a go-around recording, a capture) hackrf_sweep gets no
    data until the HackRF is reset, and that failed sweep also stops plain receiving from working (found 6 Dec 2026)."""
    try:
        code = subprocess.run(["hackrf_spiflash", "-R"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=15).returncode
    except subprocess.TimeoutExpired:
        code = "timeout"
    if code != 0:
        log("hackrf reset failed", code)
    time.sleep(4)


def db():
    con = sqlite3.connect(str(DB_PATH), timeout=10)
    con.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, started REAL, ended REAL, trigger TEXT, reason TEXT,
            cost REAL DEFAULT 0, summary TEXT);
        CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, t REAL, session INTEGER, model TEXT, input INTEGER,
            output INTEGER, cache_read INTEGER, cache_write INTEGER, cost REAL);
        CREATE TABLE IF NOT EXISTS steps (id INTEGER PRIMARY KEY, session INTEGER, t REAL, kind TEXT, text TEXT, image TEXT);
        CREATE TABLE IF NOT EXISTS findings (id INTEGER PRIMARY KEY, t REAL, session INTEGER, mhz REAL, width_khz REAL,
            name TEXT, category TEXT, modulation TEXT, decoder TEXT, confidence TEXT, summary TEXT, image TEXT, capture TEXT);
        CREATE INDEX IF NOT EXISTS calls_t ON calls (t);
        CREATE INDEX IF NOT EXISTS steps_session ON steps (session);
    """)
    return con


STATE = {}


def status(**kw):
    STATE.update(kw, updated=time.time())
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE))
    tmp.replace(STATUS)


# ---------------------------------------------------------------- budget

def month_start(now=None):
    d = datetime.datetime.fromtimestamp(now or time.time())
    return datetime.datetime(d.year, d.month, 1).timestamp()


def month_fraction(now=None):
    now = now or time.time()
    d = datetime.datetime.fromtimestamp(now)
    days = calendar.monthrange(d.year, d.month)[1]
    return (now - month_start(now)) / (days * 86400), days


def month_spent(con):
    return con.execute("SELECT COALESCE(SUM(cost), 0) FROM calls WHERE t >= ?", (month_start(),)).fetchone()[0]


def accrued(con, budget):
    """The month's budget builds up evenly from the 1st; what has built up and not been spent."""
    return budget * month_fraction()[0] - month_spent(con)


def next_session_at(con, budget):
    spent, days = month_spent(con), month_fraction()[1]
    last = con.execute("SELECT MAX(started) FROM sessions").fetchone()[0] or 0
    if every():
        return max(time.time(), last + every()[0] - 60)
    need = (SESSION_MIN_USD + spent) / budget if budget > 0 else 9
    if need > 1:  # not this month: early next month
        d = datetime.datetime.fromtimestamp(month_start())
        first = datetime.datetime(d.year + (d.month == 12), d.month % 12 + 1, 1).timestamp()
        return max(first + SESSION_MIN_USD / budget * 30 * 86400 if budget > 0 else first, last + SESSION_MIN_GAP_S)
    return max(month_start() + need * days * 86400, last + SESSION_MIN_GAP_S)


def price(model, usage):
    p = PRICES.get(model, DEAREST)
    n = lambda v: v or 0
    return (n(usage.input_tokens) * p[0] + n(usage.output_tokens) * p[1] + n(getattr(usage, "cache_read_input_tokens", 0)) * p[2]
            + n(getattr(usage, "cache_creation_input_tokens", 0)) * p[3]) / 1e6


# ---------------------------------------------------------------- background survey

class Survey:
    """Per hour of the day, for each 100 kHz bin: sweeps it was busy in and its strongest level over the local floor."""

    def __init__(self):
        self.hours = np.full(24, -1, np.int64)
        self.busy = np.zeros((24, SWEEP_COUNT), np.uint16)
        self.sweeps = np.zeros(24, np.int32)
        self.peak = np.zeros((24, SWEEP_COUNT), np.float16)
        self.secs = np.zeros(24, np.float64)  # seconds actually spent sweeping in each hour
        try:
            z = np.load(SURVEY_PATH)
            self.hours, self.busy, self.sweeps, self.peak, self.secs = z["hours"], z["busy"], z["sweeps"], z["peak"], z["secs"]
        except (OSError, KeyError, ValueError):
            pass
        self.saved = time.time()
        self.last_line = None

    def slot(self, now):
        hour = int(now // 3600)
        i = hour % 24
        if self.hours[i] != hour:
            self.hours[i], self.busy[i], self.sweeps[i], self.peak[i], self.secs[i] = hour, 0, 0, 0, 0
        return i

    def save(self):
        tmp = ROOT / "survey.tmp.npz"
        np.savez(tmp, hours=self.hours, busy=self.busy, sweeps=self.sweeps, peak=self.peak, secs=self.secs)
        tmp.replace(SURVEY_PATH)
        self.saved = time.time()

    def seconds(self, hours=24):
        """How long the sweep has run in the last so many hours."""
        cut = int(time.time() // 3600) - hours
        return float(self.secs[self.hours > cut].sum())

    def ingest_line(self, line, row, now):
        parts = line.split(",")
        if len(parts) < 7:
            return False
        try:
            low = int(parts[2])
            values = np.array(parts[6:], dtype=np.float32)
        except ValueError:
            return False
        first = (low - SWEEP_MHZ[0] * 1_000_000) // SWEEP_BIN_HZ
        if first < 0 or first + len(values) > SWEEP_COUNT:
            return False
        above = values - np.median(values)
        i = self.slot(now)
        if self.last_line is not None:
            self.secs[i] += min(now - self.last_line, 1.0)
        self.last_line = now
        sl = slice(first, first + len(values))
        self.busy[i, sl] += (above > BUSY_DB).astype(np.uint16)
        np.maximum(self.peak[i, sl], above.astype(np.float16), out=self.peak[i, sl])
        if first == 0:
            self.sweeps[i] += 1
        return True


def channel_names():
    try:
        return [(c["mhz"], c["name"]) for c in json.loads(CHANNELS_FILE.read_text()) if not c.get("system")]
    except (OSError, ValueError, KeyError):
        return []


CHANNEL_NAMES = None


def known_near(lo, hi):
    global CHANNEL_NAMES
    if CHANNEL_NAMES is None:
        CHANNEL_NAMES = channel_names()
    names = sorted({n for m, n in CHANNEL_NAMES if lo - 0.0125 <= m <= hi + 0.0125})
    return names[:2] + ([f"+{len(names) - 2} more"] if len(names) > 2 else [])


def findings_near(con, lo, hi):
    rows = con.execute("SELECT name FROM findings WHERE mhz BETWEEN ? AND ? ORDER BY id DESC LIMIT 1",
                       (lo - 0.05, hi + 0.05)).fetchall()
    return rows[0][0] if rows else None


def group_peaks(peak, duty, start_hz, bin_hz, min_db=12.0, min_duty=0.002):
    hot = np.flatnonzero((peak >= min_db) & (duty >= min_duty))
    if not len(hot):
        return []
    out = []
    for g in np.split(hot, np.flatnonzero(np.diff(hot) > 2) + 1):
        top = g[np.argmax(peak[g])]
        out.append({"mhz": (start_hz + (top + 0.5) * bin_hz) / 1e6, "lo": (start_hz + g[0] * bin_hz) / 1e6,
                    "hi": (start_hz + (g[-1] + 1) * bin_hz) / 1e6, "peak": float(peak[g].max()),
                    "duty": float(duty[g].max()), "bins": g})
    return out


def survey_peaks(survey, con, min_mhz=24, max_mhz=1800, hours=24, limit=40, unexplained_only=True):
    cut = int(time.time() // 3600) - int(hours)
    use = (survey.hours > cut) & (survey.sweeps > 0)
    if not use.any():
        return "No survey data yet."
    sweeps = int(survey.sweeps[use].sum())
    duty = survey.busy[use].sum(axis=0) / sweeps
    peak = survey.peak[use].astype(np.float32).max(axis=0)
    by_hour = survey.busy[use] / np.maximum(survey.sweeps[use], 1)[:, None]
    local_hours = [datetime.datetime.fromtimestamp(h * 3600).hour for h in survey.hours[use]]
    lo_bin = max(0, int((min_mhz - SWEEP_MHZ[0]) * 1e6 // SWEEP_BIN_HZ))
    hi_bin = min(SWEEP_COUNT, int((max_mhz - SWEEP_MHZ[0]) * 1e6 // SWEEP_BIN_HZ))
    mask = np.zeros(SWEEP_COUNT, bool)
    mask[lo_bin:hi_bin] = True
    groups = group_peaks(np.where(mask, peak, 0), duty, SWEEP_MHZ[0] * 1e6, SWEEP_BIN_HZ)
    lines = []
    for g in sorted(groups, key=lambda g: -g["peak"]):
        found = findings_near(con, g["lo"], g["hi"])
        if found and unexplained_only:
            continue
        active = sorted({local_hours[k] for k in range(len(local_hours)) if by_hour[k, g["bins"]].max() > 0.001})
        hrs = f"{len(active)}/{len(local_hours)} h" + (f" ({','.join(map(str, active))})" if len(active) <= 6 else "")
        extra = [f"finding: {found}"] if found else []
        extra += [f"listed: {n}" for n in known_near(g["lo"], g["hi"])]
        lines.append(f'{g["mhz"]:9.3f} MHz  span {g["lo"]:.1f}-{g["hi"]:.1f}  peak {g["peak"]:4.0f} dB  busy {100 * g["duty"]:5.1f}%  '
                     f'heard in {hrs}' + (f'  [{"; ".join(extra)}]' if extra else ""))
        if len(lines) >= limit:
            break
    head = (f"{min_mhz}-{max_mhz} MHz, last {hours} h ({sweeps} sweeps, 100 kHz bins). Peak is dB over the local floor; "
            f"busy is the share of sweeps more than {BUSY_DB:.0f} dB over it.")
    return head + "\n" + ("\n".join(lines) if lines else "Nothing stands out.")


# ---------------------------------------------------------------- DSP helpers

def capture_meta(cid):
    if not re.fullmatch(r"c\d+", str(cid)):
        raise ValueError("unknown capture id")
    meta = CAPTURES / f"{cid}.json"
    if not meta.exists():
        raise ValueError(f"no capture {cid}; captures from earlier sessions may have been deleted")
    return json.loads(meta.read_text())


def iq_chunks(path, chunk):
    raw = np.memmap(path, np.int8, "r")
    for s in range(0, len(raw) // 2, chunk):
        a = raw[2 * s: 2 * (s + chunk)].astype(np.float32)
        yield s, a[: len(a) // 2 * 2].view(np.complex64)


def channelize(cap, mhz, width_hz, out_rate):
    """The signal at mhz, low-passed to width_hz and decimated to about out_rate (a divisor of the capture's rate)."""
    rate = cap["rate"]
    d = max(1, int(rate // out_rate))
    out_rate = rate / d
    offset = mhz * 1e6 - cap["center_mhz"] * 1e6
    if abs(offset) > rate * 0.45:
        raise ValueError(f"{mhz} MHz is outside capture {cap['id']} ({cap['center_mhz'] - rate / 2e6:.3f}-"
                         f"{cap['center_mhz'] + rate / 2e6:.3f} MHz)")
    cutoff = min(width_hz / 2 * 1.15, out_rate * 0.45)
    sos = sps.butter(8, cutoff / (rate / 2), output="sos")
    zi = np.zeros((sos.shape[0], 2), np.complex128)
    out = []
    for s, iq in iq_chunks(CAPTURES / f"{cap['id']}.cs8", d * 131072):
        k = np.arange(s, s + len(iq), dtype=np.float64)
        y, zi = sps.sosfilt(sos, iq * np.exp(-2j * np.pi * offset / rate * k), zi=zi)
        out.append(y[::d])
    return np.concatenate(out).astype(np.complex64), out_rate


def discriminator(y):
    return np.angle(y[1:] * np.conj(y[:-1]))


def bursts_of(env_db, rate, min_s=0.0005):
    floor = np.percentile(env_db, 20)
    top = np.percentile(env_db, 99.5)
    if top - floor < 6:
        return [], floor, top
    thr = floor + max(6.0, 0.4 * (top - floor))
    on = env_db > thr
    # close small gaps (bit-level dropouts in OOK) so a packet counts as one burst
    gap = max(1, int(rate * 0.002))
    edges = np.flatnonzero(np.diff(np.r_[0, on.astype(np.int8), 0]))
    spans = [[a, b] for a, b in zip(edges[::2], edges[1::2])]
    merged = []
    for a, b in spans:
        if merged and a - merged[-1][1] <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged if (b - a) / rate >= min_s], floor, top


def smooth_db(y, rate, tau_s=0.0002):
    n = max(1, int(rate * tau_s))
    p = np.abs(y) ** 2
    if n > 1:
        p = np.convolve(p, np.ones(n) / n, mode="same")
    return 10 * np.log10(p + 1e-9)


def png(img):
    buf = io.BytesIO()
    img.convert("P", palette=Image.ADAPTIVE, colors=64).save(buf, "PNG", optimize=True)  # a fifth of the size
    return buf.getvalue()


def heat(w, floor, span=30.0):
    v = np.clip((w - floor - 3) / span, 0, 1)
    return LUT[(v ** 0.8 * 255).astype(np.uint8)]


def labelled(rgb, f_lo, f_hi, t_total, title):
    """A spectrogram (time down, frequency across) with MHz ticks on top and seconds on the left."""
    h, w = rgb.shape[:2]
    left, top = 52, 30
    img = Image.new("RGB", (w + left + 8, h + top + 4), (10, 10, 14))
    img.paste(Image.fromarray(rgb), (left, top))
    d = ImageDraw.Draw(img)
    d.text((left, 2), title, fill=(230, 230, 230))
    span = f_hi - f_lo
    step = [s for s in (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2) if span / s <= 8][0]
    f = np.ceil(f_lo / step) * step
    while f <= f_hi:
        x = left + (f - f_lo) / span * w
        d.line([(x, top - 4), (x, top)], fill=(200, 200, 200))
        d.text((x - 18, top - 15), f"{f:.3f}".rstrip("0").rstrip("."), fill=(200, 200, 200))
        f += step
    for k in range(5):
        y = top + k / 4 * (h - 1)
        d.text((2, y - 5), f"{k / 4 * t_total:.2f}s", fill=(200, 200, 200))
    return img


def plot(d, box, values, color, label, x0, x1):
    left, top, w, h = box
    d.rectangle([left, top, left + w, top + h], outline=(60, 60, 70))
    d.text((left + 4, top + 2), label, fill=(210, 210, 210))
    if len(values) < 2:
        return
    v = np.asarray(values, np.float64)
    if len(v) > w * 2:  # min/max per pixel column so fast edges survive
        k = len(v) // w
        v2 = v[: k * w].reshape(w, k)
        lo, hi = v2.min(axis=1), v2.max(axis=1)
    else:
        lo = hi = np.interp(np.linspace(0, len(v) - 1, w), np.arange(len(v)), v)
    a, b = np.percentile(v, 0.5), np.percentile(v, 99.5)
    if b - a < 1e-9:
        b = a + 1
    sy = lambda val: top + h - 4 - (np.clip(val, a, b) - a) / (b - a) * (h - 18)
    for x in range(w):
        d.line([(left + x, sy(lo[x])), (left + x, sy(hi[x]))], fill=color)
    d.text((left + 4, top + h - 14), f"{x0:.1f} ms", fill=(150, 150, 150))
    d.text((left + w - 60, top + h - 14), f"{x1:.1f} ms", fill=(150, 150, 150))


# ---------------------------------------------------------------- tools

class Tools:
    def __init__(self, con, survey, session):
        self.con, self.survey, self.session = con, survey, session
        self.aliases = {}

    def alias(self, kind, value):
        key = (kind, str(value))
        if key not in self.aliases:
            self.aliases[key] = f"{kind}-{sum(1 for k in self.aliases if k[0] == kind) + 1}"
        return self.aliases[key]

    # -- survey
    def t_survey_peaks(self, min_mhz=24, max_mhz=1800, hours=24, limit=40, unexplained_only=True):
        return survey_peaks(self.survey, self.con, float(min_mhz), float(max_mhz), int(min(max(hours, 1), 24)),
                            int(min(max(limit, 5), 80)), bool(unexplained_only))

    def t_sweep_now(self, min_mhz, max_mhz, bin_khz=25, seconds=10):
        lo, hi = int(np.floor(float(min_mhz))), int(np.ceil(float(max_mhz)))
        if not (1 <= lo < hi <= 6000) or hi - lo > 400:
            raise ValueError("pick a range inside 1-6000 MHz, at most 400 MHz wide")
        bin_hz = int(min(max(float(bin_khz), 5), 500) * 1000)
        seconds = min(max(float(seconds), 2), 30)
        count = (hi - lo) * 1_000_000 // bin_hz
        busy, peak, n = np.zeros(count), np.zeros(count, np.float32), 0
        reset_hackrf()  # a capture earlier in the session would leave the sweep with no data
        # hackrf_sweep buffers its output (the first lines reach a pipe after about 4.5 s), so stopping it on a timer
        # loses everything. Ask for a number of sweeps instead (it tunes about 350 20 MHz steps a second, and a single
        # step sweeps about 100 times a second) so it exits and flushes; the timer only guards against a stuck radio.
        steps = -(-(hi - lo) // 20)
        sweeps = max(2, int(seconds * min(100.0, 350.0 / steps)))
        proc = subprocess.Popen(["hackrf_sweep", "-f", f"{lo}:{hi}", "-w", str(bin_hz), "-N", str(sweeps)]
                                + GAINS["normal"][2:], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        guard = threading.Timer(seconds * 2 + 20, proc.terminate)
        guard.start()
        try:
            for line in proc.stdout:
                parts = line.split(",")
                if len(parts) < 7:
                    continue
                first = (int(parts[2]) - lo * 1_000_000) // bin_hz
                values = np.array(parts[6:], dtype=np.float32)
                if first < 0 or first + len(values) > count:
                    continue
                above = values - np.median(values)
                busy[first:first + len(values)] += above > BUSY_DB
                np.maximum(peak[first:first + len(values)], above, out=peak[first:first + len(values)])
                n += first == 0
        finally:
            guard.cancel()
            proc.terminate()
            proc.wait()
        groups = group_peaks(peak, busy / max(n, 1), lo * 1e6, bin_hz, 10.0, 0.0)
        lines = [f'{g["mhz"]:10.4f} MHz  span {g["lo"]:.4f}-{g["hi"]:.4f}  peak {g["peak"]:4.0f} dB  busy {100 * g["duty"]:5.1f}%'
                 for g in sorted(groups, key=lambda g: -g["peak"])[:40]]
        return f"Swept {lo}-{hi} MHz {n} times in {seconds:.0f}s at {bin_hz / 1000:g} kHz bins.\n" + ("\n".join(lines) or "Nothing over 10 dB.")

    # -- capture
    def t_capture(self, center_mhz, rate_msps=2, seconds=10, gain="normal"):
        center = float(center_mhz)
        if not 1 <= center <= 6000:
            raise ValueError("centre must be 1-6000 MHz")
        rate_msps = min(RATES, key=lambda r: abs(r - float(rate_msps)))
        rate = rate_msps * 1_000_000
        seconds = min(max(float(seconds), 0.2), MAX_SAMPLES / rate)
        n = int(rate * seconds)
        cid = f"c{int(time.time() * 10)}"
        path = CAPTURES / f"{cid}.cs8"
        reset_hackrf()  # one capture can leave the next with no data (session 12, 7 Dec 2026)
        r = subprocess.run(["hackrf_transfer", "-r", str(path), "-f", str(int(center * 1e6)), "-s", str(rate), "-n", str(n)]
                           + GAINS.get(gain, GAINS["normal"]), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           text=True, timeout=seconds + 30)
        if r.returncode != 0 or not path.exists():
            raise RuntimeError("hackrf_transfer failed: " + r.stderr.strip()[-300:])
        cap = {"id": cid, "center_mhz": center, "rate": rate, "seconds": round(seconds, 2), "gain": gain, "t": time.time()}
        (CAPTURES / f"{cid}.json").write_text(json.dumps(cap))
        prune_captures()
        text, img = self.analyse(cap)
        return text, img

    def analyse(self, cap):
        rate, center = cap["rate"], cap["center_mhz"] * 1e6
        nfft = 4096
        total = cap["seconds"]
        row_s = max(total / 360, nfft / rate)
        per_row = int(rate * row_s) // nfft * nfft
        win = np.hanning(nfft).astype(np.float32)
        rows_mean, rows_max = [], []
        for _, iq in iq_chunks(CAPTURES / f"{cap['id']}.cs8", per_row):
            if len(iq) < nfft:
                break
            blocks = iq[: len(iq) // nfft * nfft].reshape(-1, nfft) * win
            p = np.abs(np.fft.fft(blocks, axis=1)) ** 2
            rows_mean.append(np.fft.fftshift(10 * np.log10(p.mean(axis=0) + 1e-6)))
            rows_max.append(np.fft.fftshift(10 * np.log10(p.max(axis=0) + 1e-6)))
        w, wmax = np.array(rows_mean, np.float32), np.array(rows_max, np.float32)
        freqs = center + np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))
        floor = float(np.median(w))
        maxhold = wmax.max(axis=0)
        mfloor = float(np.median(maxhold))
        usable = (np.abs(freqs - center) < rate * 0.45)
        dc = np.abs(freqs - center) <= rate * 0.004
        hot = usable & ~dc & (maxhold > mfloor + 12)
        signals = []
        idx = np.flatnonzero(hot)
        merge = max(3, int(10_000 / (rate / nfft)))  # an FSK signal's tones and sidebands within 10 kHz are one signal
        for g in np.split(idx, np.flatnonzero(np.diff(idx) > merge) + 1) if len(idx) else []:
            if len(g) < 2:
                continue
            pk = g[np.argmax(maxhold[g])]
            edge = g[maxhold[g] > maxhold[pk] - 10]
            band = wmax[:, g].max(axis=1)
            on = band > np.median(band) + 8 if np.ptp(band) > 8 else np.ones(len(band), bool)
            rows_on = np.flatnonzero(on)
            bursts = np.split(rows_on, np.flatnonzero(np.diff(rows_on) > 1) + 1) if len(rows_on) else []
            signals.append({"mhz": round(float(freqs[pk]) / 1e6, 4), "width_khz": round((edge[-1] - edge[0] + 1) * rate / nfft / 1e3, 1),
                            "peak_db": round(float(maxhold[pk] - mfloor), 1), "on_pct": round(100 * float(on.mean()), 1),
                            "bursts": len(bursts),
                            "burst_ms_median": round(float(np.median([len(b) for b in bursts])) * row_s * 1000, 1) if bursts else None})
        signals.sort(key=lambda s: -s["peak_db"])
        img = w[:, usable]
        if img.shape[1] > 1000:
            f = img.shape[1] // 1000 + 1
            img = img[:, : img.shape[1] // f * f].reshape(img.shape[0], -1, f).max(axis=2)
        rgb = heat(img, floor)
        if rgb.shape[0] < 200:
            rgb = np.repeat(rgb, int(np.ceil(200 / rgb.shape[0])), axis=0)
        fu = freqs[usable] / 1e6
        pic = labelled(rgb, float(fu[0]), float(fu[-1]), total, f"{cap['id']}  {cap['center_mhz']:.4f} MHz  {rate / 1e6:g} MS/s  {total:g} s  (mean power)")
        data = png(pic)
        (IMAGES / f"{cap['id']}.png").write_bytes(data)
        lines = [f'{s["mhz"]:.4f} MHz  {s["width_khz"]} kHz wide  {s["peak_db"]} dB up  on {s["on_pct"]}% of the time  '
                 f'{s["bursts"]} burst(s)' + (f', median {s["burst_ms_median"]} ms' if s["burst_ms_median"] else "")
                 for s in signals[:15]]
        text = (f"Capture {cap['id']}: {cap['center_mhz']:.4f} MHz centre, {rate / 1e6:g} MS/s, {total:g} s, gain {cap['gain']}. "
                f"The centre ±{rate * 0.004 / 1e3:.0f} kHz (HackRF DC spike) is ignored. Burst timing here is coarse "
                f"({row_s * 1000:.1f} ms rows); inspect_signal gives exact timing.\n" + ("\n".join(lines) or "No signal 12 dB over the floor."))
        return text, f"{cap['id']}.png"

    def t_inspect_signal(self, capture_id, mhz, width_khz=25, start_ms=None, span_ms=None):
        cap = capture_meta(capture_id)
        width = min(max(float(width_khz), 2), 1500) * 1000
        y, rate = channelize(cap, float(mhz), width, max(width * 2.5, 25_000))
        env = smooth_db(y, rate)
        bursts, floor, top = bursts_of(env, rate)
        # spectrogram of the channel over the whole capture
        nfft = 256 if rate < 200_000 else 1024
        rows = max(1, len(y) // nfft // 300)
        blocks = y[: len(y) // nfft * nfft].reshape(-1, nfft) * np.hanning(nfft)
        p = 10 * np.log10(np.abs(np.fft.fftshift(np.fft.fft(blocks, axis=1), axes=1)) ** 2 + 1e-9)
        p = p[: len(p) // rows * rows].reshape(-1, rows, nfft).max(axis=1)
        keep = np.abs(np.fft.fftshift(np.fft.fftfreq(nfft, 1 / rate))) <= width / 2 * 1.3
        spec = heat(p[:, keep], float(np.median(p[:, keep])))
        spec = np.array(Image.fromarray(spec).resize((900, 220), Image.NEAREST))
        # the zoomed window: the strongest burst (or the requested span)
        if start_ms is not None:
            a = int(float(start_ms) / 1000 * rate)
            b = a + int(min(max(float(span_ms or 50), 0.5), 2000) / 1000 * rate)
        elif bursts:
            a, b = max(bursts, key=lambda ab: env[ab[0]:ab[1]].mean() + 3 * np.log10(ab[1] - ab[0]))
            pad = max(int(0.1 * (b - a)), int(0.001 * rate))
            a, b = max(0, a - pad), min(len(y), b + pad)
            b = min(b, a + int(0.5 * rate))
        else:
            a, b = 0, min(len(y), int(0.05 * rate))
        a, b = max(0, min(a, len(y) - 2)), max(min(b, len(y)), 2)
        seg = y[a:b]
        inst = discriminator(seg) * rate / (2 * np.pi)
        img = Image.new("RGB", (960, 30 + 220 + 10 + 170 * 2 + 20), (10, 10, 14))
        img.paste(labelled(spec, float(mhz) - width / 2e6 * 1.3, float(mhz) + width / 2e6 * 1.3, len(y) / rate,
                           f"{capture_id} at {float(mhz):.4f} MHz, {width / 1e3:g} kHz channel, {rate / 1e3:g} kS/s"), (0, 0))
        d = ImageDraw.Draw(img)
        x0, x1 = a / rate * 1000, b / rate * 1000
        plot(d, (52, 30 + 220 + 14, 900, 160), np.abs(seg), (126, 208, 138), "amplitude", x0, x1)
        plot(d, (52, 30 + 220 + 14 + 170, 900, 160), np.clip(inst, -width, width), (242, 169, 59), "instantaneous frequency (Hz)", x0, x1)
        name = f"{capture_id}-{float(mhz):.4f}-{int(time.time()) % 100000}.png"
        (IMAGES / name).write_bytes(png(img))
        stats = modulation_stats(y, rate, bursts, width)
        dur = [(bb - aa) / rate * 1000 for aa, bb in bursts]
        starts = [aa / rate for aa, _ in bursts]
        gaps = np.diff(starts) if len(starts) > 1 else []
        text = (f"{float(mhz):.4f} MHz in {capture_id}: {len(bursts)} burst(s) over {len(y) / rate:.2f} s; dynamic range "
                f"{top - floor:.0f} dB.\n"
                + (f"Burst lengths ms: {', '.join(f'{v:.1f}' for v in dur[:20])}\n" if dur else "")
                + (f"Gaps between burst starts s: {', '.join(f'{v:.3f}' for v in gaps[:20])}\n" if len(gaps) else "")
                + f"Zoomed window {x0:.1f}-{x1:.1f} ms. " + json.dumps(stats))
        return text, name

    # -- decoders
    def t_decode(self, capture_id, decoder, mhz, width_khz=None, modulation=None, symbol_rate=None, pulse_analysis=False):
        cap = capture_meta(capture_id)
        mhz = float(mhz)
        if decoder == "rtl_433":
            return self.rtl433(cap, mhz, bool(pulse_analysis))
        if decoder == "multimon":
            return self.multimon(cap, mhz, float(width_khz or 12.5) * 1000)
        if decoder == "dsd":
            return self.dsd(cap, mhz)
        if decoder == "bits":
            return self.bits(cap, mhz, float(width_khz or 50) * 1000, modulation or "fsk", symbol_rate)
        raise ValueError("decoder must be rtl_433, multimon, dsd or bits")

    def rtl433(self, cap, mhz, analyse):
        y, rate = channelize(cap, mhz, 900_000, 1_000_000)
        path = CAPTURES / f"rtl433_{mhz:.3f}M_1000k.cu8"
        u = np.empty(len(y) * 2, np.uint8)
        scale = 100 / max(np.percentile(np.abs(y), 99.9), 1e-6)
        u[0::2] = np.clip(np.round(y.real * scale + 127.5), 0, 255)
        u[1::2] = np.clip(np.round(y.imag * scale + 127.5), 0, 255)
        u.tofile(path)
        try:
            cmd = ["rtl_433", "-r", str(path), "-s", "1000000", "-F", "json", "-M", "level"] + (["-A"] if analyse else [])
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=180)
        finally:
            path.unlink(missing_ok=True)
        messages = []
        for line in r.stdout.splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if isinstance(m, dict):
                messages.append(self.redact_sensor(m))
        # -A writes its pulse analysis to stderr, between rtl_433's own start-up lines
        other = [l.rstrip() for l in r.stderr.splitlines() if l.strip() and not re.match(r"(rtl_433 version|Use -h|Consider|"
                 r"\[|Registered|Test mode|Input format|Sample rate|Read|File|Trying conf|Bit detection|Detected)", l.strip())]
        out = [json.dumps(m) for m in messages[:30]]
        text = f"rtl_433 on {mhz:.4f} MHz (1 MS/s): {len(messages)} decoded message(s)." + ("\n" + "\n".join(out) if out else "")
        if analyse:
            text += "\nPulse analysis (-A):\n" + "\n".join(other)[:2500]
        return text

    def redact_sensor(self, m):
        for k in list(m):
            if k in ("time",):
                m.pop(k)
            elif re.fullmatch(r"(id|ID|sensor_id|device|serial|code|address|uid|unit|house_id|tag|ert_id|meter_id|scmid|"
                              r"EndpointID|ERTSerialNumber)", k):
                m[k] = self.alias("dev", f'{m.get("model")}:{m[k]}')
        return m

    def multimon(self, cap, mhz, width):
        y, rate = channelize(cap, mhz, width, 50_000)
        audio = sps.resample_poly(discriminator(y), 441, int(rate / 50))  # rate/50 = 1000 at 50 kS/s
        pcm = np.clip(audio * 16000, -32767, 32767).astype("<i2")
        modes = ["POCSAG512", "POCSAG1200", "POCSAG2400", "FLEX", "EAS", "AFSK1200", "AFSK2400", "FSK9600", "DTMF",
                 "ZVEI1", "EEA", "CCIR"]  # UFSK1200 and CLIPFSK print raw bytes from noise
        cmd = ["multimon-ng", "-t", "raw", "-q"] + sum((["-a", m] for m in modes), []) + ["-"]
        r = subprocess.run(cmd, input=pcm.tobytes(), capture_output=True, timeout=180)
        lines = [self.redact_multimon(l) for l in r.stdout.decode(errors="replace").splitlines()
                 if re.match(r"[A-Z][A-Z0-9_]*: ", l)]
        counts = {}
        for l in lines:
            counts[l.split(":")[0]] = counts.get(l.split(":")[0], 0) + 1
        return (f"multimon-ng on {mhz:.4f} MHz ({width / 1e3:g} kHz FM): {len(lines)} line(s) {json.dumps(counts)}.\n"
                + "\n".join(lines[:40]))

    def redact_multimon(self, line):
        """Pager and DTMF contents are private: only the structure gets through."""
        if line.startswith(("POCSAG", "FLEX")):
            m = re.match(r"(POCSAG\d+): Address:\s*(\d+)\s+Function:\s*(\d+)\s*(\w+)?:?\s*(.*)", line)
            if m:
                kind, addr, fn, fmt, body = m.groups()
                return f"{kind}: Address: {self.alias('pager', addr)} Function: {fn}" + (f" {fmt}: <{len(body)} chars>" if fmt else "")
            if line.startswith("FLEX"):
                parts = line.split("|")
                if len(parts) >= 5:
                    return "|".join(parts[:3] + [self.alias("pager", parts[3]) if len(parts) > 5 else parts[3]] + parts[4:-1]) + f"|<{len(parts[-1])} chars>"
            return line.split(":")[0] + ": <redacted>"
        if line.startswith("DTMF"):
            return "DTMF: <digit>"
        return line[:200]

    def dsd(self, cap, mhz):
        if not DSD_FME.exists():
            raise RuntimeError("DSD-FME isn't installed")
        y, rate = channelize(cap, mhz, 12_500, 50_000)
        t_in = np.arange(len(y)) / rate
        t_out = np.arange(0, t_in[-1], 1 / 48_000)
        y48 = np.interp(t_out, t_in, y.real) + 1j * np.interp(t_out, t_in, y.imag)
        pcm = np.clip(discriminator(y48) * 42_400, -32767, 32767).astype(np.int16)
        work = CAPTURES / "dsd"
        work.mkdir(exist_ok=True)
        wav = work / "in.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48_000)
            w.writeframes(pcm.tobytes())
        try:
            r = subprocess.run([str(DSD_FME), "-fa", "-i", str(wav), "-o", "null", "-n", "0"], capture_output=True, text=True,
                               errors="replace", timeout=180, cwd=work)
            text = r.stdout + r.stderr
        except subprocess.TimeoutExpired as e:
            text = (e.stdout or b"").decode(errors="replace") + (e.stderr or b"").decode(errors="replace")
        finally:
            wav.unlink(missing_ok=True)
        keep = re.compile(r"P25|DMR|NXDN|dPMR|EDACS|ProVoice|YSF|DSTAR|M17|NAC|WACN|SYS|Site|RFSS|Color|CC |RAN|"
                          r"Group|Encrypt|ALG|Talkgroup|Net|Channel|Freq|Sync", re.I)
        counts = {}
        for l in text.splitlines():
            l = re.sub(r"\x1b\[[0-9;]*m", "", l).strip()
            if not l or not keep.search(l):
                continue
            l = re.sub(r"\d{2}:\d{2}:\d{2}\s*", "", l)
            l = re.sub(r"\b(SRC|Source|RID|Radio ID|UID)\s*[:=]?\s*(\d+)", lambda m: f"{m.group(1)}: {self.alias('radio', m.group(2))}", l, flags=re.I)
            counts[l[:140]] = counts.get(l[:140], 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:40]
        return (f"DSD-FME on {mhz:.4f} MHz (12.5 kHz FM discriminator; system identity only, no voice):\n"
                + ("\n".join(f"{n}x {l}" for l, n in top) or "Nothing recognised."))

    def bits(self, cap, mhz, width, modulation, symbol_rate):
        guess = None
        if not symbol_rate:
            y0, r0 = channelize(cap, mhz, width, max(width * 2.5, 25_000))
            bursts0, _, _ = bursts_of(smooth_db(y0, r0), r0)
            guess = modulation_stats(y0, r0, bursts0, width).get("symbol_rate_guess")
            if not guess:
                raise ValueError("no symbol_rate given and none could be guessed; inspect_signal first")
            symbol_rate = guess
        sr = float(symbol_rate)
        if not 50 <= sr <= 500_000:
            raise ValueError("symbol_rate must be 50-500000")
        y, rate = channelize(cap, mhz, width, max(8 * sr, width * 1.25))
        env = smooth_db(y, rate, tau_s=0.25 / sr)
        bursts, floor, top = bursts_of(env, rate, min_s=8 / sr)
        sps_ = rate / sr
        out = []
        for a, b in bursts[:8]:
            if modulation == "ook":
                lev = 10 * np.log10(np.abs(y[a:b]) ** 2 + 1e-9)
                s = lev > (floor + np.percentile(lev, 90)) / 2
            else:
                inst = discriminator(y[a:b])
                inst = np.convolve(inst, np.ones(max(1, int(sps_ / 4))) / max(1, int(sps_ / 4)), mode="same")
                s = inst > np.median(inst)
            trans = np.flatnonzero(np.diff(s.astype(np.int8)))
            if len(trans) < 2:
                continue
            phase = (np.angle(np.mean(np.exp(2j * np.pi * trans / sps_))) / (2 * np.pi) * sps_) % sps_
            idx = np.arange(phase + sps_ / 2, len(s), sps_).astype(int)
            bits = "".join("1" if s[i] else "0" for i in idx if i < len(s))
            hexs = "%x" % int(bits, 2) if bits else ""
            out.append(f"burst at {a / rate * 1000:.1f} ms, {len(bits)} bits: {bits[:400]}{'…' if len(bits) > 400 else ''}\n  hex {hexs[:100]}")
        return (f"Bits from {mhz:.4f} MHz, {modulation.upper()} at {sr:g} baud"
                + (" (guessed)" if guess else "") + f", {rate / 1e3:g} kS/s; FSK reads high frequency as 1. "
                f"{len(bursts)} burst(s){', first 8' if len(bursts) > 8 else ''}.\n" + ("\n".join(out) or "No bursts sliced."))

    # -- memory
    def t_record_finding(self, mhz, name, category, summary, confidence="medium", modulation=None, decoder=None,
                         width_khz=None, capture_id=None, image=None):
        img = None
        if image and re.fullmatch(r"c\d+[-.0-9]*\.png", str(image)) and (IMAGES / image).exists():
            img = image
        elif capture_id and (IMAGES / f"{capture_id}.png").exists():
            img = f"{capture_id}.png"
        self.con.execute("INSERT INTO findings (t, session, mhz, width_khz, name, category, modulation, decoder, confidence, "
                         "summary, image, capture) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (time.time(), self.session, float(mhz), float(width_khz) if width_khz else None, str(name)[:120],
                          str(category)[:40], str(modulation)[:80] if modulation else None, str(decoder)[:80] if decoder else None,
                          str(confidence)[:10], str(summary)[:1500], img, capture_id))
        self.con.commit()
        return f"Recorded: {name} at {float(mhz):.4f} MHz."

    def run(self, name, args):
        fn = getattr(self, "t_" + name, None)
        if not fn:
            raise ValueError(f"no tool {name}")
        return fn(**args)


def modulation_stats(y, rate, bursts, width):
    """FSK levels, deviation, envelope spread and a symbol rate guess over the strongest burst."""
    if not bursts:
        return {}
    a, b = max(bursts, key=lambda ab: ab[1] - ab[0])
    seg = y[a:b]
    if len(seg) < 200:
        return {}
    env = np.abs(seg)
    inst = discriminator(seg) * rate / (2 * np.pi)
    inst = inst - np.median(inst)
    hist, edges = np.histogram(np.clip(inst, -width, width), bins=60)
    sm = np.convolve(hist, np.ones(3) / 3, mode="same")
    peaks = [i for i in range(1, 59) if sm[i] > sm[i - 1] and sm[i] >= sm[i + 1] and sm[i] > 0.25 * sm.max()]
    guesses = []
    for series in (np.abs(np.diff(inst)), np.abs(np.diff(env))):
        spec = np.abs(np.fft.rfft(series - series.mean(), n=1 << 17))
        f = np.fft.rfftfreq(1 << 17, 1 / rate)
        ok = (f > 50) & (f < min(width * 1.2, rate / 2))
        if ok.any():
            k = np.argmax(spec[ok])
            guesses.append((spec[ok][k] / (np.median(spec[ok]) + 1e-9), float(f[ok][k])))
    best = max(guesses) if guesses else None
    return {"fm_levels_hz": [round(float((edges[i] + edges[i + 1]) / 2)) for i in peaks],
            "deviation_hz_p95": round(float(np.percentile(np.abs(inst), 95))),
            "envelope_spread": round(float(np.std(env) / (np.mean(env) + 1e-9)), 2),
            "symbol_rate_guess": round(best[1]) if best and best[0] > 8 else None}


def prune_captures():
    files = sorted(CAPTURES.glob("c*.cs8"), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    while files and total > CAPTURES_MAX_BYTES:
        p = files.pop(0)
        total -= p.stat().st_size
        p.unlink(missing_ok=True)
        p.with_suffix(".json").unlink(missing_ok=True)


# ---------------------------------------------------------------- the session

SYSTEM = """You are exploring the radio spectrum for fun with a receive-only HackRF One SDR at a house in Toronto, Canada. \
Find signals, work out what they are, decode what can be decoded, and keep notes (findings) that build up over many sessions.

Each session has a small dollar budget, so be economical: pick one to three promising signals nobody has explained yet, \
capture them, identify them, record findings, and stop. Prefer a signal you can actually pin down over a broad tour.

Already handled by other receivers in the house (skip unless something looks new): classic ACARS (129-131.6 MHz) and VDL2 \
(136.65-136.975), AIS (161.975, 162.025), ADS-B on 1090 MHz, airband and public-service voice (the scanner), car tire \
sensors on 315 MHz and weather sensors on 433.92 MHz, FM and TV broadcast, cellular. The house's electricity meter is \
a Honeywell/Elster GridStream mesh in 902-928 MHz (encrypted; leave it), and the water meter is a Neptune R450 on \
458.76 MHz (no public decoder). Within those bands, other devices are fair game.

Rules:
- Receive only. Nothing you do can transmit.
- Don't try to decrypt anything or recover keys. "Encrypted" is a perfectly good finding.
- Private message contents (pagers, DTMF, personal data) never reach you: decoders report structure only, and device \
addresses come as session aliases like dev-1 or pager-2. Don't try to reconstruct content. Describing protocols, timing, \
public broadcasts, amateur radio, aviation and marine data and sensor telemetry formats is fine.

HackRF quirks: there is a DC spike at a capture's centre frequency, so centre captures 100-300 kHz away from the signal \
you care about. The HackRF has internal spurs; a "signal" that moves when you move the capture centre is a spur. Strong \
local broadcast can produce images. The background survey uses 100 kHz bins and a busy threshold of 10 dB over the local \
floor, so confirm a survey peak with a capture before believing it. Captures are capped at 40 million samples (20 s at \
2 MS/s, 5 s at 8 MS/s); for a signal that bursts every minute or so, use a long capture at 2 MS/s.

Typical flow: survey_peaks or sweep_now -> capture (a spectrogram image and a signal list) -> inspect_signal (zoomed \
spectrogram, amplitude and frequency traces of one burst, symbol rate guess) -> decode (rtl_433 for ISM-band devices, \
with pulse_analysis for unknown ones; multimon for pagers/AFSK/EAS/tones; dsd for DMR/P25/NXDN; bits to slice an \
unknown FSK/OOK burst) -> record_finding. Record anything worth remembering, including "HackRF spur", "unidentified, here \
is what is known" and "encrypted P25 system". When you are done, reply with a short plain summary of the session \
(2-4 sentences) and no tool call."""

TOOLS = [
    {"name": "survey_peaks", "description": "Strongest signals in the background survey (24-1800 MHz, 100 kHz bins, up to the last "
     "24 hours): peak level, how often busy, which hours of the day. By default leaves out ones already covered by a finding.",
     "input_schema": {"type": "object", "properties": {
         "min_mhz": {"type": "number"}, "max_mhz": {"type": "number"},
         "hours": {"type": "integer", "description": "1-24"}, "limit": {"type": "integer"},
         "unexplained_only": {"type": "boolean"}}}},
    {"name": "sweep_now", "description": "A fresh hackrf_sweep of a range (up to 400 MHz wide) for a few seconds at finer bins. "
     "Returns peaks with their busy percentage.",
     "input_schema": {"type": "object", "properties": {
         "min_mhz": {"type": "number"}, "max_mhz": {"type": "number"},
         "bin_khz": {"type": "number", "description": "5-500, default 25"},
         "seconds": {"type": "number", "description": "2-30, default 10"}}, "required": ["min_mhz", "max_mhz"]}},
    {"name": "capture", "description": "Records IQ with the HackRF and returns a labelled spectrogram (time down, MHz across) and "
     "the signals found. The capture id is used by inspect_signal and decode.",
     "input_schema": {"type": "object", "properties": {
         "center_mhz": {"type": "number"}, "rate_msps": {"type": "number", "description": "2, 4, 8 or 10"},
         "seconds": {"type": "number", "description": "capped at 40M samples"},
         "gain": {"type": "string", "enum": ["low", "normal", "high"]}}, "required": ["center_mhz"]}},
    {"name": "inspect_signal", "description": "One signal in a capture: channel spectrogram over the whole capture, amplitude and "
     "instantaneous frequency of its strongest burst (or of start_ms..start_ms+span_ms), burst lengths and spacing, FSK levels, "
     "deviation and a symbol rate guess.",
     "input_schema": {"type": "object", "properties": {
         "capture_id": {"type": "string"}, "mhz": {"type": "number"}, "width_khz": {"type": "number"},
         "start_ms": {"type": "number"}, "span_ms": {"type": "number"}}, "required": ["capture_id", "mhz"]}},
    {"name": "decode", "description": "Runs a decoder on one signal of a capture. rtl_433: ~250 ISM-band device protocols "
     "(pulse_analysis adds rtl_433 -A timing analysis for unknown OOK/FSK). multimon: FM-demodulates and tries POCSAG, FLEX, "
     "EAS, AFSK1200/2400, FSK9600, DTMF and selcall tones. dsd: DSD-FME system identification for DMR, P25, NXDN, dPMR. "
     "bits: demodulates bursts (modulation ook or fsk, at symbol_rate) into bits and hex.",
     "input_schema": {"type": "object", "properties": {
         "capture_id": {"type": "string"}, "mhz": {"type": "number"},
         "decoder": {"type": "string", "enum": ["rtl_433", "multimon", "dsd", "bits"]},
         "width_khz": {"type": "number"}, "modulation": {"type": "string", "enum": ["ook", "fsk"]},
         "symbol_rate": {"type": "number"}, "pulse_analysis": {"type": "boolean"}}, "required": ["capture_id", "mhz", "decoder"]}},
    {"name": "record_finding", "description": "Saves what you worked out about a signal, for the findings list and future sessions.",
     "input_schema": {"type": "object", "properties": {
         "mhz": {"type": "number"}, "width_khz": {"type": "number"},
         "name": {"type": "string", "description": "short, e.g. 'Acurite 5-in-1 weather station' or 'HackRF spur'"},
         "category": {"type": "string", "enum": ["sensor", "paging", "voice", "data", "broadcast", "beacon", "navigation",
                                                 "satellite", "spur", "interference", "unknown"]},
         "modulation": {"type": "string"}, "decoder": {"type": "string"},
         "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
         "summary": {"type": "string", "description": "what it is, the evidence, what's still unknown"},
         "capture_id": {"type": "string"},
         "image": {"type": "string", "description": "optional image name from a tool result, shown with the finding"}},
         "required": ["mhz", "name", "category", "summary"]}},
]


def opening(con, survey, cap, trigger):
    rows = con.execute("SELECT mhz, name, category, confidence FROM findings ORDER BY mhz").fetchall()
    found = "\n".join(f"{m:.4f} MHz  {n} ({c}, {conf} confidence)" for m, n, c, conf in rows[-80:]) or "None yet: this is the first session."
    last = con.execute("SELECT summary FROM sessions WHERE summary IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return (f"Session started {time.strftime('%a %d %b %Y %H:%M')} ({'asked for by the owner' if trigger == 'manual' else 'automatic'}). "
            f"Budget for this session: about ${cap:.2f}; a step usually costs 2-4 cents, so plan on roughly "
            f"{max(3, int(cap / 0.03))} tool calls"
            + (" and focus on a single signal" if cap < 0.2 else "") + ".\n\n"
            + (f"Last session's summary: {last[0]}\n\n" if last else "")
            + f"Findings so far:\n{found}\n\nUnexplained peaks in the background survey:\n"
            + survey_peaks(survey, con, limit=30))


def tool_content(result):
    if isinstance(result, tuple):
        text, image = result
        data = base64.standard_b64encode((IMAGES / image).read_bytes()).decode()
        return [{"type": "text", "text": text[:TEXT_LIMIT] + f"\n(image: {image})"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}], image
    return str(result)[:TEXT_LIMIT], None


def step(con, sid, kind, text, image=None):
    con.execute("INSERT INTO steps (session, t, kind, text, image) VALUES (?, ?, ?, ?, ?)", (sid, time.time(), kind, text, image))
    con.commit()


def describe_call(name, args):
    keys = ("center_mhz", "mhz", "min_mhz", "max_mhz", "decoder", "rate_msps", "seconds", "capture_id", "name")
    return name + " " + ", ".join(f"{k}={args[k]}" for k in keys if k in args)


def run_session(con, survey, budget, trigger, key):
    import anthropic  # only the venv has it; the survey runs without

    spent0 = month_spent(con)
    if trigger == "manual":
        cap = min(SESSION_MAX_USD, budget - spent0)
    elif every():
        cap = min(SESSION_MAX_USD, scheduled_cap(con, budget), budget - spent0)
    else:
        cap = min(SESSION_MAX_USD, accrued(con, budget), budget - spent0)
    if cap < SESSION_FLOOR_USD:
        # session_due and this check must agree, or the survey loop asks again at once and restarts the
        # sweep every second (29 Nov 2026: that jammed the HackRF all night)
        STATE["skipped_at"] = time.time()
        RUN_NOW.unlink(missing_ok=True)
        log("session skipped, cap", round(cap, 3), "budget left", round(budget - spent0, 2))
        return
    RUN_NOW.unlink(missing_ok=True)  # clicks while this one was starting don't queue another
    sid = con.execute("INSERT INTO sessions (started, trigger) VALUES (?, ?)", (time.time(), trigger)).lastrowid
    con.commit()
    log("session", sid, trigger, "cap", round(cap, 2))
    status(state="session", session=sid, step="Starting", since=time.time())
    client = anthropic.Anthropic(api_key=key, max_retries=3, timeout=300)
    tools = Tools(con, survey, sid)
    messages = [{"role": "user", "content": opening(con, survey, cap, trigger)}]
    spent, context, pending, turns, warned, reason, summary = 0.0, 0, len(messages[0]["content"]) / 3.5, 0, False, "done", None
    p = PRICES[MODEL]
    try:
        while True:
            worst = (context * p[2] + pending * p[3] + MAX_TOKENS * p[1]) / 1e6
            typical = (context * p[2] + pending * p[3] + TYPICAL_OUTPUT * p[1]) / 1e6
            if month_spent(con) + worst > budget:
                reason = "monthly budget reached"
                break
            if spent + typical > cap or turns >= SESSION_MAX_TURNS:
                reason = "session budget used" if spent + typical > cap else "turn limit"
                break
            status(step="Thinking", turns=turns, spent=round(spent, 3))
            resp = client.beta.messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, betas=[FALLBACK_BETA], fallbacks="default",
                thinking={"type": "adaptive", "display": "summarized"}, output_config={"effort": EFFORT},
                system=SYSTEM, tools=TOOLS, messages=messages, cache_control={"type": "ephemeral"})
            turns += 1
            if STATE.get("key_problem"):
                status(key_problem=None)
            cost = price(resp.model, resp.usage)
            spent += cost
            u = resp.usage
            con.execute("INSERT INTO calls (t, session, model, input, output, cache_read, cache_write, cost) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (time.time(), sid, resp.model, u.input_tokens, u.output_tokens, getattr(u, "cache_read_input_tokens", 0) or 0,
                         getattr(u, "cache_creation_input_tokens", 0) or 0, cost))
            con.execute("UPDATE sessions SET cost = ? WHERE id = ?", (spent, sid))
            con.commit()
            context = (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + \
                (getattr(u, "cache_creation_input_tokens", 0) or 0) + (u.output_tokens or 0)
            texts = []
            for block in resp.content:
                if block.type == "thinking" and getattr(block, "thinking", ""):
                    step(con, sid, "thinking", block.thinking[:3000])
                elif block.type == "text" and block.text.strip():
                    texts.append(block.text.strip())
                    step(con, sid, "say", block.text.strip()[:3000])
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "refusal":
                reason = "declined"
                break
            calls = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not calls:
                summary = "\n".join(texts) or None
                reason = "done" if resp.stop_reason == "end_turn" else resp.stop_reason
                break
            results, pending = [], 0
            for call in calls:
                args = call.input if isinstance(call.input, dict) else {}
                label = describe_call(call.name, args)
                step(con, sid, "tool", label)
                status(step=label)
                log("session", sid, label)
                try:
                    content, image = tool_content(tools.run(call.name, args))
                    ok = True
                except Stop:
                    raise
                except Exception as e:
                    content, image, ok = f"Error: {e}", None, False
                    if not isinstance(e, (ValueError, RuntimeError)):
                        traceback.print_exc()
                text = content if isinstance(content, str) else content[0]["text"]
                step(con, sid, "result" if ok else "error", text[:1500], image)
                pending += len(text) / 3.5 + (IMAGE_TOKENS if image else 0)
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": content, **({} if ok else {"is_error": True})})
            left = cap - spent
            next_step = (context * p[2] + pending * p[3] + TYPICAL_OUTPUT * p[1]) / 1e6
            if not warned and (left < 3 * next_step or turns >= SESSION_MAX_TURNS - 3):
                warned = True
                results.append({"type": "text", "text": "The session budget is nearly used up: record any findings now and finish with your summary."})
            messages.append({"role": "user", "content": results})
    except Stop:
        reason = "interrupted"
        raise
    except anthropic.AuthenticationError:
        reason = "the API key was refused"
        status(key_problem="The API key was refused. Check " + str(KEY_FILE), key_seen=key)
    except anthropic.RateLimitError:
        reason = "rate limited"
    except anthropic.APIStatusError as e:
        reason = f"API error {e.status_code}"
        log("session", sid, "API error", e.status_code, str(e)[:300])
    except anthropic.APIConnectionError:
        reason = "couldn't reach the API"
    finally:
        con.execute("UPDATE sessions SET ended = ?, reason = ?, cost = ?, summary = ? WHERE id = ?",
                    (time.time(), reason, spent, summary, sid))
        con.commit()
        step(con, sid, "end", f"Session ended ({reason}) after {turns} step(s), ${spent:.2f}.")
        log("session", sid, "ended:", reason, turns, "steps", f"${spent:.3f}")
        status(state="surveying", step=None, last_session=sid, turns=None, spent=None)


# ---------------------------------------------------------------- main loop

def read_setting(name, default):
    try:
        v = json.loads(SETTINGS_FILE.read_text()).get(name)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else default
    except (OSError, ValueError, AttributeError):
        return default


def read_budget(default):
    return read_setting("hunt_budget", default)


def every():
    """(interval, until) while a fixed schedule is set on the page (hunt_every_s until hunt_every_until), else None.
    It replaces the even build-up of the budget: what's left of the month's budget is shared out over the sessions
    still to come before the schedule's end."""
    interval, until = read_setting("hunt_every_s", 0), read_setting("hunt_every_until", 0)
    return (interval, until) if interval >= 600 and time.time() < until else None


def scheduled_cap(con, budget):
    interval, until = every()
    left = max(1, int((until - time.time()) // interval) + 1)
    return (budget - month_spent(con)) / left


def read_key():
    k = os.environ.get("ANTHROPIC_API_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.exists() else "")
    return k or None


def session_due(con, survey, budget, key):
    """'manual' or 'auto' when a session should start now, else None."""
    if RUN_NOW.exists():
        RUN_NOW.unlink(missing_ok=True)
        return "manual" if key and budget - month_spent(con) >= SESSION_FLOOR_USD else None
    if not key or STATE.get("key_problem") and STATE.get("key_seen") == key:
        return None
    if time.time() - STATE.get("skipped_at", 0) < SKIP_BACKOFF_S:
        return None
    last = con.execute("SELECT MAX(started) FROM sessions").fetchone()[0] or 0
    if every():
        due = time.time() - last >= every()[0] - 60
        return "auto" if due and min(scheduled_cap(con, budget), SESSION_MAX_USD) >= SESSION_FLOOR_USD else None
    if survey.seconds() < SURVEY_MIN_S:
        return None
    if time.time() - last < SESSION_MIN_GAP_S:
        return None
    return "auto" if accrued(con, budget) >= SESSION_MIN_USD else None


def survey_until(survey, con, default_budget):
    """Runs hackrf_sweep into the survey until a session is due. Returns its trigger, the API key and the budget."""
    cmd = ["hackrf_sweep", "-f", f"{SWEEP_MHZ[0]}:{SWEEP_MHZ[1]}", "-w", str(SWEEP_BIN_HZ)] + GAINS["normal"][2:]
    failures = 0
    while True:
        reset_hackrf()  # whatever had the radio before (a recording, a session's captures) breaks the sweep until reset
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1 << 20)
        checked, row, got = 0.0, 0, 0
        survey.last_line = None  # time off the radio doesn't count as survey
        try:
            for line in proc.stdout:
                now = time.time()
                got += survey.ingest_line(line, row, now)
                if RUN_NOW.exists() and now - checked >= 2:  # a click on the page starts a session within seconds
                    checked = 0.0
                if now - checked >= 30:
                    checked = now
                    if got:
                        failures = 0
                    key, budget = read_key(), read_budget(default_budget)
                    status(budget=budget, state="surveying", survey_hours=round(survey.seconds() / 3600, 1),
                           next_session=next_session_at(con, budget) if key else None, has_key=bool(key))
                    if now - survey.saved > 300:
                        survey.save()
                    trigger = session_due(con, survey, budget, key)
                    if trigger:
                        return trigger, key, budget
        finally:
            proc.terminate()
            try:
                err = proc.communicate(timeout=5)[1]
            except subprocess.TimeoutExpired:
                proc.kill()
                err = proc.communicate()[1]
            survey.save()
        failures += 1
        log("hackrf_sweep exited", proc.returncode, (err or "").strip()[-200:])
        status(state="error" if failures >= 3 else "surveying", error="The background sweep keeps stopping." if failures >= 3 else None)
        time.sleep(min(60, 5 * failures))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["run"])
    ap.add_argument("--budget", type=float, default=5.0)
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, on_term)
    for d in (ROOT, CAPTURES, IMAGES):
        d.mkdir(parents=True, exist_ok=True)
    con = db()
    survey = Survey()
    budget = read_budget(args.budget)
    status(state="starting", step=None, error=None, budget=budget, model=MODEL, key_problem=None)
    log("started, budget $%.2f a month, spent $%.2f so far this month" % (budget, month_spent(con)))
    try:
        while True:
            trigger, key, budget = survey_until(survey, con, args.budget)
            run_session(con, survey, budget, trigger, key)
    except (Stop, KeyboardInterrupt):
        log("stopping")
    finally:
        status(state="stopped", step=None)
        con.close()


if __name__ == "__main__":
    main()
