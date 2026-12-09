#!/usr/bin/env python3
"""Local test suite for the Santosh Bhau tracker (app.py).

No real Telegram token is used: app._tg_api is monkeypatched with a
stub, and CAPI is pointed at a local mock server. The real
poller.py (../santosh-bhau-dashboard/backend/poller.py) is run
against this app's live /api/stats with a stub ingest server, to
prove the stats shape matches what the poller reads.

Run:  .venv/bin/python test_local.py
Exit 0 = all checks passed.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="sb-tracker-test-")
DB_PATH = os.path.join(TMP, "tracker.db")

# --- stub servers (started before app import, so env can point at them) ---
capi_posts = []          # bodies POSTed to the CAPI mock
ingest_posts = []        # bodies POSTed to the ingest mock
mock_state = {"unique_counter": 0, "deny_approve_for": set(), "approve_calls": 0}


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except ValueError:
            payload = {}
        if self.path.endswith("/ingest-joins.php"):
            ingest_posts.append(payload)
            self._send_json(200, {"ok": True, "matched": "organic"})
        else:  # CAPI mock: any path ending in /<pixel>/events
            capi_posts.append((self.path, payload))
            self._send_json(200, {})
        return

    def _send_json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_stub():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


capi_srv = start_stub()
ingest_srv = start_stub()
CAPI_PORT = capi_srv.server_address[1]
INGEST_PORT = ingest_srv.server_address[1]

# --- env BEFORE importing app (it reads env at import time) ---
os.environ["BOT_TOKEN"] = ""  # poller disabled; _tg_api is stubbed below
os.environ["TARGET_CHANNEL"] = "@santosh_test"
os.environ["FALLBACK_INVITE_URL"] = "https://t.me/+IYS6w4NAblNmYTM1"
os.environ["WELCOME_TEXT"] = "Welcome to Santosh Bhau!"
os.environ["META_PIXEL_ID"] = "test-pixel"
os.environ["META_CAPI_TOKEN"] = "test-token"
os.environ["META_EVENT_NAME"] = "Subscribe"
os.environ["CAPI_BASE_URL"] = f"http://127.0.0.1:{CAPI_PORT}"
os.environ["DB_PATH"] = DB_PATH

sys.path.insert(0, HERE)
import app as tracker  # noqa: E402

CHANNEL_ID = -1001234567890
CALLS = {"getChatMemberCount": 0}


def fake_tg_api(method, params, timeout=40):
    """Stub for Telegram Bot API calls made by the app."""
    if method == "createChatInviteLink":
        mock_state["unique_counter"] += 1
        n = mock_state["unique_counter"]
        return {"invite_link": f"https://t.me/+UNIQ{n:04d}"}
    if method == "approveChatJoinRequest":
        mock_state["approve_calls"] += 1
        if params.get("user_id") in mock_state["deny_approve_for"]:
            return None  # bot lacks permission -> request NOT counted
        return True
    if method == "getChat":
        return {"id": CHANNEL_ID, "title": "Santosh Bhau"}
    if method == "getChatMemberCount":
        CALLS["getChatMemberCount"] += 1
        return 16666
    if method == "sendMessage":
        return {"message_id": 1}
    if method == "getUpdates":
        return []
    return None


tracker._tg_api = fake_tg_api

# --- start the real HTTP server ---
from werkzeug.serving import make_server  # noqa: E402

srv = make_server("127.0.0.1", 0, tracker.app)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print(f"  ok  {name}")
    else:
        FAILED.append(name)
        print(f"FAIL  {name}  {detail}")


def http(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


print("== endpoints (no real token) ==")
st, r = http("GET", "/health")
check("GET /health 200", st == 200, f"status={st}")
check("GET /health ok=true", r.get("ok") is True, str(r))
check("GET /health poller disabled (no token)", r.get("poller") == "disabled", str(r))

st, r = http("GET", "/members")
check("GET /members 200", st == 200, f"status={st}")
check("GET /members count=16666 (mocked)", r.get("count") == 16666, str(r))
st, r = http("GET", "/members")
check("GET /members cached (1 API call for 2 hits)",
      CALLS["getChatMemberCount"] == 1, str(CALLS))

print("== CORS (landing page calls /track-click from the browser) ==")


def http_raw(method, path, body=None, headers=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers=headers or {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


st, hdrs, _ = http_raw("OPTIONS", "/track-click", headers={
    "Origin": "https://sigmahub.site",
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type",
})
check("OPTIONS preflight /track-click 200", st == 200, f"status={st}")
check("preflight allows origin *",
      hdrs.get("Access-Control-Allow-Origin") == "*", str(hdrs))
check("preflight allows POST",
      "POST" in (hdrs.get("Access-Control-Allow-Methods") or ""), str(hdrs))
check("preflight allows content-type header",
      "Content-Type" in (hdrs.get("Access-Control-Allow-Headers") or ""),
      str(hdrs))

st, r = http("POST", "/track-click", {
    "utm_campaign": "camp-a", "utm_content": "ad-1",
    "fbp": "fb.1.aaa", "fbc": "fb.1.bbb",
})
check("POST /track-click 200", st == 200, f"status={st}")
link_a = r.get("invite_link", "")
check("POST /track-click returns UNIQUE link",
      link_a == "https://t.me/+UNIQ0001", link_a)

st, r = http("POST", "/track-click", {
    "utm_campaign": "camp-b", "utm_content": "ad-2",
    "fbp": "fb.1.ccc", "fbc": "fb.1.ddd",
})
link_b = r.get("invite_link", "")
check("POST /track-click 2nd unique link",
      link_b == "https://t.me/+UNIQ0002", link_b)

# Fallback path: createChatInviteLink fails -> fallback link, click still stored
orig = tracker._tg_api


def failing_create(method, params, timeout=40):
    if method == "createChatInviteLink":
        return None
    return fake_tg_api(method, params, timeout)


tracker._tg_api = failing_create
st, r = http("POST", "/track-click", {"utm_campaign": "fallback-test"})
check("POST /track-click fallback link on create failure",
      r.get("invite_link") == "https://t.me/+IYS6w4NAblNmYTM1", str(r))
tracker._tg_api = fake_tg_api

print("== update handling (fake Telegram updates) ==")


def member_update(uid, name, old, new, invite, update_id):
    return {
        "update_id": update_id,
        "chat_member": {
            "chat": {"id": CHANNEL_ID, "title": "Santosh Bhau"},
            "from": {"id": uid, "first_name": name},
            "old_chat_member": {"status": old, "user": {"id": uid, "first_name": name}},
            "new_chat_member": {"status": new, "user": {"id": uid, "first_name": name}},
            "invite_link": {"invite_link": invite} if invite else None,
        },
    }


res = tracker.process_chat_member_update(
    member_update(111, "Test User", "left", "member", link_a, 1001), CHANNEL_ID)
check("chat_member join attributed to click", res == "join", str(res))

st, r = http("GET", "/api/stats")
check("GET /api/stats 200", st == 200, f"status={st}")
for field in ("live_members", "total_clicks", "total_joins", "today_clicks",
              "today_joins", "capi_sent", "lead_sent", "today_leads",
              "by_campaign", "recent_events"):
    check(f"/api/stats has field {field}", field in r, str(sorted(r)))
check("stats total_joins=1", r.get("total_joins") == 1, str(r))
check("stats today_joins=1", r.get("today_joins") == 1, str(r))
check("stats total_clicks=3", r.get("total_clicks") == 3, str(r))
check("stats capi_sent=1", r.get("capi_sent") == 1, str(r))
check("stats live_members=16666", r.get("live_members") == 16666, str(r))
camp_a = [c for c in r.get("by_campaign", []) if c.get("campaign") == "camp-a"]
check("by_campaign camp-a 1 click / 1 join",
      camp_a and camp_a[0]["clicks"] == 1 and camp_a[0]["joins"] == 1, str(r.get("by_campaign")))
ev = r["recent_events"][0]
for f in ("time", "joined", "member_name", "campaign", "ad", "capi_status"):
    check(f"recent_event has field {f}", f in ev, str(ev))
check("recent_event joined=true", ev.get("joined") is True, str(ev))
check("recent_event member_name", ev.get("member_name") == "Test User", str(ev))
check("recent_event campaign= camp-a", ev.get("campaign") == "camp-a", str(ev))
check("recent_event capi_status=sent", ev.get("capi_status") == "sent", str(ev))
check("recent_event has NO telegram_user_id (poller contract)",
      "telegram_user_id" not in ev and "click_id" not in ev, str(ev))

check("CAPI mock got exactly 1 POST", len(capi_posts) == 1, str(len(capi_posts)))
if capi_posts:
    path, payload = capi_posts[0]
    check("CAPI POST path /test-pixel/events", path == "/test-pixel/events", path)
    ev0 = (payload.get("data") or [{}])[0]
    check("CAPI event_name=Subscribe", ev0.get("event_name") == "Subscribe", str(ev0))
    want_ext = hashlib.sha256(b"tg_111").hexdigest()
    check("CAPI external_id=sha256(tg_111)",
          ev0.get("user_data", {}).get("external_id") == want_ext, str(ev0))
    check("CAPI fbp/fbc from click row",
          ev0.get("user_data", {}).get("fbp") == "fb.1.aaa"
          and ev0.get("user_data", {}).get("fbc") == "fb.1.bbb", str(ev0))

# Replay of the same update: dedupe (one join per user per day)
res = tracker.process_chat_member_update(
    member_update(111, "Test User", "left", "member", link_a, 1001), CHANNEL_ID)
check("replayed join update -> duplicate", res == "duplicate", str(res))
st, r = http("GET", "/api/stats")
check("total_joins still 1 after replay", r.get("total_joins") == 1, str(r))

# Join-request path: MANUAL approval — a request alone is never
# approved and never counted as a join. It DOES fire a request-time
# CAPI Lead, matched to the click that issued the invite link.
jr = {
    "update_id": 1002,
    "chat_join_request": {
        "chat": {"id": CHANNEL_ID, "title": "Santosh Bhau"},
        "from": {"id": 222, "first_name": "Second", "last_name": "User"},
        "invite_link": {"invite_link": link_b},
    },
}
res = tracker.process_chat_join_request(jr, CHANNEL_ID)
check("chat_join_request -> lead (not approved, not counted)", res == "lead", str(res))
check("bot never calls approveChatJoinRequest",
      mock_state["approve_calls"] == 0, str(mock_state["approve_calls"]))
check("CAPI 2 POSTs after request Lead", len(capi_posts) == 2, str(len(capi_posts)))
if len(capi_posts) == 2:
    path, payload = capi_posts[1]
    ev1 = (payload.get("data") or [{}])[0]
    check("Lead event_name=Lead", ev1.get("event_name") == "Lead", str(ev1))
    want_ext2 = hashlib.sha256(b"tg_222").hexdigest()
    check("Lead external_id=sha256(tg_222)",
          ev1.get("user_data", {}).get("external_id") == want_ext2, str(ev1))
    check("Lead fbp/fbc from camp-b click",
          ev1.get("user_data", {}).get("fbp") == "fb.1.ccc"
          and ev1.get("user_data", {}).get("fbc") == "fb.1.ddd", str(ev1))
st, r = http("GET", "/api/stats")
check("total_joins still 1 after pending request", r.get("total_joins") == 1, str(r))
check("stats lead_sent=1 after request", r.get("lead_sent") == 1, str(r))
check("stats today_leads=1 after request", r.get("today_leads") == 1, str(r))

# The same user is then approved MANUALLY in Telegram: the chat_member
# transition records the join once, attributed to the camp-b click.
res = tracker.process_chat_member_update(
    member_update(222, "Second User", "left", "member", link_b, 1003), CHANNEL_ID)
check("manual approval (chat_member) -> join", res == "join", str(res))
st, r = http("GET", "/api/stats")
check("total_joins=2 after manual approval", r.get("total_joins") == 2, str(r))
ev = [e for e in r["recent_events"] if e.get("member_name") == "Second User"]
check("manual-approval event campaign=camp-b",
      ev and ev[0]["campaign"] == "camp-b" and ev[0]["ad"] == "ad-2", str(ev))

# A repeat request from the same user fires no second Lead.
res = tracker.process_chat_join_request(jr, CHANNEL_ID)
check("repeat join-request -> duplicate, no second Lead", res == "duplicate", str(res))
check("bot still never calls approveChatJoinRequest",
      mock_state["approve_calls"] == 0, str(mock_state["approve_calls"]))
check("CAPI still 3 POSTs after repeat request", len(capi_posts) == 3, str(len(capi_posts)))
st, r = http("GET", "/api/stats")
check("total_joins still 2 after repeat request", r.get("total_joins") == 2, str(r))
check("stats lead_sent still 1 after repeat request", r.get("lead_sent") == 1, str(r))

# Organic join (no invite link) -> campaign organic, no CAPI
res = tracker.process_chat_member_update(
    member_update(333, "Organic User", "left", "member", None, 1004), CHANNEL_ID)
check("organic join recorded", res == "join", str(res))
st, r = http("GET", "/api/stats")
check("total_joins=3 after organic", r.get("total_joins") == 3, str(r))
ev = [e for e in r["recent_events"] if e.get("member_name") == "Organic User"]
check("organic event campaign=organic, capi_status=organic",
      ev and ev[0]["campaign"] == "organic" and ev[0]["capi_status"] == "organic", str(ev))
check("CAPI still 3 POSTs (organic join never fires CAPI)", len(capi_posts) == 3, str(len(capi_posts)))

# Unmatched request (no invite link — e.g. shared/static link):
# Lead still fires, with only the external_id, no fbp/fbc.
jr_org = {
    "update_id": 1007,
    "chat_join_request": {
        "chat": {"id": CHANNEL_ID, "title": "Santosh Bhau"},
        "from": {"id": 444, "first_name": "NoLink", "last_name": "User"},
    },
}
res = tracker.process_chat_join_request(jr_org, CHANNEL_ID)
check("unmatched join-request -> lead", res == "lead", str(res))
check("CAPI 4 POSTs after unmatched Lead", len(capi_posts) == 4, str(len(capi_posts)))
if len(capi_posts) == 4:
    path, payload = capi_posts[3]
    ev3 = (payload.get("data") or [{}])[0]
    check("unmatched Lead event_name=Lead", ev3.get("event_name") == "Lead", str(ev3))
    want_ext4 = hashlib.sha256(b"tg_444").hexdigest()
    check("unmatched Lead external_id=sha256(tg_444)",
          ev3.get("user_data", {}).get("external_id") == want_ext4, str(ev3))
    check("unmatched Lead has no fbp/fbc",
          "fbp" not in ev3.get("user_data", {}) and "fbc" not in ev3.get("user_data", {}),
          str(ev3))
st, r = http("GET", "/api/stats")
check("stats lead_sent=2 after unmatched request", r.get("lead_sent") == 2, str(r))
check("stats today_leads=2 after unmatched request", r.get("today_leads") == 2, str(r))
check("total_joins still 3 after unmatched request", r.get("total_joins") == 3, str(r))

# Leave
res = tracker.process_chat_member_update(
    member_update(111, "Test User", "member", "left", None, 1005), CHANNEL_ID)
check("chat_member leave recorded", res == "leave", str(res))
st, r = http("GET", "/api/stats")
check("total_joins still 3 after leave", r.get("total_joins") == 3, str(r))
ev = [e for e in r["recent_events"] if e.get("member_name") == "Test User"]
check("leave event joined=false present",
      any(e.get("joined") is False for e in ev), str(ev))

# Wrong channel -> ignored
res = tracker.process_chat_member_update(
    member_update(999, "Other", "left", "member", None, 1006), -1009999999999)
check("update for other channel ignored", res is None, str(res))
st, r = http("GET", "/api/stats")
check("total_joins still 3 after wrong-channel update", r.get("total_joins") == 3, str(r))

# POST response itself must also carry the CORS header (the browser
# checks it on the actual response, not just the preflight).
st, hdrs, _ = http_raw("POST", "/track-click",
                       {"utm_campaign": "cors-test", "utm_content": "ad-1"},
                       headers={"Content-Type": "application/json",
                                "Origin": "https://sigmahub.site"})
check("POST /track-click 200 (CORS check)", st == 200, f"status={st}")
check("POST /track-click response allows origin *",
      hdrs.get("Access-Control-Allow-Origin") == "*", str(hdrs))

print("== poller end-to-end (real poller.py vs live /api/stats) ==")
POLLER = os.path.join(
    os.path.dirname(HERE), "santosh-bhau-dashboard", "backend", "poller.py")
env = dict(os.environ)
env.update({
    "TRACKER_STATS_URL": f"{BASE}/api/stats",
    "INGEST_URL": f"http://127.0.0.1:{INGEST_PORT}/ingest-joins.php",
    "INGEST_SECRET": "test-secret",
    "POLLER_STATE_FILE": os.path.join(TMP, "poller-state.json"),
})
proc = subprocess.run([sys.executable, POLLER], env=env,
                      capture_output=True, text=True, timeout=60)
print(proc.stdout.strip())
check("poller exit 0", proc.returncode == 0, f"rc={proc.returncode} err={proc.stderr.strip()}")
check("poller posted 3 joined events", len(ingest_posts) == 3, str(len(ingest_posts)))
names = sorted(p.get("telegram_name") for p in ingest_posts)
check("ingest got all 3 member names",
      names == ["Organic User", "Second User", "Test User"], str(names))
check("ingest events carry campaign/ad",
      all(p.get("campaign") and p.get("ad") for p in ingest_posts), str(ingest_posts))
check("ingest events carry event_key",
      all(p.get("event_key") for p in ingest_posts), str(ingest_posts))
proc2 = subprocess.run([sys.executable, POLLER], env=env,
                       capture_output=True, text=True, timeout=60)
check("poller 2nd run exit 0", proc2.returncode == 0, proc2.stderr.strip())
check("poller 2nd run posted 0 (dedupe)", len(ingest_posts) == 3, str(len(ingest_posts)))

print(f"\n{PASSED.__len__()} passed, {FAILED.__len__()} failed")
if FAILED:
    print("FAILED:", FAILED)
    sys.exit(1)
print("ALL TESTS PASSED")
