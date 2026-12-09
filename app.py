"""
Santosh Bhau — join-tracking bot service (Bot API, NOT a userbot).

Tracks joins to the Santosh Bhau Telegram channel/group for the
landing-page + dashboard setup on Hostinger (sigmahub.site/santosh/).
One service tracks exactly ONE channel (same rule as msgbhejo).

How it works
------------
* A background thread polls Telegram getUpdates (long polling, stdlib
  only) for two update types:
    - chat_join_request: the bot does NOT approve the request — a
      human admin approves it in Telegram (manual approval). The
      request alone is never counted as a join; the join is recorded
      when the chat_member transition arrives (see below). What the
      request DOES trigger: a request-time CAPI "Lead" event (see
      Meta CAPI below), so Meta learns about the request at once
      instead of waiting for a human approval.
    - chat_member: old status left/kicked -> new status member (or
      administrator/creator) counts as a join; the reverse counts as
      a leave.
* POST /track-click (called by landing.html) records a click row and
  issues a UNIQUE invite link via createChatInviteLink with
  creates_join_request=true, named after the click id. A join that
  arrives through that link is attributed to its campaign/ad. Joins
  through any other link are recorded as organic.
* GET /api/stats returns the msgbhejo-shaped payload the Santosh
  poller reads (recent_events[] with joined=true events). The poller
  posts those to the Hostinger ingest endpoint; this service never
  writes to the PHP backend itself.
* Meta CAPI: a matched join (one with a click row) fires one server
  event (default event name "Subscribe") — ONLY when META_PIXEL_ID
  and META_CAPI_TOKEN are both set. Organic joins never fire CAPI.
  A join REQUEST fires a separate server event as soon as it arrives
  (default event name "Lead"): the request's invite link is matched
  to the click that issued it, and the Lead carries that click's
  fbp/fbc plus external_id SHA-256 of "tg_<user_id>". A request via
  a shared/static link has no click to match, so its Lead carries
  only the external_id. "Subscribe" stays reserved for the actual
  join after manual approval, so requests that never become members
  never pollute Subscribe optimisation. One Lead per user per day.
  Both are EMPTY by default; nothing is sent until the agency
  account's Pixel/CAPI are configured.

Storage: local SQLite (tracker.db). Render Free plan wipes it on
redeploy — the durable join record lives in the Hostinger MySQL
sb_clicks table via the poller, not here. Same accepted caveat as
msgbhejo and the other bots.

Config — environment variables ONLY (no secrets in this file):
    BOT_TOKEN          Telegram Bot API token for @mishbab_bot.
                       Unset = poller disabled; the HTTP endpoints
                       still answer, /track-click returns the fallback
                       link and /members returns {"count": null}.
    TARGET_CHANNEL     channel/group to watch: @username or numeric
                       chat id. Resolved via getChat at startup;
                       never hardcode a guess.
    FALLBACK_INVITE_URL  invite link returned when no unique link
                       can be issued (default the Santosh link).
    WELCOME_TEXT       optional welcome DM text sent to a new
                       joiner (best effort — the user must have
                       started the bot; failures are logged, never
                       fatal). Empty = no welcome DM.
    META_PIXEL_ID      Meta Pixel / dataset ID (default "", off).
    META_CAPI_TOKEN    Meta Conversions API token (default "", off).
    META_EVENT_NAME    CAPI event name (default "Subscribe").
    META_LEAD_EVENT_NAME
                       CAPI event name for a join request (default
                       "Lead").
    CAPI_BASE_URL      Graph API base (default
                       https://graph.facebook.com/v21.0; test-only
                       override so local tests can point at a mock).
    DB_PATH            SQLite file (default tracker.db next to this
                       file).
    PORT               listen port (default 5000).

Routes:
    GET  /health      {"ok": true, ...}
    GET  /members     {"count": N} live member count (60s cache)
    POST /track-click {"invite_link": "https://t.me/+..."}
    GET  /api/stats   msgbhejo shape (see api_stats)
"""

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Flask, g, jsonify, request

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# CORS: the landing page (sigmahub.site) calls /track-click from the
# visitor's browser with a JSON POST, so the browser sends a preflight
# OPTIONS first. Without Access-Control-Allow-Origin the browser blocks
# the POST and the page falls back to the static invite link — every
# click is then unattributed (all joins show as "organic", campaign
# joins stay 0). These endpoints are public by design (/api/stats is
# read by the poller with no auth), so allowing any origin is safe.
@app.after_request
def _add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp

TZ = ZoneInfo("Asia/Kolkata")
FALLBACK_INVITE_URL = os.environ.get(
    "FALLBACK_INVITE_URL", "https://t.me/+pem1rOyBwaE2ZGM1"
).strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
TARGET_CHANNEL = os.environ.get("TARGET_CHANNEL", "").strip()
WELCOME_TEXT = os.environ.get("WELCOME_TEXT", "").strip()
META_PIXEL_ID = os.environ.get("META_PIXEL_ID", "").strip()
META_CAPI_TOKEN = os.environ.get("META_CAPI_TOKEN", "").strip()
META_EVENT_NAME = os.environ.get("META_EVENT_NAME", "Subscribe").strip()
META_LEAD_EVENT_NAME = os.environ.get("META_LEAD_EVENT_NAME", "Lead").strip()
# Test-only override for the Conversions API base URL (default is the
# real Meta Graph API). Lets local tests point the send at a mock server.
CAPI_BASE_URL = os.environ.get(
    "CAPI_BASE_URL", "https://graph.facebook.com/v21.0"
).strip()
DB_PATH = os.environ.get(
    "DB_PATH", os.path.join(os.path.dirname(__file__), "tracker.db")
)
MEMBERS_CACHE_TTL = 60  # seconds

SCHEMA = """
CREATE TABLE IF NOT EXISTS clicks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    click_id TEXT NOT NULL UNIQUE,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    campaign TEXT NOT NULL DEFAULT 'direct',
    ad TEXT NOT NULL DEFAULT 'default',
    fbp TEXT NOT NULL DEFAULT '',
    fbc TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    invite_link TEXT NOT NULL DEFAULT '',
    is_unique_link INTEGER NOT NULL DEFAULT 0,
    joined INTEGER NOT NULL DEFAULT 0,
    joined_at TEXT,
    capi_status TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS joins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    time TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    member_name TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL,
    campaign TEXT NOT NULL DEFAULT 'organic',
    ad TEXT NOT NULL DEFAULT 'direct',
    invite_link TEXT NOT NULL DEFAULT '',
    click_id TEXT,
    capi_status TEXT NOT NULL DEFAULT 'pending',
    update_id INTEGER,
    UNIQUE(user_id, day, event)
);
CREATE TABLE IF NOT EXISTS request_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    time TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    member_name TEXT NOT NULL DEFAULT '',
    campaign TEXT NOT NULL DEFAULT 'organic',
    ad TEXT NOT NULL DEFAULT 'direct',
    invite_link TEXT NOT NULL DEFAULT '',
    click_id TEXT,
    capi_status TEXT NOT NULL DEFAULT 'pending',
    update_id INTEGER,
    UNIQUE(user_id, day)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def _now():
    return datetime.now(TZ)


def _today() -> str:
    return _now().strftime("%Y-%m-%d")


def _ts() -> str:
    return _now().strftime("%Y-%m-%d %H:%M:%S")


def _time() -> str:
    return _now().strftime("%H:%M:%S")


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.executescript(SCHEMA)
        g.db.commit()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _db_conn():
    """Own short-lived connection (poller thread)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def _str(v, maxlen=100):
    return str(v or "").strip()[:maxlen]


# ---------------------------------------------------------------------------
# Telegram Bot API (stdlib only)
# ---------------------------------------------------------------------------

_TG_BASE = "https://api.telegram.org"


def _tg_api(method, params, timeout=40):
    """One Bot API call. Returns the `result` field, or None on any error.

    The request URL contains the bot token, so it is NEVER logged.
    """
    if not BOT_TOKEN:
        return None
    url = f"{_TG_BASE}/bot{BOT_TOKEN}/{method}"
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.load(resp)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        logging.warning("Telegram API %s failed: %s", method, type(exc).__name__)
        return None
    if not payload.get("ok"):
        logging.warning("Telegram API %s error: %s", method, payload.get("description"))
        return None
    return payload.get("result")


def _resolve_channel_id():
    """Resolve TARGET_CHANNEL (@username or numeric id) to a numeric chat id."""
    if not TARGET_CHANNEL:
        logging.warning("TARGET_CHANNEL is not set; poller cannot run")
        return None
    stripped = TARGET_CHANNEL.lstrip("-")
    if stripped.isdigit():
        return int(TARGET_CHANNEL)
    result = _tg_api("getChat", {"chat_id": TARGET_CHANNEL})
    if isinstance(result, dict) and "id" in result:
        return result["id"]
    logging.warning("Could not resolve channel %r via getChat", TARGET_CHANNEL)
    return None


def _member_name(user):
    parts = [user.get("first_name") or "", user.get("last_name") or ""]
    name = " ".join(p for p in parts if p).strip()
    return name or (user.get("username") or "")


# ---------------------------------------------------------------------------
# Meta Conversions API: one server event per MATCHED join
#
# Same rule as msgbhejo: CAPI fires ONLY for joins matched to a
# landing-page click row (with fbp/fbc when present); organic/direct
# joins NEVER send CAPI (capi_status='organic'). The send never
# raises and never blocks join recording: failures are logged and
# the click is marked 'failed' so the next stats read shows it.
# The access token travels in the POST body and is NEVER logged, and
# no logged message ever includes a request URL.
# ---------------------------------------------------------------------------


def _send_capi_event(click, user_id, event_name):
    """Send one CAPI server event. Returns True/False.

    click is a dict-like row with fbp/fbc/campaign/ad; an empty dict
    sends only the external_id (used for requests with no matched
    click). external_id is SHA-256 of "tg_<user_id>" (same as
    msgbhejo) — a matching/dedup aid for Meta, not a real identity:
    we hold no email or phone.
    """
    if not META_PIXEL_ID or not META_CAPI_TOKEN:
        return False
    external_id = hashlib.sha256(f"tg_{user_id}".encode("utf-8")).hexdigest()
    user_data = {"external_id": external_id}
    if click.get("fbp"):
        user_data["fbp"] = click["fbp"]
    if click.get("fbc"):
        user_data["fbc"] = click["fbc"]
    body = {
        "data": [
            {
                "event_name": event_name,
                "event_time": int(time.time()),
                "action_source": "website",
                "event_source_url": FALLBACK_INVITE_URL,
                "user_data": user_data,
            }
        ],
        "access_token": META_CAPI_TOKEN,
    }
    url = f"{CAPI_BASE_URL.rstrip('/')}/{META_PIXEL_ID}/events"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        logging.info("Conversions API: %s sent for pixel %s", event_name, META_PIXEL_ID)
        return True
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            parsed = json.loads(exc.read().decode("utf-8", "replace"))
            err = parsed.get("error") or {}
            message = str(err.get("message", ""))[:500]
            if META_CAPI_TOKEN and META_CAPI_TOKEN in message:
                message = message.replace(META_CAPI_TOKEN, "[redacted]")
            detail = (
                f" (code={err.get('code')}, "
                f"subcode={err.get('error_subcode')}, message={message})"
            )
        except Exception:
            detail = ""
        logging.warning("Conversions API send failed: HTTP %s%s", exc.code, detail)
        return False
    except Exception as exc:
        logging.warning("Conversions API send failed: %s", type(exc).__name__)
        return False


def _send_capi_join_event(click, user_id):
    """Send the CAPI event for a matched join (META_EVENT_NAME)."""
    return _send_capi_event(click, user_id, META_EVENT_NAME)


def _send_capi_lead_event(click, user_id):
    """Send the CAPI event for a join request (META_LEAD_EVENT_NAME)."""
    return _send_capi_event(click, user_id, META_LEAD_EVENT_NAME)


# ---------------------------------------------------------------------------
# Join recording (shared by both update types)
# ---------------------------------------------------------------------------


def _record_join(conn, user_id, member_name, invite_link, update_id):
    """Persist one join. Returns 'join', 'duplicate', or None on error.

    Attribution: an invite_link that matches a UNIQUE click link
    (is_unique_link=1) attributes the join to that click's campaign/ad
    and marks the click joined. Anything else is organic. One join per
    user per day (UNIQUE user_id/day/event), so a repeated update for
    the same person counts once, not twice.
    """
    ts = _ts()
    day = _today()
    when = _time()
    click = None
    if invite_link:
        row = conn.execute(
            "SELECT * FROM clicks WHERE invite_link = ? AND is_unique_link = 1 "
            "AND joined = 0 ORDER BY id DESC LIMIT 1",
            (invite_link,),
        ).fetchone()
        if row is not None:
            click = row
    campaign = click["campaign"] if click is not None else "organic"
    ad = click["ad"] if click is not None else "direct"
    capi_status = "pending" if click is not None else "organic"
    try:
        cur = conn.execute(
            "INSERT INTO joins (ts, day, time, user_id, member_name, event, "
            "campaign, ad, invite_link, click_id, capi_status, update_id) "
            "VALUES (?, ?, ?, ?, ?, 'join', ?, ?, ?, ?, ?, ?)",
            (
                ts, day, when, user_id, member_name, campaign, ad,
                invite_link or "", click["click_id"] if click else None,
                capi_status, update_id,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # Same user already recorded a join today (e.g. a repeated
        # update for the same person).
        conn.rollback()
        return "duplicate"
    if click is not None:
        conn.execute(
            "UPDATE clicks SET joined = 1, joined_at = ? WHERE click_id = ?",
            (ts, click["click_id"]),
        )
        conn.commit()
        # CAPI fires only for matched joins, once, after the join is stored.
        sent = _send_capi_join_event(dict(click), user_id)
        status = "sent" if sent else "failed"
        conn.execute(
            "UPDATE clicks SET capi_status = ? WHERE click_id = ?",
            (status, click["click_id"]),
        )
        conn.execute(
            "UPDATE joins SET capi_status = ? WHERE id = ?",
            (status, cur.lastrowid),
        )
        conn.commit()
    # Welcome DM (best effort, never fatal): the user must have started
    # the bot, otherwise Telegram refuses with 403 and we just log it.
    if WELCOME_TEXT:
        _tg_api("sendMessage", {"chat_id": user_id, "text": WELCOME_TEXT}, timeout=15)
    return "join"


def _record_leave(conn, user_id, member_name, invite_link, update_id):
    """Persist one leave. Returns 'leave', 'duplicate', or None."""
    try:
        conn.execute(
            "INSERT INTO joins (ts, day, time, user_id, member_name, event, "
            "campaign, ad, invite_link, click_id, capi_status, update_id) "
            "VALUES (?, ?, ?, ?, ?, 'leave', 'organic', 'direct', ?, NULL, "
            "'organic', ?)",
            (_ts(), _today(), _time(), user_id, member_name, invite_link or "", update_id),
        )
        conn.commit()
        return "leave"
    except sqlite3.IntegrityError:
        conn.rollback()
        return "duplicate"


def _record_request_lead(conn, user_id, member_name, invite_link, update_id):
    """Persist one join-request Lead and fire the CAPI Lead event.

    Attribution: the request's invite_link is matched to the UNIQUE
    click link that issued it (same match as a join, but without the
    joined=0 filter — a re-request after a leave still belongs to
    that click). A request via any other link is organic and its Lead
    carries only the external_id. One Lead per user per day, so a
    repeat request the same day is a duplicate, not a second event.
    Returns 'lead' or 'duplicate'. Never records a join and never
    approves anything.
    """
    ts = _ts()
    day = _today()
    when = _time()
    click = None
    if invite_link:
        row = conn.execute(
            "SELECT * FROM clicks WHERE invite_link = ? AND is_unique_link = 1 "
            "ORDER BY id DESC LIMIT 1",
            (invite_link,),
        ).fetchone()
        if row is not None:
            click = row
    campaign = click["campaign"] if click is not None else "organic"
    ad = click["ad"] if click is not None else "direct"
    try:
        cur = conn.execute(
            "INSERT INTO request_events (ts, day, time, user_id, member_name, "
            "campaign, ad, invite_link, click_id, capi_status, update_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                ts, day, when, user_id, member_name, campaign, ad,
                invite_link or "", click["click_id"] if click else None,
                update_id,
            ),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        # Same user already requested today — no second Lead.
        conn.rollback()
        return "duplicate"
    # CAPI Lead fires for every first request of the day, matched or
    # not. The send never raises and never blocks the record: a
    # failure is logged and the row is marked 'failed'.
    configured = bool(META_PIXEL_ID and META_CAPI_TOKEN)
    if not configured:
        status = "skipped"
    else:
        sent = _send_capi_lead_event(dict(click) if click is not None else {}, user_id)
        status = "sent" if sent else "failed"
    conn.execute(
        "UPDATE request_events SET capi_status = ? WHERE id = ?",
        (status, cur.lastrowid),
    )
    conn.commit()
    return "lead"


def process_chat_join_request(update, channel_id):
    """Handle one chat_join_request update.

    Manual approval: the bot does NOT approve the request and does NOT
    record a join here. A human admin approves the request in Telegram;
    the join is recorded when the chat_member transition arrives (see
    process_chat_member_update), attributed to the invite link the user
    came through. A pending request is not membership, so counting it
    would overcount joins.

    What DOES happen here: a request-time CAPI Lead (see
    _record_request_lead). Meta learns about the request at once,
    instead of waiting for a human approval, while "Subscribe" stays
    reserved for the actual join — so requests that never become
    members never pollute Subscribe optimisation.
    Returns 'lead', 'duplicate', or None (not our channel / no user).
    """
    jr = update.get("chat_join_request")
    if not isinstance(jr, dict):
        return None
    chat = jr.get("chat") or {}
    if chat.get("id") != channel_id:
        return None
    user = jr.get("from") or {}
    user_id = user.get("id")
    if user_id is None:
        return None
    invite = (jr.get("invite_link") or {}).get("invite_link")
    conn = _db_conn()
    try:
        return _record_request_lead(
            conn, user_id, _member_name(user), invite, update.get("update_id")
        )
    finally:
        conn.close()


def process_chat_member_update(update, channel_id):
    """Handle one chat_member update.

    Returns 'join', 'leave', 'duplicate', or None (not our channel /
    not a join-leave transition). Pure apart from the DB write, so it
    is easy to test with fake payloads.
    """
    cm = update.get("chat_member")
    if not isinstance(cm, dict):
        return None
    chat = cm.get("chat") or {}
    if chat.get("id") != channel_id:
        return None
    old = (cm.get("old_chat_member") or {}).get("status")
    new = (cm.get("new_chat_member") or {}).get("status")
    user = (cm.get("new_chat_member") or {}).get("user") or {}
    user_id = user.get("id")
    if user_id is None:
        return None
    invite = (cm.get("invite_link") or {}).get("invite_link")
    update_id = update.get("update_id")
    if not isinstance(update_id, int) or isinstance(update_id, bool):
        update_id = None
    conn = _db_conn()
    try:
        if new in ("member", "administrator", "creator") and old in ("left", "kicked"):
            return _record_join(
                conn, user_id, _member_name(user), invite, update_id
            )
        if new in ("left", "kicked") and old in (
            "member", "administrator", "creator", "restricted",
        ):
            return _record_leave(
                conn, user_id, _member_name(user), invite, update_id
            )
        return None
    finally:
        conn.close()


def _poll_loop():
    channel_id = None
    offset = None
    backoff = 5
    while True:
        try:
            if channel_id is None:
                channel_id = _resolve_channel_id()
                if channel_id is None:
                    time.sleep(60)
                    continue
                logging.info("Watching channel %s (chat id %s)", TARGET_CHANNEL, channel_id)
            params = {"timeout": 30, "allowed_updates": ["chat_join_request", "chat_member"]}
            if offset is not None:
                params["offset"] = offset
            updates = _tg_api("getUpdates", params, timeout=40)
            if updates is None:
                raise RuntimeError("getUpdates returned no result")
            for update in updates:
                offset = update.get("update_id", 0) + 1
                try:
                    if "chat_join_request" in update:
                        process_chat_join_request(update, channel_id)
                    elif "chat_member" in update:
                        process_chat_member_update(update, channel_id)
                except Exception:
                    logging.exception(
                        "Failed to process update %s", update.get("update_id")
                    )
            backoff = 5
        except Exception:
            logging.exception("Join poller error; retrying in %ss", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


_poller_started = False


def _maybe_start_poller():
    """Start the poller once, only when BOT_TOKEN is set. Safe to call twice."""
    global _poller_started
    if _poller_started or not BOT_TOKEN:
        return
    _poller_started = True
    thread = threading.Thread(target=_poll_loop, name="tg-poller", daemon=True)
    thread.start()
    logging.info("Join poller started for channel %s", TARGET_CHANNEL)


_maybe_start_poller()


# ---------------------------------------------------------------------------
# Member count (live, 60s cache in the meta table)
# ---------------------------------------------------------------------------


def _live_members():
    """Live member count via getChatMemberCount, cached 60s. None if unknown."""
    conn = _db_conn()
    try:
        row = conn.execute(
            "SELECT value, updated_at FROM meta WHERE key = 'members_now'"
        ).fetchone()
        if row is not None:
            try:
                updated = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                if _now() - updated < timedelta(seconds=MEMBERS_CACHE_TTL):
                    return int(row["value"])
            except (ValueError, TypeError):
                pass
        result = _tg_api("getChatMemberCount", {"chat_id": TARGET_CHANNEL}, timeout=15)
        if isinstance(result, int):
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('members_now', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (str(result), _ts()),
            )
            conn.commit()
            return result
        if row is not None:
            try:
                return int(row["value"])
            except (ValueError, TypeError):
                return None
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.route("/health")
def health():
    return jsonify(
        {
            "ok": True,
            "channel": TARGET_CHANNEL or None,
            "poller": "running" if _poller_started else "disabled",
        }
    )


@app.route("/members")
def members():
    return jsonify({"count": _live_members()})


@app.route("/track-click", methods=["POST"])
def track_click():
    """Record one join-button click and issue a unique invite link.

    Request JSON (what landing.html sends): {"utm_campaign": "...",
    "utm_content": "...", "fbp": "...", "fbc": "..."}.
    Response: {"invite_link": "https://t.me/+..."} — the unique
    request-to-join link when the bot could create one, else the
    fallback invite link. Always 200 with a usable link so zero ad
    clicks are lost (the landing page falls back to the main invite
    link on any failure anyway).
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        body = {}
    campaign = _str(body.get("utm_campaign") or "direct")
    ad = _str(body.get("utm_content") or "default")
    fbp = _str(body.get("fbp") or "", 120)
    fbc = _str(body.get("fbc") or "", 200)
    click_id = "sb_" + secrets.token_hex(6)
    invite_link = FALLBACK_INVITE_URL
    is_unique = 0
    # Unique invite link: named after the click id so a join through it
    # attributes back to this click's campaign/ad.
    created = _tg_api(
        "createChatInviteLink",
        {
            "chat_id": TARGET_CHANNEL,
            "name": click_id,
            "creates_join_request": True,
        },
        timeout=15,
    )
    if isinstance(created, dict) and created.get("invite_link"):
        invite_link = created["invite_link"]
        is_unique = 1
    else:
        logging.warning(
            "createChatInviteLink failed (bot may not be admin); "
            "returning fallback invite link for click %s",
            click_id,
        )
    db = get_db()
    db.execute(
        "INSERT INTO clicks (click_id, ts, day, campaign, ad, fbp, fbc, "
        "ip, user_agent, invite_link, is_unique_link) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            click_id,
            _ts(),
            _today(),
            campaign,
            ad,
            fbp,
            fbc,
            request.headers.get("X-Forwarded-For", request.remote_addr or "")[:100],
            (request.headers.get("User-Agent") or "")[:300],
            invite_link,
            is_unique,
        ),
    )
    db.commit()
    return jsonify({"invite_link": invite_link})


@app.route("/api/stats")
def api_stats():
    """msgbhejo-shaped stats — the payload the Santosh poller reads.

    {
      "live_members": int|null,
      "total_clicks": int, "total_joins": int,
      "today_clicks": int, "today_joins": int,
      "capi_sent": int, "lead_sent": int, "today_leads": int,
      "by_campaign": [{"campaign": str, "clicks": int, "joins": int}],
      "recent_events": [{"time": "HH:MM:SS", "joined": bool,
                         "member_name": str, "campaign": str,
                         "ad": str, "capi_status": str}]  // latest 50
    }
    lead_sent counts CAPI Lead events sent for join requests;
    today_leads counts request events recorded today. Neither counts
    as a join: recent_events[] still holds joins/leaves only.
    The poller reads recent_events[] and takes joined=true events
    (member_name, time, campaign, ad, capi_status). It exposes NO
    telegram_user_id and NO click_id.
    """
    db = get_db()
    today = _today()
    total_clicks = db.execute("SELECT COUNT(*) c FROM clicks").fetchone()["c"]
    total_joins = db.execute(
        "SELECT COUNT(*) c FROM joins WHERE event = 'join'"
    ).fetchone()["c"]
    today_clicks = db.execute(
        "SELECT COUNT(*) c FROM clicks WHERE day = ?", (today,)
    ).fetchone()["c"]
    today_joins = db.execute(
        "SELECT COUNT(*) c FROM joins WHERE event = 'join' AND day = ?",
        (today,),
    ).fetchone()["c"]
    capi_sent = db.execute(
        "SELECT COUNT(*) c FROM clicks WHERE capi_status = 'sent'"
    ).fetchone()["c"]
    lead_sent = db.execute(
        "SELECT COUNT(*) c FROM request_events WHERE capi_status = 'sent'"
    ).fetchone()["c"]
    today_leads = db.execute(
        "SELECT COUNT(*) c FROM request_events WHERE day = ?", (today,)
    ).fetchone()["c"]
    by_campaign = []
    camp = {}
    for row in db.execute(
        "SELECT campaign, COUNT(*) c FROM clicks GROUP BY campaign"
    ):
        camp.setdefault(row["campaign"], {"campaign": row["campaign"], "clicks": 0, "joins": 0})
        camp[row["campaign"]]["clicks"] = row["c"]
    for row in db.execute(
        "SELECT campaign, COUNT(*) c FROM joins WHERE event = 'join' GROUP BY campaign"
    ):
        camp.setdefault(row["campaign"], {"campaign": row["campaign"], "clicks": 0, "joins": 0})
        camp[row["campaign"]]["joins"] = row["c"]
    by_campaign = sorted(
        camp.values(), key=lambda r: (-r["joins"], -r["clicks"], r["campaign"])
    )
    recent_events = []
    for row in db.execute(
        "SELECT time, event, member_name, campaign, ad, capi_status "
        "FROM joins ORDER BY id DESC LIMIT 50"
    ):
        recent_events.append(
            {
                "time": row["time"],
                "joined": row["event"] == "join",
                "member_name": row["member_name"],
                "campaign": row["campaign"],
                "ad": row["ad"],
                "capi_status": row["capi_status"],
            }
        )
    return jsonify(
        {
            "live_members": _live_members(),
            "total_clicks": total_clicks,
            "total_joins": total_joins,
            "today_clicks": today_clicks,
            "today_joins": today_joins,
            "capi_sent": capi_sent,
            "lead_sent": lead_sent,
            "today_leads": today_leads,
            "by_campaign": by_campaign,
            "recent_events": recent_events,
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
