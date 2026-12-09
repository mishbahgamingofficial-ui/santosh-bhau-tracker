# Santosh Bhau tracker — deploy guide

Tracker-only service for the Santosh Bhau landing-page setup. The
landing page + dashboard backend stay PHP/MySQL on Hostinger at
**https://sigmahub.site/santosh/** — this service only tracks joins
and exposes them to the poller. It does NOT serve the landing page
and does NOT write to the PHP backend.

## 0. What this service is (and is not)

| | This service | PHP backend (Hostinger) |
|---|---|---|
| Host | Render `santosh-bhau-tracker` (new) | https://sigmahub.site/santosh/ |
| Job | Track channel joins, issue unique invite links, fire CAPI | Landing page, beacons, stats, dashboard, ingest |
| Data | Local SQLite (wipes on redeploy — accepted caveat) | MySQL `sb_visits` / `sb_clicks` / `sb_meta` (durable) |
| Feed | Poller reads `/api/stats` → posts to ingest | Ingest: https://sigmahub.site/santosh/ingest-joins.php |

**Do NOT touch the live HASRH setup** — sigmahub.site root files,
the msgbhejo Render service, the `hasrh-vip-joins-poller` cron and
the `hb_` tables keep running untouched.

## 1. Before you deploy — checklist

- [ ] GitHub repo created: **mishbahgamingofficial-ui/santosh-bhau-tracker**
      (private, branch main — push `app.py`, `requirements.txt`,
      `Procfile`, `render.yaml`, `README.md`, `DEPLOY.md`,
      `test_local.py`, `.gitignore`; never commit `tracker.db` or `.venv/`).
- [ ] Bot **@mishbab_bot** made admin of the Santosh Bhau channel/group
      with **can_invite_users** permission (needed to create unique
      invite links). Join requests are approved MANUALLY by a human
      admin in Telegram — the bot never auto-approves. Without
      can_invite_users, `/track-click` returns the fallback link.
- [ ] `TARGET_CHANNEL` known: the channel's @username or numeric chat
      id (e.g. `-100…`). The service resolves it via `getChat` at
      startup — do not guess it.
- [ ] Bot token for @mishbab_bot ready — set it in Render, NEVER in
      chat, git, or any file.
- [ ] `META_PIXEL_ID` / `META_CAPI_TOKEN` stay EMPTY for now (same rule
      as the landing page: plug in the agency account's BM dataset
      later; no code change needed then).

## 2. Create the Render service

Render account **mishbahgamingofficial@gmail.com** (same account as
msgbhejo) → New → Web Service → build from repo
`mishbahgamingofficial-ui/santosh-bhau-tracker`, branch `main`.

- Runtime: **Python 3**
- Plan: **Free** (Oregon, same as the other bots)
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT`
  (workers MUST stay 1 — two workers would run two getUpdates
  pollers and split updates between them.)
- Service name suggestion: **santosh-bhau-tracker**
- Resulting URL: `https://santosh-bhau-tracker.onrender.com`

## 3. Environment variables (Render → Environment)

| Variable | Value |
|---|---|
| `BOT_TOKEN` | @mishbab_bot token (secret — set in Render only) |
| `TARGET_CHANNEL` | Santosh Bhau channel @username or numeric chat id |
| `FALLBACK_INVITE_URL` | https://t.me/+IYS6w4NAblNmYTM1 |
| `WELCOME_TEXT` | (optional) welcome DM text; empty = no welcome DM |
| `META_PIXEL_ID` | leave EMPTY for now |
| `META_CAPI_TOKEN` | leave EMPTY for now |
| `META_EVENT_NAME` | `Subscribe` |

Do NOT copy any env var from the live msgbhejo service. Do NOT set
`USER_SESSION_STRING` / `API_ID` / `API_HASH` — those belong to the
Telethon userbot, not this Bot API service.

## 4. Verify the service is live

```bash
# 1. Health — expect {"ok": true, "channel": "<your TARGET_CHANNEL>", "poller": "running"}
curl -s https://santosh-bhau-tracker.onrender.com/health
# 2. Members — expect {"count": N} (null until the bot can read the channel)
curl -s https://santosh-bhau-tracker.onrender.com/members
# 3. Track-click — expect {"invite_link": "https://t.me/+..."} (a UNIQUE link)
curl -s -X POST https://santosh-bhau-tracker.onrender.com/track-click \
  -H 'Content-Type: application/json' \
  -d '{"utm_campaign":"deploy-test","utm_content":"test-ad","fbp":"fb.1.x","fbc":"fb.1.y"}'
# 4. Stats — expect the msgbhejo shape (live_members, total_clicks,
#    total_joins, today_clicks, today_joins, capi_sent, by_campaign,
#    recent_events); the deploy-test click shows in total_clicks.
curl -s https://santosh-bhau-tracker.onrender.com/api/stats
```

If `/health` shows `"poller": "disabled"`, `BOT_TOKEN` is missing.
If `/track-click` returns the fallback link instead of a unique one,
the bot is not admin of the channel (or lacks can_invite_users).

## 5. Wire the landing page (Hostinger config.php)

In the server `config.php` at **https://sigmahub.site/santosh/**
(set the two bot URLs — the landing page reads them through
`config.js.php` as `window.SB_CONFIG`):

```php
'members_api_url' => 'https://santosh-bhau-tracker.onrender.com/members',
'track_click_url' => 'https://santosh-bhau-tracker.onrender.com/track-click',
```

Until these are set, the page shows "Active Community" and the join
button goes straight to the invite link — visits/taps still work.

## 6. Join poller (dashboard feed)

The poller (`~/workspace/santosh-bhau-dashboard/backend/poller.py`)
reads this service's `/api/stats` and posts new `joined=true`
events to the Hostinger ingest endpoint:

- `TRACKER_STATS_URL` = `https://santosh-bhau-tracker.onrender.com/api/stats`
- `INGEST_URL` = `https://sigmahub.site/santosh/ingest-joins.php`
- `INGEST_SECRET` = the SAME value as `config.php` `ingest_secret`
  on the server (never in chat, never in git).
- Both URLs are REQUIRED — the poller has no defaults and exits
  with an error rather than guessing (a wrong default would silently
  mix Santosh joins into the HASRH tables).

Test manually first (with `backend/poller.env` loaded):
`python3 backend/poller.py` — expect `fetched=… posted=… failed=0`.
Then create the 10-minute cron (same pattern as
`hasrh-vip-joins-poller`). The poller stays in the plan — tracker
and stats live in different services, so the poller is still the
bridge between them.

## 7. End-to-end check (after wiring)

1. Open the landing page with a test campaign:
   `https://sigmahub.site/santosh/landing.html?utm_campaign=deploy-test&utm_source=instagram`
2. Tap the join button — the click should hit `/track-click` and
   redirect to a UNIQUE `https://t.me/+…` link (not the fallback).
3. Join the channel through that link (approve the request MANUALLY
   in Telegram — the bot no longer auto-approves).
4. Within ~1 minute, `GET /api/stats` should show
   `total_joins: 1`, `today_joins: 1`, `by_campaign` with
   `deploy-test`, and `recent_events[0]` with your name and
   `campaign: "deploy-test"`.
5. Within 10 minutes the poller posts it to ingest; the dashboard
   at `https://sigmahub.site/santosh/dashboard-v2.html` should show
   the join (join_rate shows `--` while visits are 0 — that is the
   rate guard working, not a bug).

## 8. If something breaks

- `/health` shows `"poller": "disabled"` → `BOT_TOKEN` missing in
  Render env vars (or the last deploy failed to pick it up).
- `/track-click` returns the fallback link → bot is not admin of
  the channel, or lacks `can_invite_users`. Fix in Telegram:
  channel → Administrators → add @mishbab_bot → enable
  "Invite Users via Link".
- Joins not appearing in `/api/stats` → the bot is not admin, or
  `TARGET_CHANNEL` is wrong (check the Render logs for
  "Could not resolve channel" / "Watching channel … (chat id …)").
- `live_members` is null → same admin problem, or the bot was
  removed from the channel.
- `capi_sent` stays 0 → `META_PIXEL_ID` / `META_CAPI_TOKEN` are
  empty (expected until the agency account's Pixel is configured).
- Counts reset to 0 after a redeploy → expected on the Free plan
  (SQLite wipes). The dashboard is safe — joins live in Hostinger
  MySQL. Do NOT "fix" this by restoring a backup into the tracker;
  the poller dedupes by event_key.
- Never edit the HASRH files or the live msgbhejo service to fix
  this setup — the two setups share nothing except the MySQL
  database (and even there, `sb_` vs `hb_` prefixes keep them apart).

## 9. Security notes

- `BOT_TOKEN`, `META_CAPI_TOKEN` and the ingest secret live ONLY
  in Render env vars / server `config.php` / `poller.env`. Never
  commit them, never paste them in chat, never put them in JS.
- `/api/stats` is public read-only by design (same as msgbhejo):
  it exposes no telegram_user_id and no click_id, only member
  names + campaign/ad. Member names in logs are never printed by
  the poller.
- If the bot token ever needs rotating, change it in Render only —
  nowhere else.
