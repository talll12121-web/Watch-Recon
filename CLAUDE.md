# WatchExchange Tracker — Project Handoff (for Claude Code)

> Context file for continuing this project. Rename to `CLAUDE.md` (already done)
> to have Claude Code auto-load it as project memory.
>
> **This file was out of sync with the real project for months** — the repo's git
> history (11 commits of real feature work: price charts, deal detection, PWA
> login) was never reflected here, and a parallel chat later took the app much
> further (Reddit RSS shutdown workaround, price-history/deal scoring backfill,
> quoted-phrase search) without those changes ever reaching this repo. Both are
> now merged in. Keep this file updated as things change — it drifted before.

## TL;DR
A Flask web app that tracks r/WatchExchange, matches watches you're hunting and
users you follow, flags listings priced well under the going rate for that
model, and sends **Discord** notifications (reach your iPhone via the Discord
app). Interactive, installable-as-PWA UI to add/remove watches live, with
per-model price-history charts. **Built, tested, and already deployed** — it
runs 24/7 as a systemd service on your OVH VPS (London, Ubuntu), alongside your
trading tools, without touching them.

## Goal
- Monitor r/WatchExchange for specific watch models/refs (e.g. `submariner 16610`).
- Also alert on every post by specific followed users.
- Flag listings that are a real deal vs. recent asking prices for that model.
- Notify via Discord → lands on your iPhone.
- Web UI (installable to the home screen as a PWA) to manage watches/users live.

## Key decision: how it reads Reddit (this has changed twice)
1. **Reddit API** — never used. `reddit.com/prefs/apps` app creation is gated
   behind a "Responsible Builder" registration step that kept silently failing.
2. **Public RSS** (`/r/{sub}/new/.rss`, `/user/{name}/submitted/.rss`) — the
   original approach, no credentials needed. Worked for a while, but Reddit's
   datacenter-IP blocking and rate limits made it unreliable from a VPS.
3. **Logged-in old.reddit scraping (current)** — **Reddit shut down all public
   RSS feeds on 2026-11-13**, forcing this move. The app now fetches
   `old.reddit.com` listing pages through **Playwright**, using your own
   `reddit_session` cookie value (read from a local file, `REDDIT_COOKIE_FILE`,
   default `.reddit_cookie` — never committed, never put in `.env`). It tries a
   lightweight HTTP client first and falls back to a real headless Chromium page
   only if that gets blocked/redirected to a login wall. The parsed HTML is
   mapped into an object that quacks like a `feedparser` RSS entry
   (`OldRedditEntry`), so everything downstream (matching, Discord, DB, price
   history) is unchanged from the RSS-era code.
   - The cookie **will expire periodically** — when every fetch starts failing
     with a login wall, the app posts a one-time-per-12h Discord warning telling
     you to log into Reddit again and replace the cookie file on the VPS.
   - A 403 from a *followed user's* page (`critical=False`) is treated as that
     account being suspended/deleted, not a cookie problem — it's skipped
     silently and never fires the cookie alert.
   - An authenticated PRAW "API edition" was considered as a fallback but isn't
     needed — the cookie approach works.

## Architecture
- **app.py** — Flask app. A background daemon thread polls r/WatchExchange and
  followed-user pages every `POLL_INTERVAL_SECONDS` (followed-user pages are a
  slower backstop, scanned every `USER_FEED_EVERY_CYCLES`th cycle — their posts
  usually show up in `/new` first), matches against the DB watch/user lists,
  scores deals against price history, sends the Discord webhook, and records
  each alert.
- **SQLite** (`tracker.db`) — tables: `watches`, `users`, `seen` (dedup),
  `alerts` (last ~200, shown in UI), plus a price-comps table for per-model
  asking-price history.
- **Price history / deal detection** — sell-tagged (`WTS`/`WTT`) listings save
  their asking price (precise title price preferred, flair range as fallback/
  validation) tagged to any configured price-check model. `backfill_comps()`
  pulls a year of history per model from **Arctic Shift**
  (`arctic-shift.photon-reddit.com`), a free Reddit archive, since Pullpush
  (the original idea) blocks automated requests. Deal score = how far a new
  listing's price is below the trailing-90-day median for that exact model
  (never from broad brand-wide watch terms); a listing `DEAL_THRESHOLD_PCT`
  (default 12%) under median gets a 🔥 deal alert and a price-history chart
  (`/api/price-history`) is available per watch.
- **Watch query syntax** (`parse_watch_query`) — space-separated words are
  separate terms (all must appear); `"quoted phrases"` match as one exact
  phrase; a leading `-` excludes a word or `-"quoted phrase"`; a token like
  `<9k` or `<$3,000` sets a per-watch price cap (listings priced over the cap
  are dropped even if the terms match). Example:
  `"jump hour" -quartz <3k` → phrase "jump hour", excludes "quartz", caps at $3,000.
- **Active scanner** — a separate background thread (`scanner_poller`/`scan_sources_once`
  in `app.py`) from the main r/Watchexchange poller, running every `SCAN_INTERVAL`.
  Scan targets live in their own `scan_watches` table (same term/exclude/budget
  shape as `watches`, via the same `parse_watch_query`), dedup is per
  `(source, scan_id, ext_id)` in `scan_seen` so two targets matching the same
  listing don't suppress each other, and hits are recorded to `scan_hits`
  (last 200, shown in its own UI feed) and alerted to Discord with a 🔭 embed.
  A newly-added target primes silently on its first automatic check (like the
  main poller) unless triggered via "run now", which always alerts.
- **Auth** — session-cookie login (`templates/login.html`, any username +
  `APP_PASSWORD`) rather than HTTP Basic Auth, specifically so an iOS
  home-screen PWA install stays logged in. Session key is `SECRET_KEY` if set,
  else derived from `APP_PASSWORD` (restarts invalidate sessions if the
  password later changes and no `SECRET_KEY` was set).
- **PWA** — `templates/manifest.webmanifest` + `templates/icon-{180,192,512}.png`
  (generated by `make_icons.py`, mirrors the inline SVG watch-dial logo in
  `index.html`) so "Add to Home Screen" on iOS behaves like a real app icon.
- **templates/index.html** — interactive UI (vanilla JS, same-origin fetch):
  watch/user management, recent alerts, per-model price charts.
- Only *static* secret in the system = `DISCORD_WEBHOOK_URL`. The Reddit cookie
  is a live session token (not a static secret) and lives in its own file, not
  in `.env`.

## Files
| file | purpose |
|------|---------|
| `app.py` | backend: old.reddit poller (Playwright), matching, deal scoring, Discord, JSON API |
| `templates/index.html` | interactive control-panel UI + price charts |
| `templates/login.html` | session-cookie login page |
| `templates/manifest.webmanifest`, `templates/icon-{180,192,512}.png` | PWA home-screen install |
| `make_icons.py` | one-off: regenerate the PWA icons from the inline SVG logo (needs Pillow) |
| `gunicorn.conf.py` | binds `$PORT` in Python (a literal `$PORT` in a shell-expanded start command crashed Railway); `workers=1` |
| `watch-tracker.service` | the actual systemd unit running in production on the VPS |
| `requirements.txt` | flask, gunicorn, requests, feedparser, python-dotenv, playwright |
| `Procfile`, `Dockerfile` | **legacy** — kept working for an optional Railway/Render/container deploy, but production runs via `watch-tracker.service` on a VPS, not these |
| `test_deals.py`, `test_quotes.py`, `test_tags.py`, `test_scanner.py` | offline tests (no network) for deal-scoring, quote/phrase parsing, title-tag matching, active-scanner matching/price parsing |
| `.env.example` | env var template |
| `README.md` | setup + deploy guide |

## Matching rules
- A watch = terms + optional excludes + optional price cap, parsed by
  `parse_watch_query` (see syntax above). Watch matches only count for posts
  tagged `WTS`/`WTT` in the title (`WATCH_REQUIRE_TAGS`). Followed-user alerts
  fire on ANY of their posts in the sub, any tag.
- Dedup by Reddit post id (`seen` table). First run primes `seen` silently to
  avoid a notification storm; set `NOTIFY_ON_FIRST_RUN=true` once to test against
  existing posts.
- Deal detection runs independently of watch terms, against configured
  price-check models only.

## Environment variables
| var | required | default | notes |
|-----|----------|---------|-------|
| `DISCORD_WEBHOOK_URL` | yes | — | **secret — never commit** |
| `APP_PASSWORD` | strongly recommended | empty | any username + this password logs into the UI |
| `SECRET_KEY` | no | derived from `APP_PASSWORD` | set for session stability independent of password changes |
| `REDDIT_COOKIE_FILE` | yes (for live fetches) | `./.reddit_cookie` next to `app.py` | your Reddit `reddit_session` cookie value; **never commit**; expires periodically |
| `BROWSER_USER_AGENT` | no | a recent desktop Chrome UA | sent with the cookie |
| `COOKIE_SECURE` | no | `true` | set `false` only for local HTTP testing |
| `SUBREDDIT` | no | `Watchexchange` | |
| `POLL_INTERVAL_SECONDS` | no | `120` | |
| `WATCH_REQUIRE_TAGS` | no | `WTS,WTT` | |
| `MAX_POST_AGE_MINUTES` | no | `720` | ignore older posts |
| `SCAN_FOLLOWED_USER_FEEDS` | no | `true` | per-user pages as a backstop behind `/new` |
| `USER_FEED_EVERY_CYCLES` | no | `5` | how often the (slower, more-throttled) per-user backstop runs |
| `NOTIFY_ON_FIRST_RUN` | no | `false` | |
| `USER_AGENT` | no | descriptive default | |
| `DB_PATH` | no | `./tracker.db` | **point at a persistent volume in the cloud** |
| `DEAL_THRESHOLD_PCT` | no | `12` | % under median to flag as a deal |
| `ARCTIC_SHIFT_API` | no | `arctic-shift.photon-reddit.com/...` | free Reddit archive used for price backfill |
| `COMP_BACKFILL_DAYS` / `COMP_LOOKBACK_DAYS` / `COMP_MIN_SAMPLES` | no | `365` / `90` / `5` | history window + minimum sample size for a median |
| `PORT` | no | `8000` | |
| `TRACKER_SKIP_POLLER` | no | unset | set `1` to import the app without starting either background poller (used by tests) |
| `ACTIVE_SCAN_INTERVAL_SECONDS` | no | `21600` (6h) | active-scanner cadence |
| `ACTIVE_SCAN_SOURCES` | no | `ebay,chrono24,watchuseek` | comma-separated; drop a source here if it's reliably blocked |

## Status
✅ Built, tested, **and deployed** — running 24/7 as `watch-tracker.service` on
the VPS, alerting live to Discord, with real price history backfilled from
Arctic Shift (e.g. ~$10,500 median for a Submariner 16610, ~$6,050 for a
Speedmaster Professional, from 90-day samples at last check).
✅ Logged-in old.reddit fetch, deal scoring, quoted-phrase search, PWA login —
all live and in day-to-day use.
✅ Quote support in the add-watch box itself — this was already live in the UI
(the earlier note here saying otherwise was stale; the input placeholder and
hint text already describe `"phrase"`/`-exclude`/`<budget>` syntax directly).
🧪 **Active scanner (new, unverified against real traffic)** — a second
background job that hunts one or more user-picked watches (brand/model/ref)
across eBay, Chrono24 and WatchUSeek every `ACTIVE_SCAN_INTERVAL_SECONDS`
(default 6h), added via its own "Active scanner" panel in the UI.
**Important caveat on how this was built:** before writing it, direct test
requests to all three sites were made from the *Claude Code cloud session*
that built this, NOT from the VPS — eBay returned a WAF block page, Chrono24 a
Cloudflare Managed Challenge, WatchUSeek a proof-of-work + headless-browser
fingerprint check. That cloud session had no access to the VPS to test from
there instead, so whether the VPS's IP/network gets the same treatment is
genuinely unknown, not confirmed — these classes of bot defense often (not
always) trigger on datacenter/VPS traffic broadly, but that's an inference,
not a measurement from production. Because every direct fetch from that
session got challenged, the HTML selectors in `scan_ebay`/`scan_chrono24`/
`scan_watchuseek` in `app.py` are a best-effort guess never checked against a
real unblocked listings page either way. Treat the whole feature as
unverified until it's actually run on the VPS. Each source alerts to Discord
(rate-limited, max 1/12h) after 5 consecutive blocked/errored checks so you
find out instead of silently getting nothing. Use the chip's "run now" (▶)
button or `POST /api/scans/<id>/run-now` to test a target immediately instead
of waiting for the next cycle — that first real run on the VPS is the actual
test this never got.

## Gotchas / constraints
- Single gunicorn worker only (`workers=1` in `gunicorn.conf.py`) — multiple
  workers = multiple pollers = duplicate alerts.
- The Reddit cookie **will expire**. Watch for the Discord "cookie probably
  expired" warning (max one per 12h); log into Reddit again and replace the
  cookie file on the VPS (`/home/ubuntu/watchexchange-tracker/.reddit_cookie`
  in production).
- A 403 on a specific followed user is usually that account being suspended,
  not a cookie problem — don't chase it as one.
- Dashboard is reached over Tailscale (`trading-ovh:8443` /
  `https://trading-ovh.taildf4c6d.ts.net:8443/`), not exposed publicly; Discord
  alerts reach the phone without Tailscale.
- Deal scoring only ever uses configured price-check models (specific refs like
  "Submariner 16610"), never broad brand-wide watch terms — those would mix
  unrelated models' prices into one "median".
- Arctic Shift is a free community archive, not guaranteed to stay up; once
  history is saved locally the tracker keeps itself current regardless.
- Prices are **asking** prices from r/Watchexchange, not sold prices, so the
  "typical price" runs a bit high; box/papers vs. watch-only isn't distinguished
  yet (a possible future refinement).
- Free cloud filesystems are ephemeral → if you ever move off the VPS to
  Railway/Render without a mounted volume, the watch list resets on redeploy;
  `seen` resetting is harmless (re-primes, no spam).
- `.env` and `*.db` must not be committed (see `.gitignore`); neither should the
  Reddit cookie file.
- iPhone cannot host the poller (iOS kills background tasks) — it only
  receives alerts via Discord and manages watches via the installed PWA.
- The active scanner's eBay/Chrono24/WatchUSeek fetchers use the *same*
  Playwright/Chromium install as the Reddit fetcher — no extra setup needed,
  but it does mean more headless-browser launches per cycle (one per
  source × target that needs the browser fallback), which is part of why its
  interval defaults to hours, not minutes, unlike the main poller.

## Optional follow-ups (not done yet)
- Verify the active scanner's eBay/Chrono24/WatchUSeek selectors against real
  (unblocked) listing pages and fix whatever's wrong — they were written
  without ever seeing one, by design/necessity (see Status above).
- If WatchUSeek or eBay prove reliably unscrapable too, eBay has a free
  official Browse API (needs a one-time developer account) as a fallback —
  deliberately not used initially since scraping was the chosen tradeoff here.
- Distinguish box/papers vs. watch-only in price comps.
- Native iOS push via ntfy/Pushover alongside Discord (not pursued — Discord
  already covers it).
- Swap to authenticated PRAW if Reddit credentials are ever obtained (not
  needed — the cookie approach works).
