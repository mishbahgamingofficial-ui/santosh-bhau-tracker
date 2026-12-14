# Santosh Bhau — join-tracking bot service

Bot API tracker for @mishbab_bot. One service tracks exactly ONE
channel (the Santosh Bhau channel/group). It is the Santosh-side
equivalent of msgbhejo — same `/api/stats` shape, same poller
contract — but a plain Bot API bot, not a Telethon userbot.

## What it does

- Polls Telegram `getUpdates` in a background thread:
  - `chat_join_request` → left pending for MANUAL approval by a
    human admin in Telegram; the bot never approves and never counts
    a request on its own.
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
- Meta CAPI: a matched join fires one server event (default
  `Subscribe`) — only when `META_PIXEL_ID` and `META_CAPI_TOKEN`
  are both set. Both are empty by default. Organic joins never
  fire CAPI. A join request fires a separate server event the
  moment it arrives (default `Lead`, via `META_LEAD_EVENT_NAME`):
  the request's invite link is matched to the click that issued
  it, and the Lead carries that click's fbp/fbc; a request via a
  shared/static link is counted in request statistics without CAPI.
  One Lead per user per day. A paid join must include the same invite
  and Telegram member as the stored request.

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
`Subscribe`), `META_LEAD_EVENT_NAME` (default `Lead`),
`CAPI_BASE_URL`, `DB_PATH`, `PORT`.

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
