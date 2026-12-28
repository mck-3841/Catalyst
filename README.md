# Catalyst

Market news, analysed. Twice a day Catalyst reads 103 enabled news, research and data sources (92 RSS/Atom feeds plus 11 custom data-source handlers), has an
AI model score each new article for market impact (1–5, sectors, direction, horizon), tracks how stories
change, writes a daily briefing, and shows it all in a Streamlit dashboard on Fly.io.

- **Admin**: password + required 6-digit code. Runs scans, manages sources, invites, spending cap, backups.
- **Guests**: a personal invite for each person (Admin → Access) with two ways in: a link that signs them in, and a
  personal sign-in code like `SAM-K7PQ-3XWM` they can type on the sign-in page on any device. Revoking the invite
  stops both; **New code** replaces just the code. Read-only: guests can never trigger AI calls. Codes are stored
  as a keyed hash using `SESSION_SECRET`, so changing that secret means making new codes.

## How it runs

```
git push main ──► GitHub Actions: smoke tests ──► fly deploy (only if tests pass)

Fly machine (1x shared-cpu, 1 GB)            /data volume (persists across deploys)
  start.sh  ── checks secrets, drops root      news.db, settings.yaml, sources.yaml
   ├─ scheduler.py  scans 07:00/17:00 ET,      auth/ (invites, sessions, 2FA seed)
   │                prices hourly, backup 02:00 backups/, logs/, briefings/
   └─ streamlit app.py on :8501                news-archive/ (git clone of the archive repo)
```

## Files

| File | Purpose |
|---|---|
| `app.py`, `ui.py`, `guest_pages.py`, `admin_pages.py`, `sources_page.py` | Dashboard pages and the HTML/CSS they render (all feed/AI text is escaped). |
| `auth.py`, `auth_store.py`, `browser.py` | Sign-in, 2FA, invites, sessions, lockouts, cookies. |
| `scan.py` | One full scan: fetch → screen → AI analysis → stories → briefing → archive. |
| `fetch.py`, `apisources.py`, `netsafe.py` | Feed/article download (SSRF-guarded, size-limited, 403 User-Agent fallback) and 11 enabled custom data-source handlers (Treasury, BLS, FRED, EIA, Yale Budget Lab, Harvard JCHS, World Bank Data360, USDA ERS Food Price Outlook, JODI Oil; `sec_8k` and `nber_repec` fallback also defined). |
| `llm.py`, `budget.py` | AI prompts and the monthly/daily spending cap. |
| `screen.py`, `dedupe.py`, `stories.py`, `briefing.py` | Pre-AI filter, repeat detection, story tracking, daily briefing. |
| `tickers.py`, `quotes.py`, `sectors.py`, `taxmeta.py` | Price charts, sector ETFs, Tax tab details. |
| `predict.py` | Prediction check: sector calls, and the stock-reaction event study (abnormal returns vs SPY). |
| `econcal.py` | Economic calendar on the Today page (FRED release dates, Treasury auctions, earnings, tax dates). |
| `health.py`, `alerts.py`, `appstate.py` | Source health, email alerts (Resend/SMTP), admin settings file. |
| `archive.py`, `backup.py` | Markdown archive to GitHub; nightly snapshot backups to a private repo. |
| `manage.py` | **All hand-run maintenance** (backup, restore, 2FA reset, feed finder). |
| `config.py`, `settings.py`, `db.py`, `runas.py`, `find_feed.py`, `sources_file.py` | Plumbing. |
| `settings.yaml`, `sources.yaml` | Defaults; copied to `/data` on first boot. Edit the `/data` copies. |
| `start.sh`, `scheduler.py`, `Dockerfile`, `fly.toml` | Server start-up, schedule, image, Fly config. |
| `requirements.txt` → `requirements.lock` | Direct deps → exact pinned versions with hashes (what gets installed). |
| `tests/smoke_test.py` | Offline tests CI runs before every deploy. |

## Secrets (Fly)

Set with `fly secrets set NAME=value` (or `fly secrets import`). `fly secrets list` shows names only.

| Secret | Required | Notes |
|---|---|---|
| `ADMIN_PASSWORD` | yes | 16+ characters or the server refuses to start. |
| `SESSION_SECRET` | yes | `openssl rand -base64 32`. Signs guest "remember me" cookies. |
| `API_KEY`, `MODEL` | for AI | Without `API_KEY` the app runs in demo mode. `BASE_URL` is in `fly.toml`. |
| `GUEST_PASSWORD` | no | Shared guest password, 10+ characters (shorter is ignored). Invite links are safer. |
| `ARCHIVE_REPO`, `ARCHIVE_TOKEN` | no | `owner/news-archive` + fine-grained token (that repo only, Contents read/write). |
| `BACKUP_REPO`, `BACKUP_TOKEN` | no | `owner/catalyst-backups` + a **separate** token for that repo only. |
| `RESEND_API_KEY`, `ALERT_EMAIL` | no | Email alerts. Resend's test sender only delivers to your own Resend address. |
| `FRED_API_KEY`, `EIA_API_KEY`, `BLS_API_KEY` | no | Free data keys; those sources are skipped quietly without them. `FRED_API_KEY` also fills the calendar's data releases and Fed decisions. |
| `FINNHUB_API_KEY` | no | Free key from finnhub.io: earnings dates on the calendar (well-known companies + your watchlist). |

GitHub repo secret: `FLY_API_TOKEN` (`fly tokens create deploy`), used by the deploy workflow.

## Data-source handlers and v1.1/v1.2 updates

Catalyst ships **103 enabled sources** in `sources.yaml`: 92 RSS/Atom feeds and **11 enabled custom data-source handlers** in `apisources.py` (`apisources.HANDLERS` defines 13 total, including `sec_8k` kept off by default and `nber_repec` as the automatic NBER fallback):

- **API-keyed (optional, skipped quietly when unset):** BLS (`bls`), FRED (`fred`), EIA (`eia`).
- **Keyless government/research readers:** U.S. Treasury auctions, debt and rates (`treasury_auctions`, `treasury_debt`, `treasury_rates`), Yale Budget Lab (`budget_lab`), Harvard JCHS (`jchs`).
- **Keyless v1.2 additions:**
  - **World Bank Data360** (`worldbank_data360`): POSTs `searchv2` with `type eq 'dataset'` and emits recently updated datasets (`stale_days: 90`).
  - **USDA ERS Food Price Outlook** (`ers_fpo`): parses the monthly summary page into Retail/CPI and Farm/Wholesale PPI items.
  - **JODI Oil** (`jodi_oil`): reads annual `CRUDEOIL`/`KBD` CSV files (16 MB cap) with `If-Modified-Since` / `ETag` caching (`304 Not Modified`), `Last-Modified` timestamps, year-rollover fallback, and matched-panel MoM comparisons (`n=` reporting countries plus major reporters).

Recent runtime improvements (v1.1/v1.2):

- **403 User-Agent fallback:** `apisources.get_with_fallback()` retries blocked feeds/pages across honest and browser-profile headers and remembers working profiles per host.
- **SQLite dedup indexes:** `idx_items_link` and `idx_items_source_title_hash` speed up duplicate checks during scans.
- **Batch streamlining:** `short_article_chars` raised to `6000`, `recheck_pages()` skips already-screened-out items, `cluster_members` builds lazily only on tabs that render story cards, and article-page throttling is scoped per host.

## Today page and Prediction check

**Today** (everyone's first tab): biggest price moves, the **economic calendar** (next 14 days of CPI, jobs, PPI,
GDP, PCE, retail sales, Fed decisions, Treasury coupon auctions, earnings and tax deadlines) and **Just released**,
which links each recent release to the Catalyst item that reported it and the AI's impact score. The scan
refreshes the calendar; admins also have **Refresh calendar now**.

**Prediction check → Stock reactions** is an event study. For every symbol the AI named, the abnormal return is
the symbol's return minus SPY's over 1, 3 and 5 trading days after the article (from the last close before it;
after 4 PM Eastern counts as the next day). It shows whether higher impact scores come before bigger moves,
how often the AI's direction was right (with a t-statistic), and which sources come before the biggest moves. The
scan downloads the needed daily prices from Yahoo once a day (up to 60 symbols a day). **Sector calls** is the
older ETF-vs-SPY check.

## Deploying

Push to `main`. The workflow runs `tests/smoke_test.py`; if it passes it runs
`flyctl deploy --remote-only --ha=false` (`--ha=false` keeps **one** machine; two would both scan).
Manual deploy: `fly deploy --ha=false`. Data on `/data` is untouched by deploys.

Run the tests yourself first: `pip install --require-hashes -r requirements.lock && python tests/smoke_test.py`.

New default sources added to `sources.yaml` only reach a **fresh** volume. On the live server, add them on
Admin → Sources (or edit `/data/sources.yaml`).

## Maintenance

```bash
fly logs                                   # scans, backups, sign-in events
fly status                                 # should show ONE machine, started
fly ssh console -C "python /app/manage.py backup"
fly ssh console -C "python /app/manage.py check-token"
fly ssh console -C "python /app/manage.py restore --list"
fly ssh console -C "python /app/manage.py restore --snapshot daily/YYYY-MM-DD"   # then: fly apps restart
fly ssh console -C "python /app/manage.py reset-2fa"       # lost phone AND recovery codes
fly ssh console -C "python /app/manage.py find-feed https://example.org"
fly ssh console -C "python /app/manage.py clear-lockouts"  # end sign-in / 6-digit-code lockouts
```
`manage.py` re-runs itself as the unprivileged `app` user, so files it writes stay readable by the app.
Edit settings on the server: `fly ssh console`, then `nano /data/settings.yaml` (picked up on the next scan/refresh).

**Monthly:** check Admin → Settings (spend, last backup OK, data disk space), Admin → Source health,
Admin → Activity (unfamiliar failed sign-ins; revoke unused invites), and that `fly status` shows one machine.

**Disk space:** the database, the archive copy and backups share the `/data` volume. You get an email
alert when it is over 85% full. Grow it with `fly volumes list` then `fly volumes extend <id> -s 3`
(no downtime needed, no data lost).

**Server settings (env, in `fly.toml`, all optional):** `SCAN_TIMES` (default `07:00,17:00`),
`SCAN_TIMEOUT_MINUTES` (90: a stuck scan is stopped and you get an alert), `BACKUP_TIME` (`02:00`),
`QUOTE_REFRESH_MINUTES` (60). The dashboard loads the last 120 days (`dashboard: days:` in settings.yaml);
the Search tab covers everything.

**Renewing the GitHub tokens (yearly):** the app emails you 14 days before expiry. Make a new fine-grained
token for the same single repo, then `fly secrets set ARCHIVE_TOKEN=...` (or `BACKUP_TOKEN=...`), then
press **Back up now** on Admin → Settings to confirm.

**Restore from a backup:** backups hold the database, settings, sources, spending cap, hashed invites and the
sign-in log. They never contain secrets, sessions or the 2FA seed, so set up 2FA again after a restore.
Add `--with-config` to also restore settings/sources/cap/invites. Fly's daily volume snapshots are a
second, independent copy.

## Running locally

Needs Python 3.12 (the version the server uses).

```bash
python3 -m venv venv && ./venv/bin/pip install --require-hashes -r requirements.lock
cp .env.example .env            # optional; leave API_KEY empty for demo mode
./venv/bin/python scan.py --demo --max 10
./venv/bin/streamlit run app.py
```
Locally, with no passwords set, there is no sign-in and you are admin. Data goes in `data/`, `logs/`, `briefings/`.

## Troubleshooting

- **`STOPPING: ADMIN_PASSWORD is missing or shorter than 16 characters`**: intentional. Set a longer one.
- **Demo-mode banner**: `API_KEY` missing; check `fly secrets list`.
- **2FA code rejected**: phone clock must be automatic; each code works once. Use a recovery code, or `reset-2fa`.
  20 wrong codes in 24 hours lock code entry and email you (someone may know your password): `clear-lockouts`.
- **Everyone signed out after a restart**: set `SESSION_SECRET`.
- **Backup fails with 401/403**: token expired or doesn't cover `BACKUP_REPO`.
- **"AI analysis is paused"**: spending cap reached (Admin → Settings).
- **Two machines in `fly status`**: `fly scale count 1`.
- **"The data disk is nearly full" email**: `fly volumes extend <id> -s 3` (see Disk space above).
- **A scan was stopped after 90 minutes**: a source is very slow; check Admin → Source health.

## Updating dependencies

Edit `requirements.txt`, then regenerate the lock (hashes) and commit both:
```bash
uv pip compile requirements.txt --python-version 3.12 --python-platform x86_64-unknown-linux-gnu \
  --generate-hashes -o requirements.lock
```
