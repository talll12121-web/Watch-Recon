# WatchExchange Tracker — web app

An always-on tracker with a live control panel, installable to your phone's
home screen as a PWA. Reads r/WatchExchange through a **logged-in old.reddit
fetch** (Reddit killed public RSS on 2026-11-13), matches the watches you're
hunting and the users you follow, flags listings priced well under recent
asking prices for that model, and sends a **Discord** notification — which
lands on your phone through the Discord app. Add and remove watches from the
UI and the next poll picks them up immediately.

```
┌────────────┐  logged-in fetch  ┌─────────────┐   webhook    ┌─────────┐
│ old.reddit │ ────────────────▶ │  this app   │ ───────────▶ │ Discord │ ─▶ 📱
│ (your acct)│   (Playwright)    │ (VPS/host)  │              │ channel │
└────────────┘                   └──────┬──────┘              └─────────┘
                                         │ price history
                                         ▼
                                  Arctic Shift archive
                                         ▲
                                   you open the PWA
                                   to manage watches
```

## What you need

1. A **Discord webhook URL** — in your server: Channel → *Edit Channel* →
   *Integrations* → *Webhooks* → *New Webhook* → *Copy Webhook URL*.
2. A **Reddit session cookie** — log into reddit.com in a normal browser, copy
   the `reddit_session` cookie's value, and save it (just the raw value, no
   quotes) to a local file (`REDDIT_COOKIE_FILE`, default `.reddit_cookie` next
   to `app.py`). This is a live session token, not a long-lived secret — it
   **will expire** periodically; the app posts a Discord warning when it does,
   so you can log in again and refresh the file.
3. An always-on place to run it (below). Your phone only **receives** alerts
   via the Discord app and manages watches via the installed PWA — it doesn't
   host anything.

## Run it locally first (optional sanity check)

```
pip install -r requirements.txt
python -m playwright install chromium     # one-time, downloads the headless browser
cp .env.example .env                      # paste your webhook; set APP_PASSWORD
echo "<your reddit_session cookie value>" > .reddit_cookie
python app.py                             # open http://localhost:8000
```

Log in with any username + your `APP_PASSWORD`, click **Send test alert** — a
message should hit your Discord channel. Then add a watch and you're live.

## How it's actually deployed (production)

Runs 24/7 as a **systemd service on a VPS** — not Railway/Render (an earlier
Railway deployment was deleted; see `CLAUDE.md` for the history).

1. Clone the repo onto the VPS, create a venv, `pip install -r requirements.txt`,
   `python -m playwright install chromium`.
2. Set up `.env` and `.reddit_cookie` as above.
3. Install `watch-tracker.service` (already configured for this repo's layout —
   adjust `WorkingDirectory`/`User` if yours differs) and start it:
   ```
   sudo cp watch-tracker.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now watch-tracker
   ```
   It binds to `127.0.0.1:8000` only (`gunicorn.conf.py` sets `workers=1` — important,
   since multiple workers means multiple background pollers and duplicate alerts).
4. Reach the dashboard over **Tailscale** (e.g. `tailscale serve :8443`) rather
   than exposing it publicly. Discord alerts reach your phone with no Tailscale
   needed — only the dashboard requires it.

## Alternative: deploy to a cloud container platform

`Procfile` and `Dockerfile` are kept working for this, but are **not** what
production actually runs on, and a Reddit cookie-based login doesn't suit an
ephemeral container as well as a VPS you control:

### Railway
1. Push this folder to a GitHub repo. New Project → Deploy from repo (auto-detects `Procfile`).
2. Set `DISCORD_WEBHOOK_URL`, `APP_PASSWORD`, and `REDDIT_COOKIE_FILE` pointing at
   a path on a mounted **Volume** at `/data` (so the cookie and `DB_PATH=/data/tracker.db`
   survive redeploys) — you'll need to upload the cookie file there after each
   fresh volume.
3. Open the generated URL and log in.

### Render
1. New → **Web Service** → connect the repo.
2. Build: `pip install -r requirements.txt && python -m playwright install chromium --with-deps`
   Start: `gunicorn -c gunicorn.conf.py app:app`
3. Same environment variables, with a **Disk** at `/data`.

Either way: keep it to **one worker** — `gunicorn.conf.py` already sets this —
so only one background poller runs.

## Add it to your phone

- **Get the alerts:** install **Discord** on your iPhone, open the channel, and
  turn on notifications for it. Every match buzzes your phone.
- **Manage watches on the go:** open the app's URL in Safari and *Add to Home
  Screen* — it installs as a real PWA (own icon, login persists) for
  adding/removing watches and checking price charts.

## Using it

- **Hunting:** type a model or ref like `submariner 16610` (all words must
  appear). Exclude terms with a minus: `submariner -date`. Wrap words in
  `"quotes"` for an exact phrase (`-"pvd coated"` to exclude a phrase). Add a
  cap like `<9k` or `<$3,000` to ignore listings priced above it. Only
  `WTS`/`WTT` posts count toward a watch match (configurable via
  `WATCH_REQUIRE_TAGS`).
- **Following:** add a username to get *every* post they make in the subreddit,
  regardless of tag.
- **Deals:** for models you've configured as price-check targets, each new
  sell listing is compared to the trailing 90-day median asking price for that
  exact model (backfilled from the Arctic Shift archive); listings significantly
  under median get a 🔥 deal alert and show up on that watch's price-history
  chart.
- **Active scanner:** a separate "Active scanner" section hunts one or more
  specific watches (brand/model/ref, same syntax as Hunting) across **eBay,
  Chrono24 and WatchUSeek** — sites with no feed of their own — every few
  hours (6h by default). Use the ▶ button on a scan chip to check it
  immediately instead of waiting. These sites run real anti-bot defenses
  (Cloudflare, proof-of-work challenges, WAF blocks), so results can be
  inconsistent or a source can go quiet for a while — that's expected, and
  you'll get a Discord warning if one looks persistently blocked.
- Changes are live — no restart.

## Notes

- The Reddit cookie will eventually expire — that's expected, not a bug. Log in
  again and replace the cookie file when the Discord warning shows up.
- Protect the UI with `APP_PASSWORD` whenever it's reachable off localhost; put
  the dashboard behind Tailscale rather than the open internet.
- The webhook and the Reddit cookie live only on the server — never exposed to
  the browser.
- Deal "typical prices" are asking prices, not sold prices, so they run a bit
  high; box/papers vs. watch-only isn't distinguished yet.
