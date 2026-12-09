"""
Santosh Bhau — join-tracking bot service (Bot API, NOT a userbot).

Tracks joins to the Santosh Bhau Telegram channel/group for the
landing-page + dashboard setup on Hostinger (sigmahub.site/santosh/).
One service tracks exactly ONE channel (same rule as msgbhejo).

How it works
------------
* A background thread polls Telegram getUpdates (long polling, stdlib
  only) for two update types:
    - chat_join_request: the bot approves the request (best effort,
      needs can_invite_users) and records the join. A request that
      could NOT be approved is NOT counted — a pending request is not
      membership, so counting it would overcount joins.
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
import re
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
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capi_outbox (
    join_id INTEGER PRIMARY KEY,
    click_id TEXT NOT NULL UNIQUE,
    event_time INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS approved_clicks (
    user_id INTEGER PRIMARY KEY,
    invite_link TEXT NOT NULL,
    approved_at INTEGER NOT NULL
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


_TABLES = ("clicks", "joins", "meta", "capi_outbox", "approved_clicks")
_TABLE_PATTERN = re.compile(r"\b(FROM|JOIN|INTO|UPDATE) (" + "|".join(_TABLES) + r")\b")
_mysql_initialized = False
_mysql_init_lock = threading.Lock()


def _mysql_statement(sql):
    sql = _TABLE_PATTERN.sub(lambda m: m[1] + " santosh_tracker_" + m[2], sql)
    sql = sql.replace("WHERE key =", "WHERE `key` =").replace("meta (key,", "meta (`key`,")
    sql = sql.replace(
        "ON CONFLICT(user_id) DO UPDATE SET invite_link = excluded.invite_link, "
        "approved_at = excluded.approved_at",
        "ON DUPLICATE KEY UPDATE invite_link = VALUES(invite_link), approved_at = VALUES(approved_at)",
    ).replace(
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        "ON DUPLICATE KEY UPDATE value = VALUES(value), updated_at = VALUES(updated_at)",
    )
    if "is_unique_link = 1" in sql and "ORDER BY id DESC LIMIT 1" in sql:
        sql += " FOR UPDATE"
    return sql.replace("?", "%s")


class _MysqlStore:
    def __init__(self, connection, driver):
        self.connection = connection
        self.driver = driver

    def execute(self, sql, args=()):
        if sql == "BEGIN IMMEDIATE":
            self.connection.begin()
            return
        with self.connection.cursor() as cursor:
            try:
                cursor.execute(_mysql_statement(sql), args)
            except self.driver.err.IntegrityError as exc:
                if exc.args[0] != 1062:
                    raise
                raise sqlite3.IntegrityError("duplicate tracker row") from exc
            rows = cursor.fetchall() if cursor.description else ()
            return _QueryResult(rows, cursor.lastrowid, cursor.rowcount)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


class _QueryResult:
    def __init__(self, rows, lastrowid, rowcount):
        self.rows = rows
        self.lastrowid = lastrowid
        self.rowcount = rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


def get_db():
    if "db" not in g:
        g.db = _db_conn()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _db_conn():
    global _mysql_initialized
    if os.environ.get("TRACKER_MYSQL_HOST"):
        import pymysql

        conn = pymysql.connect(
            host=os.environ["TRACKER_MYSQL_HOST"],
            port=int(os.environ.get("TRACKER_MYSQL_PORT", "3306")),
            user=os.environ["TRACKER_MYSQL_USER"],
            password=os.environ["TRACKER_MYSQL_PASSWORD"],
            database=os.environ["TRACKER_MYSQL_DATABASE"],
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=5,
            read_timeout=10,
            write_timeout=10,
            ssl_ca=os.environ.get("TRACKER_MYSQL_CA") or None,
            ssl_verify_cert=True,
            ssl_verify_identity=True,
            autocommit=True,
        )
        try:
            with _mysql_init_lock:
                if not _mysql_initialized:
                    schema_path = os.path.join(os.path.dirname(__file__), "mysql-schema.sql")
                    with open(schema_path, encoding="utf-8") as schema, conn.cursor() as cursor:
                        for statement in schema.read().split(";"):
                            if statement.strip():
                                cursor.execute(statement)
                    _mysql_initialized = True
        except Exception:
            conn.close()
            raise
        return _MysqlStore(conn, pymysql)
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


def _send_capi_join_event(click, user_id, event_time, event_id):
    """Send one CAPI server event for a matched join. Returns True/False.

    click is a dict-like row with fbp/fbc/campaign/ad. external_id is
    SHA-256 of "tg_<user_id>" (same as msgbhejo) — a matching/dedup
    aid for Meta, not a real identity: we hold no email or phone.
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
                "event_name": META_EVENT_NAME,
                "event_time": event_time,
                "event_id": event_id,
                "action_source": "website",
                "event_source_url": "https://sigmahub.site/santosh/landing.html",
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
            result = json.load(resp)
        if result.get("events_received") != 1:
            logging.warning("Conversions API did not acknowledge event %s", event_id)
            return False
        logging.info("Conversions API accepted %s event %s", META_EVENT_NAME, event_id)
        return True
    except urllib.error.HTTPError as exc:
        logging.warning("Conversions API send failed: HTTP %s for %s", exc.code, event_id)
        return False
    except Exception as exc:
        logging.warning("Conversions API send failed: %s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# Join recording (shared by both update types)
# ---------------------------------------------------------------------------


def _record_join(conn, user_id, member_name, invite_link, update_id):
    """Persist one join. Returns 'join', 'duplicate', or None on error.

    Attribution: an invite_link that matches a UNIQUE click link
    (is_unique_link=1) attributes the join to that click's campaign/ad
    and marks the click joined. Anything else is organic. One join per
    user per day (UNIQUE user_id/day/event) so a join-request approval
    followed by the chat_member transition counts once, not twice.
    """
    ts = _ts()
    day = _today()
    when = _time()
    conn.execute("BEGIN IMMEDIATE")
    if update_id is not None and conn.execute(
        "SELECT 1 FROM joins WHERE update_id = ? AND event = 'join'", (update_id,)
    ).fetchone():
        conn.rollback()
        return "duplicate"
    if not invite_link:
        approval = conn.execute(
            "SELECT invite_link FROM approved_clicks WHERE user_id = ? AND approved_at >= ?",
            (user_id, int(time.time()) - 600),
        ).fetchone()
        if approval:
            invite_link = approval["invite_link"]
    conn.execute("DELETE FROM approved_clicks WHERE user_id = ?", (user_id,))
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
    except sqlite3.IntegrityError:
        # Same user already recorded a join today (e.g. the join-request
        # approval and the chat_member transition for the same person).
        conn.rollback()
        return "duplicate"
    if click is not None:
        conn.execute(
            "UPDATE clicks SET joined = 1, joined_at = ? WHERE click_id = ?",
            (ts, click["click_id"]),
        )
        conn.execute(
            "INSERT INTO capi_outbox(join_id, click_id, event_time) VALUES (?, ?, ?)",
            (cur.lastrowid, click["click_id"], int(time.time())),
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


def _deliver_pending_conversions():
    if not META_PIXEL_ID or not META_CAPI_TOKEN:
        return
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT o.*, j.user_id, c.fbp, c.fbc FROM capi_outbox o "
            "JOIN joins j ON j.id = o.join_id JOIN clicks c ON c.click_id = o.click_id "
            "WHERE o.next_attempt <= ? ORDER BY o.join_id LIMIT 10",
            (int(time.time()),),
        ).fetchall()
        for row in rows:
            now = int(time.time())
            # Reserve the row before making an external call. A process that
            # exits mid-send releases the reservation when the lease expires.
            lease_until = now + 120
            claim = conn.execute(
                "UPDATE capi_outbox SET next_attempt = ? WHERE join_id = ? AND next_attempt <= ?",
                (lease_until, row["join_id"], now),
            )
            conn.commit()
            if claim.rowcount != 1:
                continue
            expired = now - row["event_time"] >= 24 * 60 * 60
            sent = not expired and _send_capi_join_event(
                dict(row), row["user_id"], row["event_time"], "santosh_" + row["click_id"],
            )
            if sent or expired:
                status = "sent" if sent else "failed"
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE clicks SET capi_status = ? WHERE click_id = ?", (status, row["click_id"]))
                conn.execute("UPDATE joins SET capi_status = ? WHERE id = ?", (status, row["join_id"]))
                conn.execute("DELETE FROM capi_outbox WHERE join_id = ?", (row["join_id"],))
            else:
                attempts = row["attempts"] + 1
                delay = min(60 * 2 ** min(attempts - 1, 6), 3600)
                conn.execute(
                    "UPDATE capi_outbox SET attempts = ?, next_attempt = ? WHERE join_id = ?",
                    (attempts, now + delay, row["join_id"]),
                )
            conn.commit()
    finally:
        conn.close()


def process_chat_join_request(update, channel_id):
    """Handle one chat_join_request update.

    Approve the request and leave join recording to chat_member updates.
    Returns 'approved', 'not_approved', or None (not our channel).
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
    approved = _tg_api(
        "approveChatJoinRequest",
        {"chat_id": channel_id, "user_id": user_id},
        timeout=15,
    )
    if approved is not True:
        logging.warning(
            "Could not approve join request for user %s (bot may lack "
            "can_invite_users); not counted as a join",
            user_id,
        )
        return "not_approved"
    invite = (jr.get("invite_link") or {}).get("invite_link")
    if invite:
        conn = _db_conn()
        try:
            now = int(time.time())
            conn.execute("DELETE FROM approved_clicks WHERE approved_at < ?", (now - 600,))
            conn.execute(
                "INSERT INTO approved_clicks VALUES (?, ?, ?) ON CONFLICT(user_id) "
                "DO UPDATE SET invite_link = excluded.invite_link, approved_at = excluded.approved_at",
                (user_id, invite, now),
            )
            conn.commit()
        finally:
            conn.close()
    return "approved"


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
    global _last_successful_poll
    channel_id = None
    offset = None
    backoff = 5
    while True:
        try:
            _deliver_pending_conversions()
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
                if "chat_join_request" in update:
                    process_chat_join_request(update, channel_id)
                elif "chat_member" in update:
                    process_chat_member_update(update, channel_id)
                offset = update["update_id"] + 1
            _last_successful_poll = time.monotonic()
            backoff = 5
        except Exception:
            logging.exception("Join poller error; retrying in %ss", backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


_poller_started = False
_last_successful_poll = None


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
    poll_age = None if _last_successful_poll is None else int(time.monotonic() - _last_successful_poll)
    return jsonify(
        {
            "ok": True,
            "channel": TARGET_CHANNEL or None,
            "poller": "running" if _poller_started else "disabled",
            "telegram_poll_age_seconds": poll_age,
            "telegram_poll_fresh": poll_age is not None and poll_age <= 120,
            "capi_configured": bool(META_PIXEL_ID and META_CAPI_TOKEN),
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
    return jsonify({"invite_link": invite_link, "click_id": click_id if is_unique else None})


@app.route("/api/stats")
def api_stats():
    """msgbhejo-shaped stats — the payload the Santosh poller reads.

    {
      "live_members": int|null,
      "total_clicks": int, "total_joins": int,
      "today_clicks": int, "today_joins": int,
      "capi_sent": int,
      "by_campaign": [{"campaign": str, "clicks": int, "joins": int}],
      "recent_events": [{"time": "HH:MM:SS", "joined": bool,
                         "member_name": str, "campaign": str,
                         "ad": str, "capi_status": str}]  // latest 50
    }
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
            "by_campaign": by_campaign,
            "recent_events": recent_events,
        }
    )


@app.get("/api/join-feed")
def join_feed():
    key = os.environ.get("JOIN_FEED_TOKEN", "").strip()
    supplied = request.headers.get("Authorization", "")
    if not key or not secrets.compare_digest(supplied.encode(), ("Bearer " + key).encode()):
        return jsonify({"error": "unauthorized"}), 401
    after = request.args.get("after", default=0, type=int)
    if not 0 <= after < 2**63:
        return jsonify({"error": "invalid cursor"}), 400
    rows = get_db().execute(
        "SELECT id, ts, user_id, campaign, ad, click_id, update_id, capi_status "
        "FROM joins WHERE id > ? AND event = 'join' ORDER BY id LIMIT 100",
        (after,),
    ).fetchall()
    return jsonify({"events": [dict(row) for row in rows], "next_cursor": rows[-1]["id"] if rows else after})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
