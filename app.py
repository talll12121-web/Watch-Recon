#!/usr/bin/env python3
"""
WatchExchange Tracker — web app edition
---------------------------------------
A small Flask app you host on an always-on machine (cloud worker, VPS, Pi).

  * Reads logged-in old.reddit listings via Playwright (Reddit killed RSS 2026-11-13).
  * Background thread polls r/WatchExchange + any followed users on a schedule.
  * Matches your tracked watches, sends a Discord notification (lands on your
    phone via the Discord app), and records the alert.
  * Interactive UI at "/" to add/remove watches and followed users LIVE — the
    next poll cycle picks up changes immediately, no restart.

The only secret is your Discord webhook URL (set in the environment).
"""

import os
import re
import html
import json
import time
import random
import calendar
import hashlib
import sqlite3
import logging
import threading
from functools import wraps
from datetime import datetime, timezone, timedelta

import requests
import feedparser
from flask import (Flask, request, jsonify, Response, send_from_directory,
                   session, redirect, url_for)
from dotenv import load_dotenv

load_dotenv()

# ----------------------------------------------------------------------------- config
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
SUBREDDIT = os.environ.get("SUBREDDIT", "Watchexchange")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL_SECONDS", "120"))
REQUIRE_TAGS = [t.strip().upper() for t in os.environ.get("WATCH_REQUIRE_TAGS", "WTS,WTT").split(",") if t.strip()]
MAX_AGE_MIN = int(os.environ.get("MAX_POST_AGE_MINUTES", "720"))
SCAN_USER_FEEDS = os.environ.get("SCAN_FOLLOWED_USER_FEEDS", "true").lower() == "true"
# A followed user's post lands in /new too, so /new is the fast path for them. The slower,
# more-throttled per-user feeds only backstop posts that scrolled out of /new — scan them
# every Nth cycle instead of every cycle so they don't drag out each poll.
USER_FEED_EVERY = max(1, int(os.environ.get("USER_FEED_EVERY_CYCLES", "5")))
USER_AGENT = os.environ.get("USER_AGENT", "watchexchange-tracker/1.0 (personal RSS notifier)")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")          # if set, the UI requires it
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "tracker.db"))
NOTIFY_ON_FIRST_RUN = os.environ.get("NOTIFY_ON_FIRST_RUN", "false").lower() == "true"
# Price-check models: r/Watchexchange asking prices, backfilled from Arctic Shift
# and updated from live polls. Brand-wide user watch terms are never used as medians.
DEAL_THRESHOLD_PCT = float(os.environ.get("DEAL_THRESHOLD_PCT", "12"))  # flag listings this % under median
ARCTIC_SHIFT_API = os.environ.get("ARCTIC_SHIFT_API", "https://arctic-shift.photon-reddit.com/api/posts/search")
COMP_BACKFILL_DAYS = int(os.environ.get("COMP_BACKFILL_DAYS", "365"))
COMP_LOOKBACK_DAYS = int(os.environ.get("COMP_LOOKBACK_DAYS", "90"))
COMP_MIN_SAMPLES = int(os.environ.get("COMP_MIN_SAMPLES", "5"))
COMP_BACKFILL_META = "_comps_backfill"

# Active scanner: hunts a small set of user-picked watches (brand/model/ref) across sites
# OTHER than r/Watchexchange, on a much slower cadence than the main poller. See the
# "active scanner" section below for why this is expected to be unreliable.
SCAN_INTERVAL = int(os.environ.get("ACTIVE_SCAN_INTERVAL_SECONDS", str(6 * 3600)))
SCAN_SOURCES = [s.strip().lower() for s in
                os.environ.get("ACTIVE_SCAN_SOURCES", "ebay,chrono24,watchuseek").split(",") if s.strip()]

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s  %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("tracker")


class _RedactWebhook(logging.Formatter):
    def format(self, record):
        out = super().format(record)
        return re.sub(r"/api/webhooks/[^\s'\")]+", "/api/webhooks/<redacted>", out)


for _h in logging.getLogger().handlers:
    _h.setFormatter(_RedactWebhook(_h.formatter._fmt if _h.formatter else None,
                                   _h.formatter.datefmt if _h.formatter else None))

COLOR = {"watch": 3066993, "user": 3447003, "both": 15844367, "deal": 13215543}   # deal = gold

_state = {"last_poll": None, "last_error": None}

# ----------------------------------------------------------------------------- database
class ClosingConnection(sqlite3.Connection):
    """`with db() as c:` commits/rolls back AND closes (stock sqlite3 only commits,
    which leaked one fd pair per call on Python 3.14 until 'Too many open files')."""
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def db():
    # A cloud volume (e.g. Railway /data) may be absent or mount after boot; create the
    # parent dir so SQLite can't hard-fail with "unable to open database file".
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS watches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT, terms TEXT, exclude TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE, created REAL);
        CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id TEXT, title TEXT, link TEXT, author TEXT,
            price TEXT, reason TEXT, kind TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS price_cache (k TEXT PRIMARY KEY, ts REAL, json TEXT);
        """)
        c.executescript("""
        CREATE TABLE IF NOT EXISTS price_comps (
            post_id TEXT NOT NULL,
            model TEXT NOT NULL,
            price REAL NOT NULL,
            created_utc REAL NOT NULL,
            title TEXT,
            source TEXT,
            ts REAL,
            PRIMARY KEY (post_id, model)
        );
        CREATE INDEX IF NOT EXISTS price_comps_model_ts ON price_comps(model, created_utc);
        """)
        c.executescript("""
        CREATE TABLE IF NOT EXISTS scan_watches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT, terms TEXT, exclude TEXT, max_price REAL, created REAL);
        CREATE TABLE IF NOT EXISTS scan_seen (
            source TEXT NOT NULL, scan_id INTEGER NOT NULL, ext_id TEXT NOT NULL, ts REAL,
            PRIMARY KEY (source, scan_id, ext_id));
        CREATE TABLE IF NOT EXISTS scan_hits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id INTEGER, source TEXT, title TEXT, link TEXT,
            price TEXT, price_val REAL, ts REAL);
        """)
        for table, col, decl in (("watches", "max_price", "REAL"),
                                 ("alerts", "price_val", "REAL"),
                                 ("alerts", "market_median", "REAL"),
                                 ("alerts", "deal_pct", "REAL")):
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    log.info("DB ready at %s", DB_PATH)


def load_watches():
    with db() as c:
        rows = c.execute("SELECT * FROM watches ORDER BY created").fetchall()
    out = []
    for r in rows:
        keys = r.keys()
        out.append({
            "id": r["id"], "label": r["label"],
            "terms": json.loads(r["terms"] or "[]"),
            "exclude": json.loads(r["exclude"] or "[]"),
            "max_price": (r["max_price"] if "max_price" in keys else None),
        })
    return out


def load_users():
    with db() as c:
        return [r["username"] for r in c.execute("SELECT username FROM users ORDER BY created").fetchall()]


def load_scan_watches():
    with db() as c:
        rows = c.execute("SELECT * FROM scan_watches ORDER BY created").fetchall()
    return [{"id": r["id"], "label": r["label"],
             "terms": json.loads(r["terms"] or "[]"),
             "exclude": json.loads(r["exclude"] or "[]"),
             "max_price": r["max_price"]} for r in rows]


# ----------------------------------------------------------------------------- RSS + matching
# Bracketed title tags, incl. combined ones like [WTS/WTT], [WTT / WTS], [WTS-WTT], [wts,wtt].
TAG_RE = re.compile(r"\[([A-Za-z]{2,4}(?:\s*[/\\,&|+-]\s*[A-Za-z]{2,4})*)\]")
TAG_SPLIT_RE = re.compile(r"\s*[/\\,&|+-]\s*")
PRICE_RE = re.compile(r"\$\s?\d[\d,]*")
IMG_RE = re.compile(r'<img[^>]+src="([^"]+)"', re.I)


def fetch_feed(url):
    try:
        # A changing "_" param busts Reddit's edge cache so we're less likely to get a
        # stale copy that's missing the newest posts.
        r = requests.get(url, headers={"User-Agent": USER_AGENT},
                         params={"_": int(time.time())}, timeout=20)
        if r.status_code == 429:
            # Don't block the whole cycle sleeping — just skip this feed. The next poll
            # (POLL_INTERVAL later) retries, and every feed queued behind it stays on time.
            log.warning("Rate-limited (429), skipping this cycle: %s", url); return []
        if r.status_code != 200:
            log.warning("Feed %s -> HTTP %s", url, r.status_code); return []
        return feedparser.parse(r.content).entries
    except Exception as e:
        log.warning("Fetch failed %s: %s", url, e); return []


def author_of(e):
    a = (getattr(e, "author", "") or "").replace("/u/", "").replace("u/", "").strip()
    return a or "[unknown]"


def body_of(e):
    try: return e.content[0].value
    except Exception: return getattr(e, "summary", "") or ""


def time_of(e):
    t = getattr(e, "published_parsed", None) or getattr(e, "updated_parsed", None)
    return time.mktime(t) if t else time.time()


def tags_of(title):
    return [t.upper() for grp in TAG_RE.findall(title or "") for t in TAG_SPLIT_RE.split(grp.strip()) if t]
def price_of(text):
    m = PRICE_RE.search(text or ""); return m.group(0).replace(" ", "") if m else None


def flair_of(entry):
    # Reddit RSS puts the post's link flair (e.g. "$9000-$11999") in entry.tags as a
    # category term. Return the one that looks like a price-range flair, if any.
    for t in getattr(entry, "tags", []) or []:
        term = (getattr(t, "term", None) or (t.get("term") if isinstance(t, dict) else None) or "")
        if FLAIR_RANGE_RE.search(term) or FLAIR_PLUS_RE.search(term):
            return term
    return None



def parse_watch_query(raw):
    """Split a watch query into terms, exclusions, and an optional budget.

    Text in straight or curly double quotes is one term (a phrase). A leading
    minus makes a word or a quoted phrase an exclusion (e.g. -quartz or
    -"pvd coated"). A token like <9k or <$3,000 sets max_price. Unquoted
    words stay individual terms, matching the old space-split behavior.
    """
    terms, exclude = [], []
    max_price = None
    s = (raw or "").strip()
    n = len(s)
    i = 0
    quotes = set('"\u201c\u201d')

    def is_quote(ch):
        return ch in quotes

    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        negated = False
        if s[i] == "-" and i + 1 < n and (is_quote(s[i + 1]) or not s[i + 1].isspace()):
            negated = True
            i += 1

        if i < n and is_quote(s[i]):
            i += 1
            buf = []
            while i < n and not is_quote(s[i]):
                buf.append(s[i])
                i += 1
            if i < n and is_quote(s[i]):
                i += 1
            token = "".join(buf).strip()
            if not token:
                continue
            if negated:
                exclude.append(token)
            else:
                terms.append(token)
            continue

        start = i
        while i < n and not s[i].isspace():
            i += 1
        w = s[start:i]
        if not w:
            continue
        budget = re.match(r"^<\$?([\d,]+)k?$", w, re.I)
        if not negated and budget:
            v = float(budget.group(1).replace(",", ""))
            if w.lower().endswith("k"):
                v *= 1000
            if v > 0:
                max_price = v
        elif negated:
            exclude.append(w)
        else:
            terms.append(w)

    return {"terms": terms, "exclude": exclude, "max_price": max_price}


def watch_hits(title, body, watches):
    # Full matched watch dicts (so callers can read max_price/terms for deal scoring).
    if REQUIRE_TAGS and not any(t in tags_of(title) for t in REQUIRE_TAGS):
        return []
    hay = (title + " " + re.sub("<[^>]+>", " ", body)).lower()
    hits = []
    for w in watches:
        terms = [t.lower() for t in w["terms"]]
        if terms and all(t in hay for t in terms) and not any(x.lower() in hay for x in w["exclude"]):
            hits.append(w)
    return hits


def match_watches(title, body, watches):
    return [w["label"] for w in watch_hits(title, body, watches)]


# ----------------------------------------------------------------------------- price history
# WatchExchange sell posts carry a price-range flair (e.g. "$9000-$11999", "$15500+"), but
# that bucket is too wide to trend on. Sellers almost always write the *exact* asking price
# in the title ("… 126000 … - $7,500"), so we prefer that precise number and use the flair
# range only to validate it (rejecting a stray "$50 shipping") or as a coarse fallback.
SELL_RE = re.compile(r"\bWT[ST]\b", re.I)                       # WTS or WTT (not WTB)
FLAIR_RANGE_RE = re.compile(r"\$\s?([\d,]+)\s*[-–]\s*\$?\s?([\d,]+)")
FLAIR_PLUS_RE = re.compile(r"\$\s?([\d,]+)\s*\+")
DOLLAR_RE = re.compile(r"\$\s?(\d[\d,]{1,7})")


def _num(s): return int(str(s).replace(",", "").replace("$", "").strip())


def flair_bounds(flair):
    # (low, high) price bounds from a range flair; high is None for an open "$X+" flair.
    if not flair:
        return None
    m = FLAIR_RANGE_RE.search(flair)
    if m:
        return (_num(m.group(1)), _num(m.group(2)))
    m = FLAIR_PLUS_RE.search(flair)
    if m:
        return (_num(m.group(1)), None)
    return None


def listing_price(title, body, flair):
    # Prefer the exact price written in the title/body, validated against the flair range;
    # fall back to the flair midpoint when the text has no corroborating number.
    cands = [_num(x) for x in DOLLAR_RE.findall(f"{title} {body}")]
    cands = [v for v in cands if 300 <= v <= 500000]        # drop shipping/fees & junk
    b = flair_bounds(flair)
    if b:
        lo, hi = b
        cap = hi if hi is not None else lo * 3
        within = [v for v in cands if lo * 0.85 <= v <= cap * 1.15]
        if within:
            mid = (lo + (hi if hi is not None else lo)) / 2.0
            return float(min(within, key=lambda v: abs(v - mid)))   # the flair-corroborated ask
        return float((lo + hi) / 2.0) if hi is not None else float(lo)
    return float(max(cands)) if cands else None                 # no flair — best-effort


def _median(vals):
    v = sorted(vals); n = len(v); m = n // 2
    return float(v[m]) if n % 2 else (v[m - 1] + v[m]) / 2.0


# ---- price-check models (added scoring layer; independent of user watch terms) ----
# 16610  = Submariner Date (steel, black/blue bezel). 16610LV "Kermit" is kept separate.
#          16600 is the Sea-Dweller and must never match here. 116610 contains the
#          digits 16610, so refs are matched with digit boundaries.
# 116610LN = Submariner Date 40mm ceramic, black bezel (bare "116610" is treated as LN).
# 116610LV = "Hulk" green bezel, scored separately so it doesn't skew the LN median.
# 126610 is the 41mm successor and is not included.
# Speedmaster Moonwatch / Professional: only the standard steel 42mm references
#   3570.50 / 3570.50.00, 3572.50 / 3572.50.00,
#   311.30.42.30.01.xxx (cal. 1861 steel), 310.30.42.50.01.xxx (cal. 3861 steel),
#   plus a conservative text fallback (Professional/Moonwatch + 42mm or 1861/3861).
#   Racing, Reduced, Broad Arrow, Dark Side, FOIS, '57, Snoopy, Alaska, Tintin,
#   gold/two-tone, and vintage 105/145 references are left unmatched (or would
#   belong in a different bucket) so they cannot pull the median off.
PRICE_MODELS = {
    "submariner_16610":    {"label": "Rolex Submariner 16610"},
    "submariner_16610lv":  {"label": "Rolex Submariner 16610LV (Kermit)"},
    "submariner_116610ln": {"label": "Rolex Submariner 116610/LN"},
    "submariner_116610lv": {"label": "Rolex Submariner 116610LV (Hulk)"},
    "speedmaster_moonwatch": {"label": "Omega Speedmaster Professional (Moonwatch)"},
}

_RE_16610 = re.compile(r"(?<!\d)16610(?!\d)", re.I)
_RE_16610_LV = re.compile(
    r"(?<!\d)16610\s*[-/]?\s*LV\b|(?<!\d)16610\b.{0,48}\b(lv|kermit)\b|\bkermit\b.{0,48}(?<!\d)16610\b",
    re.I)
_RE_116610 = re.compile(r"(?<!\d)116610(?!\d)", re.I)
_RE_116610_LV = re.compile(
    r"(?<!\d)116610\s*[-/]?\s*LV\b|(?<!\d)116610\b.{0,56}\b(lv|hulk)\b|\bhulk\b.{0,56}(?<!\d)116610\b",
    re.I)
_RE_116610_LN = re.compile(r"(?<!\d)116610\s*[-/]?\s*LN\b", re.I)
# Standard steel Moonwatch / Professional refs, with or without dots/spaces/dashes.
_RE_SM_3570 = re.compile(r"(?<!\d)3570[\s.\-]*50(?:[\s.\-]*00)?(?!\d)")
_RE_SM_3572 = re.compile(r"(?<!\d)3572[\s.\-]*50(?:[\s.\-]*00)?(?!\d)")
_RE_SM_311 = re.compile(r"(?<!\d)311[\s.\-]*30[\s.\-]*42[\s.\-]*30[\s.\-]*01(?:[\s.\-]*\d{1,3})?(?!\d)")
_RE_SM_310 = re.compile(r"(?<!\d)310[\s.\-]*30[\s.\-]*42[\s.\-]*50[\s.\-]*01(?:[\s.\-]*\d{1,3})?(?!\d)")
_RE_SM_COMPACT = re.compile(r"(?<!\d)(?:3570(?:50(?:00)?)?|3572(?:50(?:00)?)?|31130423001\d{0,3}|31030425001\d{0,3})(?!\d)")
_RE_SPEEDY = re.compile(r"\b(speedmaster|speedy)\b", re.I)
_RE_MOON_HINT = re.compile(r"\b(moonwatch|moon[\s\-]*watch|professional|cal(?:ibre|\.)?\s*1861|cal(?:ibre|\.)?\s*3861)\b", re.I)
_RE_MOON_SPEC = re.compile(r"\b(42\s*mm|42mm|1861|3861|hesalite)\b", re.I)
_RE_MOON_EXCLUDE = re.compile(
    r"\b(racing|reduced|broad\s*arrow|dark\s*side|dsotm|speedy\s*tuesday|"
    r"mark\s*(ii|iii|2|3|40)|fois|first\s+omega\s+in\s+space|snoopy|"
    r"alaska(?:\s+project)?|tintin|tin[\s\-]*tin|two[\s\-]*tone|everose|sedna|"
    r"canopus|moonshine|platinum|yellow\s+gold|white\s+gold)\b|"
    r"(?<!\d)(?:105|145|st105|st145)[\s.\-]*0?\d{2,3}|(?<!\d)1957\b|'\s?57\b",
    re.I)


def _hay(title, body=""):
    return f"{title or ''} {re.sub('<[^>]+>', ' ', body or '')}"


def match_price_models(title, body=""):
    """Return price-model ids this listing belongs to (possibly empty). Pure; no I/O."""
    text = _hay(title, body)
    compact = re.sub(r"[^a-z0-9]+", "", text.lower())
    found = []

    if _RE_116610.search(text) or re.search(r"(?<!\d)116610(?!\d)", compact):
        has_lv = bool(_RE_116610_LV.search(text) or re.search(r"(?<!\d)116610lv(?!\d)", compact))
        has_ln = bool(_RE_116610_LN.search(text) or re.search(r"(?<!\d)116610ln(?!\d)", compact))
        if has_lv and has_ln:
            pass  # combo listing — don't pollute either bucket
        elif has_lv:
            found.append("submariner_116610lv")
        else:
            found.append("submariner_116610ln")  # bare 116610 counts as the LN/black bezel

    if _RE_16610.search(text) or re.search(r"(?<!\d)16610(?!\d)", compact):
        # Digit boundaries already stop 116610 from matching 16610.
        if _RE_16610_LV.search(text) or re.search(r"(?<!\d)16610lv(?!\d)", compact):
            found.append("submariner_16610lv")
        else:
            found.append("submariner_16610")

    sm_ref = (
        _RE_SM_3570.search(text) or _RE_SM_3572.search(text)
        or _RE_SM_311.search(text) or _RE_SM_310.search(text)
        or _RE_SM_COMPACT.search(compact)
    )
    if sm_ref:
        found.append("speedmaster_moonwatch")
    elif _RE_SPEEDY.search(text) and _RE_MOON_HINT.search(text) and _RE_MOON_SPEC.search(text) \
            and not _RE_MOON_EXCLUDE.search(text):
        found.append("speedmaster_moonwatch")

    return found


def _norm_post_id(pid):
    pid = str(pid or "").strip()
    if pid.startswith("t3_"):
        return pid
    if re.fullmatch(r"[a-z0-9]+", pid, re.I):
        return "t3_" + pid
    return pid


def save_comp(post_id, model, price, created_utc, title, source="live"):
    if not post_id or model not in PRICE_MODELS or not price:
        return False
    with db() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO price_comps (post_id,model,price,created_utc,title,source,ts) "
            "VALUES (?,?,?,?,?,?,?)",
            (_norm_post_id(post_id), model, float(price), float(created_utc or 0),
             (title or "")[:300], source, time.time()))
        return cur.rowcount > 0


def robust_market_price(vals, min_n=None):
    """Median after dropping asks outside 0.5x–2.0x of the raw median. None if too few samples."""
    min_n = COMP_MIN_SAMPLES if min_n is None else min_n
    vals = [float(v) for v in vals if v is not None]
    if len(vals) < min_n:
        return None
    raw = _median(vals)
    trimmed = [v for v in vals if 0.5 * raw <= v <= 2.0 * raw]
    use = trimmed if len(trimmed) >= 3 else vals
    return {
        "median": round(_median(use)),
        "n": len(use),
        "n_raw": len(vals),
        "trimmed": len(vals) - len(use),
        "min": round(min(use)),
        "max": round(max(use)),
    }


def market_price(model, now=None, lookback_days=None):
    """90-day robust median for a price-check model, or None if the sample is too small."""
    if model not in PRICE_MODELS:
        return None
    lookback_days = COMP_LOOKBACK_DAYS if lookback_days is None else lookback_days
    now = time.time() if now is None else now
    since = now - lookback_days * 86400
    with db() as c:
        rows = c.execute(
            "SELECT price, created_utc FROM price_comps WHERE model=? AND created_utc>=?",
            (model, since)).fetchall()
    stats = robust_market_price([r["price"] for r in rows])
    if not stats:
        return None
    times = [r["created_utc"] for r in rows]
    stats["model"] = model
    stats["label"] = PRICE_MODELS[model]["label"]
    stats["since"] = min(times) if times else since
    stats["until"] = max(times) if times else now
    return stats


def _month_points(model, since_ts):
    with db() as c:
        rows = c.execute(
            "SELECT price, created_utc FROM price_comps WHERE model=? AND created_utc>=? "
            "ORDER BY created_utc", (model, since_ts)).fetchall()
    buckets = {}
    for r in rows:
        label = time.strftime("%Y-%m", time.gmtime(int(r["created_utc"] or 0)))
        buckets.setdefault(label, []).append(r["price"])
    return [{"month": lbl, "count": len(v), "median": round(_median(v)),
             "min": round(min(v)), "max": round(max(v))}
            for lbl, v in sorted(buckets.items())], sum(len(v) for v in buckets.values())


def models_for_watch(watch):
    """Map a user-defined watch to related price-check models. Never returns a
    combined 'all Rolex' or 'all Omega' model — brand-wide terms only select
    the configured references, each scored separately."""
    hay = (" ".join(watch.get("terms") or []) + " " + (watch.get("label") or "")).lower()
    out = []
    if any(s in hay for s in ("116610lv", "116610 lv", "hulk")):
        out.append("submariner_116610lv")
    elif "116610" in hay:
        out.append("submariner_116610ln")
        if "lv" in hay or "hulk" in hay:
            out.append("submariner_116610lv")
    if "16610lv" in hay or "kermit" in hay:
        out.append("submariner_16610lv")
    elif re.search(r"(?<!\d)16610(?!\d)", hay.replace(" ", "")):
        out.append("submariner_16610")
    if any(s in hay for s in ("speedmaster", "moonwatch", "omega")):
        out.append("speedmaster_moonwatch")
    # Brand-only Rolex / Submariner with no specific ref: show every Sub model, separately.
    if not out and any(s in hay for s in ("rolex", "submariner")):
        out.extend(["submariner_16610", "submariner_16610lv",
                    "submariner_116610ln", "submariner_116610lv"])
    # Dedupe, keep order
    seen = set()
    uniq = []
    for m in out:
        if m not in seen and m in PRICE_MODELS:
            seen.add(m); uniq.append(m)
    return uniq


def price_series(watch, force=False):
    # Built from stored comps (Arctic Shift backfill + live polls). No pullpush.
    models = models_for_watch(watch)
    since_ts = time.time() - COMP_BACKFILL_DAYS * 86400
    since_lbl = time.strftime("%Y-%m-%d", time.gmtime(since_ts))
    model_blocks = []
    for mid in models:
        pts, total = _month_points(mid, since_ts)
        stats = market_price(mid)
        model_blocks.append({
            "id": mid,
            "label": PRICE_MODELS[mid]["label"],
            "points": pts,
            "listings": total,
            "market_median": stats["median"] if stats else None,
            "sample_n": stats["n"] if stats else 0,
            "lookback_days": COMP_LOOKBACK_DAYS,
        })
    # The dashboard chart reads top-level points/listings. If exactly one model
    # maps, surface that series; if several, leave points empty and send `models`
    # so the UI can render each reference separately (never a blended Rolex median).
    one = model_blocks[0] if len(model_blocks) == 1 else None
    note = ("Asking prices from r/Watchexchange — not verified sold prices. "
            "90-day median used for deal scoring, after dropping 0.5x–2.0x outliers, "
            f"requires {COMP_MIN_SAMPLES}+ samples.")
    if not models:
        note = ("No price-check model is tied to this watch. Brand-wide terms "
                "(e.g. Tudor, Vintage) are not used as market medians. "
                "Configured models: 16610, 116610/LN, 116610LV, Speedmaster Professional.")
    return {
        "label": watch.get("label"),
        "terms": watch.get("terms"),
        "since": since_lbl,
        "source": "r/Watchexchange asking prices via Arctic Shift + live polls",
        "note": note,
        "points": (one["points"] if one else []),
        "listings": (one["listings"] if one else sum(m["listings"] for m in model_blocks)),
        "market_median": (one["market_median"] if one else None),
        "sample_n": (one["sample_n"] if one else None),
        "models": model_blocks,
        "generated": time.time(),
        "cached": False,
        "stale": False,
        "truncated": False,
    }


def arctic_search(title_q, after_ts, before_ts):
    """One date-windowed Arctic Shift page. Returns (posts, ok). Logs failures."""
    after_iso = datetime.fromtimestamp(after_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    before_iso = datetime.fromtimestamp(before_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    params = {
        "subreddit": SUBREDDIT,
        "title": title_q,
        "after": after_iso,
        "before": before_iso,
        "limit": 100,
        "sort": "desc",
    }
    window = f"{after_iso}..{before_iso}"
    for attempt in range(5):
        try:
            r = requests.get(ARCTIC_SHIFT_API, headers={"User-Agent": USER_AGENT},
                             params=params, timeout=45)
        except Exception as e:
            log.warning("Arctic Shift error title=%r window=%s attempt=%d: %s",
                        title_q, window, attempt + 1, e)
            time.sleep(3 * (attempt + 1) + random.random())
            continue
        if r.status_code == 200:
            try:
                data = r.json().get("data") or []
            except Exception as e:
                log.warning("Arctic Shift bad JSON title=%r window=%s: %s", title_q, window, e)
                return [], False
            if not isinstance(data, list):
                log.warning("Arctic Shift unexpected payload title=%r window=%s", title_q, window)
                return [], False
            return data, True
        if r.status_code in (422, 429, 500, 502, 503):
            log.warning("Arctic Shift HTTP %s title=%r window=%s attempt=%d body=%s",
                        r.status_code, title_q, window, attempt + 1, (r.text or "")[:180])
            time.sleep(4 * (attempt + 1) + random.random() * 2)
            continue
        log.warning("Arctic Shift HTTP %s title=%r window=%s body=%s",
                    r.status_code, title_q, window, (r.text or "")[:180])
        return [], False
    log.warning("Arctic Shift gave up title=%r window=%s after retries", title_q, window)
    return [], False


def _iter_month_windows(since_ts, until_ts, days=7):
    # Short date windows (default 7 days). Arctic Shift often times out on a
    # full month of title search in a busy subreddit.
    cur = since_ts
    while cur < until_ts:
        nxt = min(cur + days * 86400, until_ts)
        if nxt > cur:
            yield cur, nxt
        cur = nxt


_backfill_lock = threading.Lock()


def backfill_comps(force=False):
    """Pull ~12 months of asking prices for the price-check models from Arctic Shift."""
    with _backfill_lock:
        init_db()
        now = time.time()
        with db() as c:
            row = c.execute("SELECT ts, json FROM price_cache WHERE k=?", (COMP_BACKFILL_META,)).fetchone()
        meta = json.loads(row["json"]) if row else {}
        last_ok = float((row["ts"] if row else 0) or 0)
        # Skip a repeat crawl if we already completed a pass recently, even when
        # some Arctic Shift windows timed out (failed_windows > 0, meta.ok False).
        if not force and last_ok and (now - last_ok) < 12 * 3600:
            log.info("Comp backfill skipped (last run %.1f h ago, failed_windows=%s).",
                     (now - last_ok) / 3600, meta.get("failed_windows"))
            return meta
        if not force and meta.get("until"):
            since_ts = max(now - COMP_BACKFILL_DAYS * 86400, float(meta["until"]) - 2 * 86400)
        else:
            since_ts = now - COMP_BACKFILL_DAYS * 86400
        queries = ("16610", "116610", "speedmaster")
        scanned = saved = failed = 0
        for q in queries:
            for after_ts, before_ts in _iter_month_windows(since_ts, now):
                cursor = before_ts
                pages = 0
                while cursor > after_ts and pages < 8:
                    pages += 1
                    data, ok = arctic_search(q, after_ts, cursor)
                    if not ok:
                        failed += 1
                        break
                    if not data:
                        break
                    scanned += len(data)
                    log.info("Arctic Shift ok title=%r window=%s n=%d", q,
                             datetime.fromtimestamp(after_ts, tz=timezone.utc).strftime("%Y-%m-%d")
                             + ".." + datetime.fromtimestamp(cursor, tz=timezone.utc).strftime("%Y-%m-%d"),
                             len(data))
                    oldest = cursor
                    for p in data:
                        created = float(p.get("created_utc") or 0)
                        if created and created < oldest:
                            oldest = created
                        title = html.unescape(p.get("title") or "")
                        body = html.unescape(p.get("selftext") or "")
                        if not SELL_RE.search(title):
                            continue
                        models = match_price_models(title, body)
                        if not models:
                            continue
                        pr = listing_price(title, body, p.get("link_flair_text"))
                        if not pr:
                            continue
                        pid = p.get("id") or ""
                        for mid in models:
                            if save_comp(pid, mid, pr, created, title, source="arctic_shift"):
                                saved += 1
                    time.sleep(1.8 + random.random() * 0.8)
                    if len(data) < 100 or oldest <= after_ts:
                        break
                    cursor = oldest - 1
        finished = time.time()
        result = {"ok": failed == 0, "scanned": scanned, "saved": saved,
                  "failed_windows": failed, "until": finished, "since": since_ts,
                  "started": now}
        with db() as c:
            c.execute("INSERT OR REPLACE INTO price_cache (k, ts, json) VALUES (?,?,?)",
                      (COMP_BACKFILL_META, finished, json.dumps(result)))
        log.info("Comp backfill finished: scanned=%d saved=%d failed_windows=%d",
                 scanned, saved, failed)
        return result


def _safe_backfill():
    try:
        backfill_comps()
    except Exception as e:
        log.warning("Comp backfill failed: %s", e)


# ----------------------------------------------------------------------------- discord
def send_discord(entry, reasons, kind, est=None, market_median=None, deal_pct=0.0,
                 sample_n=None, model_label=None):
    if not DISCORD_WEBHOOK_URL:
        log.error("No DISCORD_WEBHOOK_URL set — cannot send."); return False
    title = getattr(entry, "title", "(no title)")
    body = body_of(entry)
    price = price_of(title) or price_of(body)
    fields = [{"name": "Why", "value": "\n".join(reasons), "inline": False},
              {"name": "Author", "value": f"u/{author_of(entry)}", "inline": True}]
    if price: fields.append({"name": "Price", "value": price, "inline": True})
    elif est: fields.append({"name": "Est. asking", "value": f"~${est:,.0f}", "inline": True})
    if model_label:
        fields.append({"name": "Model", "value": model_label, "inline": True})
    if market_median:
        med = f"${market_median:,.0f}"
        if sample_n:
            med += f" (n={sample_n})"
        fields.append({"name": "Market median", "value": med, "inline": True})
        if est is not None and deal_pct is not None:
            vs = (f"{abs(deal_pct):.0f}% under" if deal_pct >= 0
                  else f"{abs(deal_pct):.0f}% over")
            fields.append({"name": "vs median", "value": vs, "inline": True})
    embed = {"title": title[:250], "url": getattr(entry, "link", ""), "color": COLOR[kind],
             "fields": fields,
             "timestamp": datetime.fromtimestamp(time_of(entry), tz=timezone.utc).isoformat(),
             "footer": {"text": "WatchExchange Tracker"}}
    m = IMG_RE.search(body or "")
    if m and re.search(r"\.(jpg|jpeg|png|gif)", m.group(1), re.I):
        embed["image"] = {"url": m.group(1).replace("&amp;", "&")}
    for _ in range(4):
        resp = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
        if resp.status_code in (200, 204): return True
        if resp.status_code == 429:
            time.sleep(float(resp.json().get("retry_after", 2)) + 0.5); continue
        log.error("Discord failed (%s): %s", resp.status_code, resp.text[:200]); return False
    return False


def record_alert(entry, reasons, kind, est=None, market_median=None, deal_pct=0.0, sample_n=None, model_label=None):
    with db() as c:
        c.execute("INSERT INTO alerts (post_id,title,link,author,price,reason,kind,ts,"
                  "price_val,market_median,deal_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (getattr(entry, "id", "") or getattr(entry, "link", ""),
                   getattr(entry, "title", ""), getattr(entry, "link", ""),
                   author_of(entry), price_of(getattr(entry, "title", "")) or price_of(body_of(entry)),
                   " · ".join(reasons), kind, time_of(entry),
                   est, market_median, (None if market_median is None else round(deal_pct, 1))))
        c.execute("DELETE FROM alerts WHERE id NOT IN (SELECT id FROM alerts ORDER BY ts DESC LIMIT 200)")


# ----------------------------------------------------------------------------- old.reddit fetcher
# Reddit shut down all public RSS feeds on 2026-11-13. We now read logged-in old.reddit
# HTML listings through Playwright (its request client, falling back to a real headless
# Chromium page) and map each post into an RSS-entry-shaped object, so everything below
# (matching, Discord, DB, price history) is unchanged.
REDDIT_COOKIE_FILE = os.environ.get("REDDIT_COOKIE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".reddit_cookie"))
BROWSER_UA = os.environ.get("BROWSER_USER_AGENT", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
COOKIE_ALERT_FILE = os.path.join(os.path.dirname(DB_PATH) or ".", ".cookie_alert_ts")
COOKIE_ALERT_EVERY = 12 * 3600
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pw-browsers"))

_THING_SPLIT = re.compile(r'<div class=" thing ')
_ATTR_RE = re.compile(r'\s(data-[a-z-]+)="([^"]*)"')
_TITLE_A_RE = re.compile(r'<a class="title[^"]*"[^>]*>(.*?)</a>', re.S)
_FLAIR_RE = re.compile(r'<span class="linkflairlabel[^"]*"[^>]*?title="([^"]*)"')
_THUMB_RE = re.compile(r'<a class="thumbnail[^"]*"[^>]*>\s*<img src="([^"]+)"')
_BLOCK_MARKERS = ("blocked by network security", "<title>Blocked</title>", "whoa there, pardner")


class _Content:
    def __init__(self, value): self.value = value


class OldRedditEntry:
    """Quacks like the feedparser entry the rest of the app was written against."""
    def __init__(self, pid, title, permalink, author, ts, flair, thumb):
        self.id = pid
        self.title = title
        self.link = "https://www.reddit.com" + permalink
        self.author = "/u/" + author
        self.published_parsed = time.localtime(ts)        # time.mktime() round-trips exactly
        self.tags = [{"term": flair}] if flair else []
        self._thumb = thumb
        self._body = None

    @property
    def content(self):
        if self._body is None:
            self._body = _lazy_body(self)
        return [_Content(self._body)]


def _read_cookie():
    try:
        with open(REDDIT_COOKIE_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def _is_blocked(status, text, url=""):
    if status in (401, 403) or "/login" in (url or ""):
        return True
    t = (text or "")[:20000]
    return any(m in t for m in _BLOCK_MARKERS)


def _pw_get(urls):
    """Fetch old.reddit pages with the session cookie. Returns [(status, html, final_url)]."""
    from playwright.sync_api import sync_playwright
    ck = _read_cookie()
    if not ck:
        return [(0, "", "no-cookie")] * len(urls)
    out = []
    with sync_playwright() as p:
        rc = p.request.new_context(user_agent=BROWSER_UA, extra_http_headers={
            "Cookie": "reddit_session=" + ck, "Accept-Language": "en-US,en;q=0.9"})
        try:
            for i, u in enumerate(urls):
                if i: time.sleep(random.uniform(2, 4))
                try:
                    r = rc.get(u, timeout=30000)
                    out.append((r.status, r.text(), r.url))
                except Exception as e:
                    out.append((0, "", f"error: {e}"))
        finally:
            rc.dispose()
        # Fallback: a real headless Chromium page, only if the light client was refused.
        bad = [i for i, (s, t, fu) in enumerate(out) if _is_blocked(s, t, fu)]
        if bad:
            b = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage", "--disable-gpu"])
            try:
                ctx = b.new_context(user_agent=BROWSER_UA, locale="en-US")
                ctx.add_cookies([{"name": "reddit_session", "value": ck, "domain": ".reddit.com",
                                  "path": "/", "secure": True, "httpOnly": True}])
                pg = ctx.new_page()
                for i in bad:
                    try:
                        r = pg.goto(urls[i], wait_until="domcontentloaded", timeout=45000)
                        out[i] = ((r.status if r else 0), pg.content(), pg.url)
                    except Exception as e:
                        out[i] = (0, "", f"error: {e}")
            finally:
                b.close()
    return out


def _cookie_problem(detail):
    msg = f"Reddit refused the logged-in fetch ({detail}) — the reddit_session cookie probably expired."
    log.error(msg)
    _state["fetch_error"] = msg
    try:
        last = float(open(COOKIE_ALERT_FILE).read().strip())
    except Exception:
        last = 0.0
    if time.time() - last < COOKIE_ALERT_EVERY or not DISCORD_WEBHOOK_URL:
        return
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content":
            "⚠️ WatchExchange Tracker: Reddit is refusing the logged-in fetch "
            f"({detail}). Your Reddit cookie probably expired — log in to Reddit again and "
            "replace /home/ubuntu/watchexchange-tracker/.reddit_cookie. (Max one warning per 12h.)"},
            timeout=15)
        with open(COOKIE_ALERT_FILE, "w") as f:
            f.write(str(time.time()))
    except Exception as e:
        log.warning("Cookie-expiry alert failed: %s", e)


def parse_listing(html_text, subreddit=None):
    entries = []
    for chunk in _THING_SPLIT.split(html_text)[1:]:
        head = chunk[:chunk.find(">")]
        cls = head[:head.find('"')]
        if "promoted" in cls or " link" not in " " + cls:
            continue
        a = dict(_ATTR_RE.findall(" " + head))
        if a.get("data-promoted") == "true":
            continue
        if subreddit and a.get("data-subreddit", "").lower() != subreddit.lower():
            continue
        m = _TITLE_A_RE.search(chunk)
        pid, perma = a.get("data-fullname"), a.get("data-permalink")
        if not (m and pid and perma):
            continue
        title = html.unescape(re.sub("<[^>]+>", "", m.group(1))).strip()
        try: ts = int(a.get("data-timestamp", "0")) / 1000.0
        except ValueError: ts = time.time()
        fm = _FLAIR_RE.search(chunk)
        tm = _THUMB_RE.search(chunk)
        thumb = tm.group(1) if tm else None
        if thumb and thumb.startswith("//"): thumb = "https:" + thumb
        entries.append(OldRedditEntry(pid, title, perma, a.get("data-author", "[unknown]"), ts,
                                      html.unescape(fm.group(1)) if fm else None, thumb))
    return entries


def fetch_listing(url, subreddit=None, critical=True):
    # critical=True is for r/<sub>/new/: a 401/403/login wall means the cookie
    # may have expired, and the cycle is a poll failure.
    # critical=False is for followed-user pages: a 403 usually means the account
    # is suspended or deleted. Log, skip that user, and never fire the cookie
    # alert or count the cycle as a failure.
    try:
        (status, text, final), = _pw_get([url])
    except Exception as e:
        log.warning("Fetch failed %s: %s", url, e)
        if critical:
            _state["fetch_error"] = f"Fetch failed: {e}"
        return []
    if status == 429:
        log.warning("Rate-limited (429), skipping this cycle: %s", url); return []
    if _is_blocked(status, text, final):
        if critical:
            _cookie_problem(f"HTTP {status} on {url}")
        else:
            log.warning("Skipping %s (HTTP %s) — not treating as a cookie expiry.", url, status)
        return []
    if status != 200:
        log.warning("Listing %s -> HTTP %s %s", url, status, final if status == 0 else "")
        if critical:
            _state["fetch_error"] = f"Listing HTTP {status}"
        return []
    entries = parse_listing(text, subreddit)
    if not entries:
        if critical:
            log.warning("Listing %s returned 200 but 0 posts parsed (layout change?)", url)
            _state["fetch_error"] = "0 posts parsed"
        else:
            log.info("No matching posts on %s", url)
    else:
        log.info("Fetched %d posts from %s", len(entries), url)
    return entries


_POST_MD_RE = re.compile(r'<div class="usertext-body[^"]*"[^>]*><div class="md">(.*?)</div>\s*</div>', re.S)


def _post_selftext(page_html):
    # Only look inside the post's own expando (before the comment area), never comments.
    i = page_html.find('<div class="expando ')
    if i < 0:
        return ""
    j = page_html.find('commentarea', i)
    m = _POST_MD_RE.search(page_html[i:(j if j > 0 else len(page_html))])
    return m.group(1) if m else ""


def _lazy_body(entry):
    # Post bodies aren't in the listing. Fetch one only when it could matter: a fresh,
    # unseen sell post whose title already mentions a tracked term, or a followed author.
    # Everything else is matched on its title alone (keeps Reddit requests minimal).
    thumb = f'<img src="{entry._thumb}">' if entry._thumb else ""
    if _state.get("priming"):
        return thumb
    title = (entry.title or "").lower()
    if REQUIRE_TAGS and not any(t in tags_of(entry.title) for t in REQUIRE_TAGS):
        return thumb
    terms = {t.lower() for w in load_watches() for t in w["terms"]}
    users = {u.lower() for u in load_users()}
    price_hit = bool(match_price_models(entry.title or "", ""))
    if not (any(t in title for t in terms) or author_of(entry).lower() in users or price_hit):
        return thumb
    url = entry.link.replace("https://www.reddit.com", "https://old.reddit.com")
    try:
        time.sleep(random.uniform(1.5, 3))
        (status, text, final), = _pw_get([url])
    except Exception as e:
        log.warning("Body fetch failed %s: %s", url, e); return thumb
    if status != 200 or _is_blocked(status, text, final):
        log.warning("Body fetch %s -> HTTP %s", url, status); return thumb
    log.info("Fetched body for: %s", entry.title[:70])
    return thumb + _post_selftext(text)


# ----------------------------------------------------------------------------- poll cycle
def iter_entries(users, scan_users=True):
    # /new catches everything fresh — including followed users, whose posts show up here
    # too and get matched by author in scan_once. This is the fast path every cycle.
    yield from fetch_listing(f"https://old.reddit.com/r/{SUBREDDIT}/new/", critical=True)
    if SCAN_USER_FEEDS and scan_users:
        sub = SUBREDDIT.lower()
        for u in users:
            time.sleep(1)
            for e in fetch_listing(f"https://old.reddit.com/user/{u}/submitted/",
                                      subreddit=sub, critical=False):
                yield e


def seen(c, pid): return c.execute("SELECT 1 FROM seen WHERE id=?", (pid,)).fetchone() is not None


def scan_once(suppress=False):
    watches, users = load_watches(), load_users()
    user_set = {u.lower() for u in users}
    max_age = MAX_AGE_MIN * 60
    now = time.time()
    sent = 0
    _state["cycle"] = _state.get("cycle", 0) + 1
    scan_users = (_state["cycle"] % USER_FEED_EVERY == 0)   # backstop only every Nth cycle
    for entry in iter_entries(users, scan_users):
        pid = getattr(entry, "id", None) or getattr(entry, "link", None)
        if not pid: continue
        with db() as c:
            if seen(c, pid): continue
        if max_age and (now - time_of(entry)) > max_age:
            with db() as c: c.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (pid, time.time()))
            continue
        title, body = getattr(entry, "title", "") or "", body_of(entry)
        followed = author_of(entry).lower() in user_set
        hits = watch_hits(title, body, watches)

        # Effective asking price for this listing (precise title price, or flair midpoint).
        flair = flair_of(entry)
        est = listing_price(title, body, flair)

        # Per-watch budget: drop matches whose asking price is over that watch's cap.
        # (Keep matches with no price estimate — better to over-alert than miss silently.)
        kept = [w for w in hits if not (w.get("max_price") and est and est > w["max_price"])]

        # Save asking-price comps for configured price-check models, even when the
        # post does not match a user watch term (and during priming).
        pmodels = match_price_models(title, body)
        if est and pmodels and SELL_RE.search(title):
            created = time_of(entry)
            for mid in pmodels:
                save_comp(pid, mid, est, created, title, source="live")

        # Deal score comes only from price-check models — never from brand-wide watch terms.
        best_pct, best_med, best_n, best_label = 0.0, None, None, None
        for mid in pmodels:
            stats = market_price(mid)
            if not (stats and est):
                continue
            pct = (stats["median"] - est) / stats["median"] * 100.0
            if best_med is None or pct > best_pct:
                best_pct, best_med = pct, stats["median"]
                best_n, best_label = stats["n"], stats["label"]
        is_deal = best_med is not None and best_pct >= DEAL_THRESHOLD_PCT

        reasons = []
        if followed: reasons.append(f"👤 Followed user u/{author_of(entry)}")
        if kept: reasons.append("🎯 " + ", ".join(w["label"] for w in kept))
        if is_deal:
            reasons.append(f"🔥 ~{round(best_pct)}% under {best_label} median (${best_med:,.0f}, n={best_n})")

        if reasons:
            kind = "deal" if is_deal else ("both" if (followed and kept) else ("user" if followed else "watch"))
            if suppress:
                log.info("[priming] would alert: %s", title[:70])
            else:
                if send_discord(entry, reasons, kind, est, best_med, best_pct, best_n, best_label):
                    record_alert(entry, reasons, kind, est, best_med, best_pct, best_n, best_label); sent += 1
                    log.info("ALERT: %s", title[:70])
        with db() as c:
            c.execute("INSERT OR IGNORE INTO seen VALUES (?,?)", (pid, time.time()))
    return sent


FAIL_WARN_AFTER = 5
FAIL_EXIT_AFTER = 10
FAIL_WARN_EVERY = 6 * 3600
_FAIL_TS_FILE = os.path.join(os.path.dirname(DB_PATH) or ".", ".fail_alert_ts")
_FAIL_FLAG_FILE = os.path.join(os.path.dirname(DB_PATH) or ".", ".fail_alerted")


def _post_status(text):
    if not DISCORD_WEBHOOK_URL: return False
    try:
        r = requests.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=15)
        return r.status_code in (200, 204)
    except Exception as e:
        log.warning("Status message to Discord failed: %s", type(e).__name__); return False


def _record_poll_result(ok, err=None):
    if ok:
        if _state.get("fails"):
            log.info("Polling recovered after %d failure(s).", _state["fails"])
        _state["fails"] = 0
        if os.path.exists(_FAIL_FLAG_FILE):
            if _post_status("✅ WatchExchange tracker: polling recovered and is working again."):
                try: os.remove(_FAIL_FLAG_FILE)
                except OSError: pass
        return
    _state["fails"] = _state.get("fails", 0) + 1
    n = _state["fails"]
    short = re.sub(r"/api/webhooks/\S+", "<webhook>", str(err or "unknown error"))[:200]
    log.warning("Poll failure %d in a row: %s", n, short)
    if n >= FAIL_WARN_AFTER:
        try: last = float(open(_FAIL_TS_FILE).read().strip())
        except Exception: last = 0.0
        if time.time() - last >= FAIL_WARN_EVERY:
            if _post_status(f"⚠️ WatchExchange tracker: polling has failed {n} times in a row: {short}"):
                try:
                    with open(_FAIL_TS_FILE, "w") as f: f.write(str(time.time()))
                    open(_FAIL_FLAG_FILE, "w").close()
                except OSError: pass
    if n >= FAIL_EXIT_AFTER:
        log.error("%d consecutive poll failures — exiting worker so gunicorn restarts it cleanly.", n)
        logging.shutdown()
        os._exit(3)


# ----------------------------------------------------------------------------- active scanner
# A second, much slower background job: hunts specific watches (brand/model/ref — not the
# broad r/Watchexchange term-matching above) across sites that aren't Reddit. None of them
# offer a feed, so this scrapes search-results pages directly, on ACTIVE_SCAN_INTERVAL_SECONDS
# (default 6h).
#
# All three sources run real anti-bot defenses, confirmed by hand before this was built: eBay
# returns a WAF "Error Page" block on a plain request; Chrono24 sits behind a Cloudflare
# Managed Challenge (needs real JS + cookies, its hardest tier); WatchUSeek runs a custom
# proof-of-work + headless-browser fingerprint check. We try a plain request first, then a
# real headless Chromium page (same approach as the old.reddit fetcher above) as a fallback.
# Expect this to be unreliable and need rework over time — the same way Reddit RSS did — not a
# bug to chase blindly. Each source tracks consecutive failures and posts a (rate-limited)
# Discord warning if one looks persistently blocked, so you find out rather than silently
# getting nothing. The exact HTML selectors below are a best effort against each site's public
# markup — none of them could be verified against a real, unblocked listings page while this
# was written (every direct fetch got challenged), so expect to need a correction pass once
# this runs for real and you can compare its hits against what you see in a browser.
SCAN_FAIL_THRESHOLD = 5          # consecutive blocked/errored checks before warning
SCAN_FAIL_ALERT_EVERY = 12 * 3600
_scan_fail_streak = {}           # source -> consecutive-failure count (in-process; resets on restart)

SCAN_LABELS = {"ebay": "eBay", "chrono24": "Chrono24", "watchuseek": "WatchUSeek"}
SCAN_COLOR = {"ebay": 0xE53238, "chrono24": 0x1A253C, "watchuseek": 0x2E7D32}


def _scan_alert_file(source):
    return os.path.join(os.path.dirname(DB_PATH) or ".", f".scan_fail_{source}_ts")


def _scan_blocked(source, detail):
    log.warning("Active scanner: %s looks blocked (%s)", source, detail)
    _scan_fail_streak[source] = _scan_fail_streak.get(source, 0) + 1
    if _scan_fail_streak[source] < SCAN_FAIL_THRESHOLD or not DISCORD_WEBHOOK_URL:
        return
    fp = _scan_alert_file(source)
    try:
        last = float(open(fp).read().strip())
    except Exception:
        last = 0.0
    if time.time() - last < SCAN_FAIL_ALERT_EVERY:
        return
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content":
            f"⚠️ WatchExchange Tracker: the active scanner's {SCAN_LABELS.get(source, source)} check "
            f"has failed {_scan_fail_streak[source]} times in a row ({detail}). It may be blocked "
            "and need a fix — expected to happen eventually, the same way Reddit RSS did."},
            timeout=15)
        with open(fp, "w") as f: f.write(str(time.time()))
    except Exception as e:
        log.warning("Scanner-block alert failed: %s", e)


def _scan_ok(source):
    _scan_fail_streak[source] = 0


def _scan_get(url, referer=None):
    """Plain request with browser-like headers. Returns (status, text); (0, '') on error."""
    headers = {"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9",
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    if referer: headers["Referer"] = referer
    try:
        r = requests.get(url, headers=headers, timeout=20)
        return r.status_code, r.text
    except Exception as e:
        log.warning("Scanner GET failed %s: %s", url, e)
        return 0, ""


def _scan_pw_render(url, wait_selector=None, wait_ms=4000):
    """Real headless Chromium page, for sources whose bot check needs JS/cookies to pass."""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        return "", f"playwright unavailable: {e}"
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage", "--disable-gpu"])
            try:
                ctx = b.new_context(user_agent=BROWSER_UA, locale="en-US")
                pg = ctx.new_page()
                pg.goto(url, wait_until="domcontentloaded", timeout=45000)
                if wait_selector:
                    try: pg.wait_for_selector(wait_selector, timeout=wait_ms)
                    except Exception: pass
                else:
                    pg.wait_for_timeout(wait_ms)
                return pg.content(), None
            finally:
                b.close()
    except Exception as e:
        return "", f"{type(e).__name__}: {e}"


def _scan_price_val(text):
    # Handles both "$6,200.50" (US) and "€8.500,00" / "€8.500" (EU thousands-separator)
    # formats, since Chrono24 prices are typically EU-formatted.
    m = re.search(r"[\d.,]+", text or "")
    if not m:
        return None
    num = m.group(0)
    if "," in num and "." in num:
        num = (num.replace(".", "").replace(",", ".") if num.rfind(",") > num.rfind(".")
               else num.replace(",", ""))
    elif "," in num:
        num = (num.replace(",", ".") if re.search(r",\d{2}$", num) else num.replace(",", ""))
    elif "." in num and not re.search(r"\.\d{2}$", num):
        num = num.replace(".", "")
    try:
        return float(num)
    except ValueError:
        return None


def scan_ebay(query):
    url = "https://www.ebay.com/sch/i.html?_nkw=" + requests.utils.quote(query) + "&_sop=10"  # newest first
    status, text = _scan_get(url, referer="https://www.ebay.com/")
    if status != 200 or "error page | ebay" in text[:2000].lower():
        text, err = _scan_pw_render(url, wait_selector="li.s-item")
        if err or not text or "error page | ebay" in text[:2000].lower():
            _scan_blocked("ebay", err or f"HTTP {status}")
            return []
    hits = []
    for chunk in re.findall(r'<li class="s-item[^"]*">(.*?)(?=<li class="s-item|</ul)', text, re.S):
        link_m = re.search(r'<a class="s-item__link"[^>]*href="([^"]+)"', chunk)
        title_m = re.search(r's-item__title[^"]*"[^>]*>(?:<span[^>]*>)?([^<]+)', chunk)
        price_m = re.search(r's-item__price">([^<]+)<', chunk)
        if not (link_m and title_m and price_m):
            continue
        title = html.unescape(title_m.group(1)).strip()
        if not title or title.lower() in ("shop on ebay", "new listing"):
            continue
        link = link_m.group(1).split("?")[0]
        idm = re.search(r"/itm/(\d+)", link)
        price_text = html.unescape(price_m.group(1)).strip()
        hits.append({"ext_id": idm.group(1) if idm else link, "title": title, "link": link,
                     "price_text": price_text, "price_val": _scan_price_val(price_text)})
    _scan_ok("ebay")
    return hits


def scan_chrono24(query):
    url = "https://www.chrono24.com/search/index.htm?query=" + requests.utils.quote(query)
    text, err = _scan_pw_render(url, wait_selector="a.js-article-item", wait_ms=9000)
    if err:
        _scan_blocked("chrono24", err)
        return []
    low = text.lower()
    if "enable javascript and cookies" in low or "checking your browser" in low or "cf-chl" in low:
        _scan_blocked("chrono24", "Cloudflare Managed Challenge not passed")
        return []
    hits = []
    for m in re.finditer(r'<a([^>]+class="[^"]*article-item[^"]*"[^>]*)>(.*?)</a>', text, re.S):
        attrs, inner = m.group(1), m.group(2)
        href_m = re.search(r'href="([^"]+)"', attrs)
        if not href_m:
            continue
        title_m = re.search(r'(?:title|data-title)="([^"]+)"', attrs) or re.search(r'>\s*([^<]{6,120})\s*<', inner)
        price_m = re.search(r'([€$£]\s?[\d.,]+)', inner)
        title = html.unescape(title_m.group(1)).strip() if title_m else ""
        if not title:
            continue
        link = href_m.group(1)
        if link.startswith("/"): link = "https://www.chrono24.com" + link
        price_text = price_m.group(1) if price_m else ""
        idm = re.search(r"--id(\d+)\.htm", link) or re.search(r"/(\d+)\.htm", link)
        hits.append({"ext_id": idm.group(1) if idm else link, "title": title, "link": link,
                     "price_text": price_text, "price_val": _scan_price_val(price_text)})
    _scan_ok("chrono24")
    return hits


def scan_watchuseek(query):
    url = "https://www.watchuseek.com/search/?q=" + requests.utils.quote(query) + "&o=date"
    text, err = _scan_pw_render(url, wait_selector="a[href*='/threads/'], a[href*='showthread']", wait_ms=9000)
    if err:
        _scan_blocked("watchuseek", err)
        return []
    low = text.lower()
    if "pow_challenge_data" in low or "checking your browser" in low:
        _scan_blocked("watchuseek", "anti-bot challenge not passed")
        return []
    hits, seen_links = [], set()
    for m in re.finditer(r'<a[^>]+href="([^"]*(?:/threads/|showthread\.php)[^"]*)"[^>]*>([^<]{4,120})</a>', text):
        link, title = m.group(1), html.unescape(m.group(2)).strip()
        if link in seen_links:
            continue
        seen_links.add(link)
        if link.startswith("/"): link = "https://www.watchuseek.com" + link
        if not title or title.lower() in ("reply", "quote", "watchuseek"):
            continue
        idm = re.search(r"\.(\d+)/?$", link) or re.search(r"[?&]t=(\d+)", link)
        hits.append({"ext_id": idm.group(1) if idm else link, "title": title, "link": link,
                     "price_text": "", "price_val": None})
    _scan_ok("watchuseek")
    return hits


SCAN_FETCHERS = {"ebay": scan_ebay, "chrono24": scan_chrono24, "watchuseek": scan_watchuseek}


def _scan_match(terms, exclude, max_price, hit):
    hay = (hit["title"] or "").lower()
    if not all(t.lower() in hay for t in terms):
        return False
    if any(x.lower() in hay for x in exclude):
        return False
    if max_price and hit.get("price_val") and hit["price_val"] > max_price:
        return False
    return True


def _send_scan_discord(hit, source, reason):
    if not DISCORD_WEBHOOK_URL:
        log.error("No DISCORD_WEBHOOK_URL set — cannot send."); return False
    embed = {"title": (hit["title"] or "(no title)")[:250], "url": hit["link"],
             "description": reason, "color": SCAN_COLOR.get(source, 0x6F8CFF),
             "fields": [{"name": "Source", "value": SCAN_LABELS.get(source, source), "inline": True}],
             "footer": {"text": "WatchExchange Tracker — active scanner"}}
    if hit.get("price_text"):
        embed["fields"].append({"name": "Price", "value": hit["price_text"], "inline": True})
    for _ in range(4):
        resp = requests.post(DISCORD_WEBHOOK_URL, json={"embeds": [embed]}, timeout=15)
        if resp.status_code in (200, 204): return True
        if resp.status_code == 429:
            time.sleep(float(resp.json().get("retry_after", 2)) + 0.5); continue
        log.error("Discord failed (%s): %s", resp.status_code, resp.text[:200]); return False
    return False


def scan_sources_once(targets=None, force_alert=False):
    """Run every configured source against every scan target once. force_alert=True (used by
    the manual "run now" API) sends/records a match even on a target's first-ever run; the
    automatic background cycle leaves it False so a newly-added target primes silently instead
    of dumping every already-existing match into Discord at once."""
    targets = targets if targets is not None else load_scan_watches()
    if not targets:
        return 0
    sent = 0
    first = True
    for source in SCAN_SOURCES:
        fetch = SCAN_FETCHERS.get(source)
        if not fetch:
            continue
        for t in targets:
            if not first:
                time.sleep(random.uniform(1.5, 3))   # be gentle between fetches
            first = False
            with db() as c:
                target_primed = c.execute(
                    "SELECT 1 FROM scan_seen WHERE scan_id=? LIMIT 1", (t["id"],)).fetchone() is not None
            try:
                hits = fetch(" ".join(t["terms"]))
            except Exception as e:
                _scan_blocked(source, f"{type(e).__name__}: {e}")
                continue
            for h in hits:
                if not _scan_match(t["terms"], t["exclude"], t["max_price"], h):
                    continue
                with db() as c:
                    dup = c.execute("SELECT 1 FROM scan_seen WHERE source=? AND scan_id=? AND ext_id=?",
                                    (source, t["id"], h["ext_id"])).fetchone()
                    if dup:
                        continue
                    c.execute("INSERT OR IGNORE INTO scan_seen VALUES (?,?,?,?)",
                              (source, t["id"], h["ext_id"], time.time()))
                if not target_primed and not force_alert:
                    log.info("[scanner priming] %s: would alert %s", source, h["title"][:70])
                    continue
                reason = f'🔭 Active scanner — {SCAN_LABELS[source]} match for "{t["label"]}"'
                ok = _send_scan_discord(h, source, reason)
                with db() as c:
                    c.execute("INSERT INTO scan_hits (scan_id,source,title,link,price,price_val,ts) "
                              "VALUES (?,?,?,?,?,?,?)",
                              (t["id"], source, h["title"], h["link"], h.get("price_text") or "",
                               h.get("price_val"), time.time()))
                    c.execute("DELETE FROM scan_hits WHERE id NOT IN "
                              "(SELECT id FROM scan_hits ORDER BY ts DESC LIMIT 200)")
                if ok:
                    sent += 1
    return sent


def scanner_poller():
    while True:
        try:
            n = scan_sources_once()
            if n: log.info("Active scanner sent %d alert(s).", n)
        except Exception as e:
            log.exception("Active scanner cycle failed: %s", e)
        time.sleep(max(300, SCAN_INTERVAL + random.uniform(-120, 300)))   # jitter


def poller():
    init_db()
    threading.Thread(target=_safe_backfill, daemon=True).start()
    with db() as c:
        primed = c.execute("SELECT 1 FROM seen LIMIT 1").fetchone() is not None
    if not primed and not NOTIFY_ON_FIRST_RUN:
        log.info("First run: priming (no notifications)...")
        _state["priming"] = True
        try: scan_once(suppress=True)
        except Exception as e: log.warning("Prime failed: %s", e)
        _state["priming"] = False
        log.info("Primed.")
    while True:
        try:
            # Stay in silent priming mode until a poll has actually recorded posts, so a
            # failed first fetch can never turn into a burst of alerts for old listings.
            with db() as c:
                unprimed = c.execute("SELECT 1 FROM seen LIMIT 1").fetchone() is None
            _state["fetch_error"] = None
            _state["priming"] = unprimed and not NOTIFY_ON_FIRST_RUN
            n = scan_once(suppress=_state["priming"])
            _state["priming"] = False
            _state["last_poll"] = time.time(); _state["last_error"] = _state.get("fetch_error")
            if n: log.info("Sent %d alert(s).", n)
            _record_poll_result(not _state.get("fetch_error"), _state.get("fetch_error"))
        except Exception as e:
            _state["priming"] = False
            _state["last_error"] = str(e); log.exception("Poll failed: %s", e)
            _record_poll_result(False, f"{type(e).__name__}: {e}")
        time.sleep(max(60, POLL_INTERVAL + random.uniform(-20, 40)))   # jitter


# ----------------------------------------------------------------------------- flask
app = Flask(__name__, static_folder="templates", static_url_path="")

# Signed session cookie so the home-screen web app can stay logged in (iOS standalone
# mode can't show the HTTP Basic Auth dialog). Key is derived from APP_PASSWORD so it
# stays stable across restarts — no re-login on every deploy — unless SECRET_KEY is set.
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(
    ("watchexchange-tracker::" + APP_PASSWORD).encode()).hexdigest()
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure by default (Railway is HTTPS); set COOKIE_SECURE=false for local http testing.
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
)


def check_auth(u, p): return p == APP_PASSWORD


def _authed():
    if not APP_PASSWORD:
        return True
    if session.get("authed"):
        return True
    auth = request.authorization          # keep Basic Auth working for curl/API clients
    return bool(auth and check_auth(auth.username, auth.password))


def protected(f):
    @wraps(f)
    def w(*a, **k):
        if _authed():
            return f(*a, **k)
        if request.path.startswith("/api"):
            return jsonify({"error": "unauthorized"}), 401
        return redirect(url_for("login", next=request.path))
    return w


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD or _authed():
        return redirect(url_for("index"))
    if request.method == "POST":
        if check_auth(None, (request.form.get("password") or "").strip()):
            session.permanent = True
            session["authed"] = True
            dest = request.form.get("next") or "/"
            return redirect(dest if dest.startswith("/") else "/")
        # Re-show the form with an error flag (GET, so refresh won't resubmit).
        return redirect(url_for("login", err=1, next=request.form.get("next") or ""))
    return send_from_directory("templates", "login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@protected
def index():
    return send_from_directory("templates", "index.html")


@app.route("/api/state")
@protected
def api_state():
    return jsonify({
        "subreddit": SUBREDDIT,
        "poll_interval": POLL_INTERVAL,
        "require_tags": REQUIRE_TAGS,
        "watches": load_watches(),
        "users": load_users(),
        "last_poll": _state["last_poll"],
        "last_error": _state["last_error"],
        "webhook_set": bool(DISCORD_WEBHOOK_URL),
    })


@app.route("/api/watches", methods=["POST"])
@protected
def add_watch():
    d = request.get_json(force=True) or {}
    if d.get("terms"):
        terms = [t for t in d["terms"] if t]
        exclude = d.get("exclude") or []
        try:
            max_price = float(d["max_price"]) if d.get("max_price") not in (None, "") else None
        except (TypeError, ValueError):
            max_price = None
    else:
        parsed = parse_watch_query(d.get("query") or "")
        terms = parsed["terms"]
        exclude = d.get("exclude") or parsed["exclude"]
        try:
            max_price = float(d["max_price"]) if d.get("max_price") not in (None, "") else parsed["max_price"]
        except (TypeError, ValueError):
            max_price = parsed["max_price"]
    if not terms: return jsonify({"error": "Enter at least one term, e.g. 'submariner 16610'."}), 400
    label = (d.get("label") or " ".join(terms)).strip()
    with db() as c:
        cur = c.execute("INSERT INTO watches (label,terms,exclude,created,max_price) VALUES (?,?,?,?,?)",
                        (label, json.dumps(terms), json.dumps(exclude), time.time(), max_price))
        wid = cur.lastrowid
    # Price-check medians live in price_comps (Arctic Shift + live polls), not per-watch cache.
    return jsonify({"ok": True})


@app.route("/api/watches/<int:wid>", methods=["DELETE"])
@protected
def del_watch(wid):
    with db() as c: c.execute("DELETE FROM watches WHERE id=?", (wid,))
    return jsonify({"ok": True})


@app.route("/api/users", methods=["POST"])
@protected
def add_user():
    name = (request.get_json(force=True).get("username") or "").replace("u/", "").replace("/u/", "").strip()
    if not name: return jsonify({"error": "Enter a username."}), 400
    try:
        with db() as c: c.execute("INSERT INTO users (username,created) VALUES (?,?)", (name, time.time()))
    except sqlite3.IntegrityError:
        return jsonify({"error": "Already following that user."}), 400
    return jsonify({"ok": True})


@app.route("/api/users/<int:uid>", methods=["DELETE"])
@protected
def del_user(uid):
    with db() as c: c.execute("DELETE FROM users WHERE id=?", (uid,))
    return jsonify({"ok": True})


# users delete by name (UI passes id from /api/state via a parallel list) — provide name route too
@app.route("/api/users/by-name/<name>", methods=["DELETE"])
@protected
def del_user_by_name(name):
    with db() as c: c.execute("DELETE FROM users WHERE username=?", (name,))
    return jsonify({"ok": True})


@app.route("/api/alerts")
@protected
def api_alerts():
    limit = min(int(request.args.get("limit", 40)), 200)
    with db() as c:
        rows = c.execute("SELECT * FROM alerts ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/price-history")
@protected
def api_price_history():
    wid = request.args.get("watch_id", type=int)
    w = next((x for x in load_watches() if x["id"] == wid), None)
    if not w:
        return jsonify({"error": "Unknown watch."}), 404
    try:
        return jsonify(price_series(w, force=bool(request.args.get("refresh"))))
    except Exception as e:
        log.exception("price-history failed")
        return jsonify({"error": f"Price lookup failed: {e}"}), 502


@app.route("/api/test", methods=["POST"])
@protected
def api_test():
    if not DISCORD_WEBHOOK_URL: return jsonify({"error": "No webhook configured."}), 400
    r = requests.post(DISCORD_WEBHOOK_URL, json={"content": "✅ WatchExchange Tracker test — your webhook works."}, timeout=15)
    return (jsonify({"ok": True}) if r.status_code in (200, 204)
            else (jsonify({"error": f"Discord returned {r.status_code}"}), 400))


@app.route("/api/scans")
@protected
def api_scans():
    with db() as c:
        rows = c.execute("SELECT * FROM scan_hits ORDER BY ts DESC LIMIT 60").fetchall()
    return jsonify({"targets": load_scan_watches(), "hits": [dict(r) for r in rows],
                     "sources": SCAN_SOURCES, "interval": SCAN_INTERVAL})


@app.route("/api/scans", methods=["POST"])
@protected
def add_scan():
    d = request.get_json(force=True) or {}
    parsed = parse_watch_query(d.get("query") or "")
    terms = parsed["terms"]
    exclude = d.get("exclude") or parsed["exclude"]
    try:
        max_price = float(d["max_price"]) if d.get("max_price") not in (None, "") else parsed["max_price"]
    except (TypeError, ValueError):
        max_price = parsed["max_price"]
    if not terms:
        return jsonify({"error": "Enter a model or reference, e.g. 'Omega Speedmaster 311.30.42.30.01.005'."}), 400
    label = (d.get("label") or " ".join(terms)).strip()
    with db() as c:
        c.execute("INSERT INTO scan_watches (label,terms,exclude,max_price,created) VALUES (?,?,?,?,?)",
                  (label, json.dumps(terms), json.dumps(exclude), max_price, time.time()))
    return jsonify({"ok": True})


@app.route("/api/scans/<int:sid>", methods=["DELETE"])
@protected
def del_scan(sid):
    with db() as c: c.execute("DELETE FROM scan_watches WHERE id=?", (sid,))
    return jsonify({"ok": True})


@app.route("/api/scans/<int:sid>/run-now", methods=["POST"])
@protected
def run_scan_now(sid):
    t = next((x for x in load_scan_watches() if x["id"] == sid), None)
    if not t:
        return jsonify({"error": "Unknown scan target."}), 404
    try:
        sent = scan_sources_once(targets=[t], force_alert=True)
    except Exception as e:
        log.exception("Manual scan run failed")
        return jsonify({"error": f"Scan failed: {e}"}), 502
    return jsonify({"ok": True, "sent": sent})


# ----------------------------------------------------------------------------- start poller (once)
def start_poller_once():
    if getattr(start_poller_once, "_started", False): return
    start_poller_once._started = True
    threading.Thread(target=poller, daemon=True).start()
    log.info("Poller thread started (every %ss, r/%s).", POLL_INTERVAL, SUBREDDIT)


def start_scanner_once():
    if getattr(start_scanner_once, "_started", False): return
    start_scanner_once._started = True
    threading.Thread(target=scanner_poller, daemon=True).start()
    log.info("Active scanner thread started (every %ss, sources=%s).", SCAN_INTERVAL, ",".join(SCAN_SOURCES))


if os.environ.get("TRACKER_SKIP_POLLER") != "1":
    start_poller_once()
    start_scanner_once()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
