# Santosh Bhau — join-tracking bot service

Bot API tracker for @mishbab_bot. One service tracks exactly ONE
channel (the Santosh Bhau channel/group). It is the Santosh-side
equivalent of msgbhejo — same `/api/stats` shape, same poller
contract — but a plain Bot API bot, not a Telethon userbot.

## What it does

- Polls Telegram `getUpdates` in a background thread:
  - `chat_join_request` → approves the request (needs
    `can_invite_users`). The request itself does not record a join.
  - `chat_member` → left/kicked → member counts as a join; the
    reverse counts as a leave.
- `POST /track-click` records a click and issues a UNIQUE invite
  link (`createChatInviteLink`, `creates_join_request=true`) named
  after the click id. Joins through that link are attributed to its
  campaign/ad; everything else is organic.
- `GET /api/stats` returns the msgbhejo shape the Santosh poller
  reads (`recent_events[]` with `joined=true` events). The poller
  posts those to the Hostinger ingest endpoint
  (`https://sigmahub.site/santosh/ingest-joins.php`); this service
  never writes to the PHP backend itself.
- Meta CAPI: a confirmed, matched join queues one server event (default
  `Subscribe`) — only when `META_PIXEL_ID` and `META_CAPI_TOKEN`
  are both set. Both are empty by default. Organic joins never
  fire CAPI.

## Routes

| Route | Method | Response |
|---|---|---|
| `/health` | GET | `{"ok": true, ...}` |
| `/members` | GET | `{"count": N}` live member count (60s cache) |
| `/track-click` | POST | `{"invite_link": "https://t.me/+..."}` |
| `/api/stats` | GET | msgbhejo shape (see `app.py`) |

## Config (env vars only — never hardcode a token)

`BOT_TOKEN`, `TARGET_CHANNEL`, `FALLBACK_INVITE_URL`,
`WELCOME_TEXT` (optional), `META_PIXEL_ID` (default ""),
`META_CAPI_TOKEN` (default ""), `META_EVENT_NAME` (default
`Subscribe`), `CAPI_BASE_URL`, `DB_PATH`, `PORT`.

## Local test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python test_local.py   # full suite, no real token needed
```

## Deploy

See `DEPLOY.md` — Render web service `santosh-bhau-tracker`,
repo `mishbahgamingofficial-ui/santosh-bhau-tracker`, Python 3,
Free plan. SQLite wipes on redeploy (free-plan caveat, same as
msgbhejo); the durable join record lives in Hostinger MySQL via
the poller.

## Production rollout

Subscribe is queued only on a confirmed Telegram membership transition for a matched unique click. Approval can retain the invite match for ten minutes if the later membership update omits it. The queue marks a delivery sent only after Meta acknowledges one event and reuses the same event ID and timestamp on retry. The SQLite schema changes are additive and do not queue historical joins.

Use one Telegram polling worker. For Hostinger MySQL, set `TRACKER_MYSQL_HOST`, `TRACKER_MYSQL_USER`, `TRACKER_MYSQL_PASSWORD`, and `TRACKER_MYSQL_DATABASE` in Render. Optionally set `TRACKER_MYSQL_PORT` (defaults to 3306) and `TRACKER_MYSQL_CA` (path to a CA certificate trusted for the database host). The connection verifies the server certificate and hostname. The tracker creates five `santosh_tracker_*` tables without altering the Hostinger dashboard tables. Verify the connection and schema in staging before changing the live service. Existing Hostinger history stays in its current tables. If continuity for unresolved Render clicks is needed, export that SQLite state before any redeploy. Keep the same Meta dataset as the landing page and configure the token through the host's secret settings. Use distinct credentials for the Hostinger ingest endpoint and the tracker join feed.

For exact Hostinger attribution, record the returned unique `click_id` with the website tap before navigation, using a request that survives navigation. Use `GET /api/join-feed?after=<cursor>` from the server-side poller with a bearer secret supplied through `JOIN_FEED_TOKEN`. The feed returns ordered confirmed joins and `next_cursor`. Start the new cursor at the verified cutover boundary so existing Hostinger history is preserved. Map each row's stable update identifier and click ID into Hostinger ingestion and advance the cursor only after the corresponding write succeeds. The feed's CAPI status is a snapshot and may still be pending when the join is first ingested.

Verify approval, membership, exact attribution, and retry behavior in staging with mocked Telegram and Meta services. For production observation, check a naturally occurring confirmed join across tracker logs, Hostinger, and Events Manager.
