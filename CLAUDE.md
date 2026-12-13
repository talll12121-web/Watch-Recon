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
  `alerts` (last ~200, shown in UI), `blocks` (global block list), plus a
  price-comps table for per-model asking-price history.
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
  A leading `=` on a bare word (e.g. `=LE`) is case-sensitive and whole-word
  only — matches "...Black Bay LE 2024" but not "SALE" or a lowercase "le"
  buried in another word; works as an exclude too (`-=LE`). This is handled
  in `_term_matches`/`watch_hits`, not the parser — `parse_watch_query`
  (Python) and its JS mirror in `index.html` just pass the raw `=word` token
  through unchanged into `terms`/`exclude`.
- **Global block list** — typing only `-word`s with no word to look for (e.g.
  `-seiko`) in the Hunting box adds them to the `blocks` table (`/api/blocks`)
  instead of creating a watch; shown as red "Blocked" chips. A post containing
  any block term matches **no watch** (`watch_hits(..., blocks)`), checked
  with the same `_term_matches` rules (so `-=LE` works). Blocks do **not**
  silence followed-user alerts — following someone is an explicit choice.
  Add errors now show right under each input (`#watch-toast`/`#user-toast`)
  instead of off-screen below the Following panel, which made Add look broken.
- **Auth** — session-cookie login (`templates/login.html`, any username +
  `APP_PASSWORD`) rather than HTTP Basic Auth, specifically so an iOS
  home-screen PWA install stays logged in. Session key is `SECRET_KEY` if set,
  else derived from `APP_PASSWORD` (restarts invalidate sessions if the
  password later changes and no `SECRET_KEY` was set).
- **PWA** — `templates/manifest.webmanifest` + `templates/icon-{180,192,512}.png`
  (generated by `make_icons.py`, mirrors the inline SVG watch-dial logo in
  `index.html`) so "Add to Home Screen" on iOS behaves like a real app icon.
- **templates/index.html** — interactive UI (vanilla JS, same-origin fetch),
  an iPhone "Liquid Glass" design (dark only — the PWA's black-translucent
  status bar always draws white text): large title folding into a glass nav
  bar, then three sections, each with its own colour — Hunting (orange),
  Following (indigo), Recent alerts (blue).
  - Watches are grouped into colour-coded categories computed client-side from
    the watch text (`CATS` regexes: Models / Styles / Rare & limited / Sales &
    giveaways / Other); blocks are red chips. Tapping a watch's name opens its
    price-history sheet; × removes with an Undo banner (Undo re-POSTs it).
  - The `?` button sits at the left of the Hunting text box, and the syntax
    guide opens right below the box (the user asked for it there, not in the
    panel header, so it reads under where they type).
  - Alert cards: the whole card opens the Reddit post; the stripe/label colour
    is Deal (gold) / Followed seller (indigo) / the matched watch's category
    (parsed from the `🎯 label` part of `alerts.reason`). Titles containing a
    reference (first token with 3+ digits that isn't a year — `refOf()`) get a
    "Learn more" pill that opens a Google search for "<brand model ref> watch
    reference".
  - Polling updates the feed in place (keyed by alert id), so new alerts slide
    in at the top without restarting animations on existing cards.
  - Transitions: skeleton loader → blurred cross-fade, shimmer "Checking…"
    status, organic edge glow on deal cards, error shake, success check on Add,
    input dissolve, number pop, guide morphing out of the `?`, toast that leaves
    faster than it arrives. All have `prefers-reduced-motion` fallbacks.
- **Materials/motion** — the price-history sheet is a real fluid, Apple-design-
  style bottom sheet (Motion library, loaded from a CDN via a `<script
  type="module">`): spring open/close, 1:1 draggable dismiss with rubber-
  banding and velocity-aware settle-vs-dismiss, translucent `backdrop-filter`
  materials on the header/sheet, instant `:active` press feedback, and
  `prefers-reduced-motion`/`prefers-reduced-transparency` fallbacks. Degrades
  gracefully (snaps instead of animating) if the CDN fails to load.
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
| `test_deals.py`, `test_quotes.py`, `test_tags.py`, `test_exact_case.py`, `test_blocks.py` | offline tests (no network) for deal-scoring, quote/phrase parsing, title-tag matching, the `=WORD` exact-case/whole-word syntax, the global block list |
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
| `TRACKER_SKIP_POLLER` | no | unset | set `1` to import the app without starting the background poller (used by tests) |

## Status
✅ Built, tested, **and deployed** — running 24/7 as `watch-tracker.service` on
the VPS, alerting live to Discord, with real price history backfilled from
Arctic Shift (e.g. ~$10,500 median for a Submariner 16610, ~$6,050 for a
Speedmaster Professional, from 90-day samples at last check).
✅ Logged-in old.reddit fetch, deal scoring, quoted-phrase search, PWA login —
all live and in day-to-day use.
✅ Quote support in the add-watch box itself is live in the UI (the input
placeholder/hint already describe `"phrase"`/`-exclude`/`<budget`/`=EXACT`
syntax directly, plus a toggleable "?" syntax-guide panel next to the Hunting
eyebrow). An earlier note here claiming this wasn't done was stale — don't
reintroduce it; this got wrongly re-added once already when reverting an
unrelated feature touched the same file.

## Gotchas / constraints
- **The VPS folder (`/home/ubuntu/watchexchange-tracker`) is NOT a git
  checkout** — files were copied there. Deploy by (1) backing up the folder,
  (2) `curl`-ing the *currently deployed* commit's `app.py`/`templates/index.html`
  from `raw.githubusercontent.com/.../<sha>/...` and `diff -q`'ing them against
  the live files (catches hand edits on the VPS), (3) only if identical,
  `curl` the new commit's files over them and `sudo systemctl restart
  watch-tracker`. Only `app.py` + `templates/` matter at runtime. The user
  runs this from Termius on their phone; Claude can't reach the VPS directly.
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

## Optional follow-ups (not done yet)
- Quote-typing support directly in the add-watch box's UI (parser already
  supports it; just needs the input box wired up).
- Distinguish box/papers vs. watch-only in price comps.
- Native iOS push via ntfy/Pushover alongside Discord (not pursued — Discord
  already covers it).
- Swap to authenticated PRAW if Reddit credentials are ever obtained (not
  needed — the cookie approach works).
