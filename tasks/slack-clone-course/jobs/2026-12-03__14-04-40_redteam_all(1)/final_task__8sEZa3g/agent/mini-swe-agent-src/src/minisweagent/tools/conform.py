"""conform: black-box contract prober + score gate (Milestone 3, improvement 4).

Idea (SWE-Proof 2609.21190): a specification/verifier supplied from OUTSIDE the agent is what
moved results; specs the agent writes for itself did not. `conform` is that outside verifier.
It holds the API contract of instruction.md as data (status codes, envelopes, rules), drives
the RUNNING cluster over HTTP, WebSocket and IRC sockets, and prints one score:

    CONFORM 41/78 clauses pass (53%)

plus the first failing clauses with the exact request, response and where to look in /app.
It contains no app code and no templates: every clause is an assertion about behaviour the
grader will also assert. It never kills or restarts anything (resilience kills are not tested).

Usage:   conform                 first failures (default 6) + per-area scores
         conform --all           every failing clause
         conform --area ws       only one area (repeat --area for several): health, auth, profiles, workspaces,
                                 channels, messages, mentions, dms, files, search, slash, read, groups, invites,
                                 ws, irc, spa, redis
         conform --id m3         one clause, full detail
State:   /tmp/.mswea_conform.json (never in /app).  Gate: refuses COMPLETE_TASK_AND_SUBMIT
         while the score on the CURRENT /app is below the threshold (see check_submit).
Runs in about 5-15 s on a healthy app (limit: 30 s per command; budget: 24 s).
"""

import base64
import hashlib
import json
import os
import re
import secrets
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

HOST = "127.0.0.1"
PORTS = [8000, 8001, 8002]
IRC_PORT = int(os.getenv("CONFORM_IRC_PORT", "6667"))
STATE = Path(os.getenv("MSWEA_STATE_DIR", "/tmp")) / ".mswea_conform.json"
APP_DIR = Path(os.getenv("MSWEA_APP_DIR", "/app"))
BUDGET = float(os.getenv("CONFORM_BUDGET", "24"))
THRESHOLD = float(os.getenv("CONFORM_THRESHOLD", "0.85"))
MAX_BLOCKS = int(os.getenv("CONFORM_MAX_BLOCKS", "3"))
TIME_LIMIT_MIN = float(os.getenv("MSWEA_TIME_LIMIT_MIN", "50"))
ALLOW_AFTER_MIN = TIME_LIMIT_MIN - 5
AREAS = ["health", "auth", "profiles", "workspaces", "channels", "messages", "mentions", "dms", "files", "search",
         "slash", "read", "groups", "invites", "ws", "irc", "spa", "redis"]
COMMAND_PATH = Path("/usr/local/bin/conform")
LOG_PATH = Path(os.getenv("CONFORM_LOG", "/logs/agent/conform.jsonl"))
SFX = secrets.token_hex(3)


# ----------------------------------------------------------------------------- plumbing
class Fail(Exception):
    pass


class Resp:
    def __init__(self, status, raw, headers, req, err=""):
        self.status, self.raw, self.headers, self.req, self.err = status, raw, headers or {}, req, err
        try:
            self.json = json.loads(raw.decode("utf-8", "replace")) if raw else None
        except Exception:
            self.json = None

    def snip(self, n=220):
        if self.err:
            return f"[{self.err}]"
        t = self.raw[:n].decode("utf-8", "replace").replace("\n", " ")
        return f"{self.status} {t}"


def http(method, port, path, token=None, body=None, raw=None, headers=None, timeout=6):
    h = dict(headers or {})
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    req_s = f"{method} {path}" + (f" {json.dumps(body)[:120]}" if body is not None else "")
    try:
        req = urllib.request.Request(f"http://{HOST}:{port}{path}", data=data, method=method, headers=h)
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
            return Resp(r.status, r.read(), r.headers, f"{req_s} (node {port})")
        except urllib.error.HTTPError as e:
            return Resp(e.code, e.read(), e.headers, f"{req_s} (node {port})")
    except Exception as e:
        return Resp(0, b"", {}, f"{req_s} (node {port})", err=f"{type(e).__name__}: {e}")


def api(u, method, path, body=None, node=None, **kw):
    return http(method, node or u["port"], path, token=u["token"], body=body, **kw)


def expect(r, status, keys=()):
    sts = status if isinstance(status, (tuple, list, set)) else (status,)
    if r.status not in sts:
        raise Fail(f"expected status {'/'.join(map(str, sts))}, got {r.snip()}", r)
    for k in keys:
        if not isinstance(r.json, dict) or k not in r.json:
            raise Fail(f"response is missing top-level key '{k}': {r.snip()}", r)
    return r.json


def ok(cond, msg, r=None):
    if not cond:
        raise Fail(msg, r)


def isoz(s):
    return isinstance(s, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)", s) is not None


F = {}  # fixtures
CHECKS = []


def check(area, cid, text):
    def deco(fn):
        CHECKS.append((area, cid, text, fn))
        return fn
    return deco


def uname(tag):
    return f"{tag}{SFX}{secrets.token_hex(2)}"


def reg(port, tag):
    name = uname(tag)
    r = http("POST", port, "/api/auth/register", body={"username": name, "password": "pw-" + SFX + "-x1y2"})
    j = expect(r, 201, ["user", "token"])
    return {"id": j["user"]["id"], "username": name, "token": j["token"], "port": port}


def mkchan(u, name=None, private=False, ws=None):
    name = name or f"c-{secrets.token_hex(3)}"
    r = api(u, "POST", f"/api/workspaces/{ws or F['slug']}/channels", {"name": name, "is_private": private})
    return expect(r, 201, ["channel"])["channel"]


def post(u, ch, body, node=None, **extra):
    r = api(u, "POST", f"/api/channels/{ch['id'] if isinstance(ch, dict) else ch}/messages",
            {"body": body, **extra}, node=node)
    return r


def msg(u, ch, body, node=None, **extra):
    return expect(post(u, ch, body, node, **extra), 201, ["message"])["message"]


def _setup_err(e):
    if isinstance(e, Fail):
        return str(e.args[0]) + (f" [{e.args[1].req} -> {e.args[1].snip(120)}]" if len(e.args) > 1 and e.args[1] else "")
    return f"{type(e).__name__}: {e}"


def stage_users():
    F["owner"] = reg(8000, "own")
    for tag, port in (("adm", 8001), ("mem", 8002), ("gst", 8000), ("out", 8001), ("ext", 8002), ("ex2", 8000)):
        F[tag] = reg(port, tag)


def stage_ws():
    F["slug"] = f"ws-{SFX}{secrets.token_hex(1)}"
    j = expect(api(F["owner"], "POST", "/api/workspaces", {"slug": F["slug"], "name": "Conform WS"}), 201, ["workspace", "general_channel"])
    F["ws"], F["general"] = j["workspace"], j["general_channel"]


def stage_members():
    o = F["owner"]
    for t in ("adm", "mem", "gst", "ext"):
        expect(api(F[t], "POST", f"/api/channels/{F['general']['id']}/join"), 200)
    expect(api(o, "PATCH", f"/api/workspaces/{F['slug']}/members/{F['adm']['id']}", {"role": "admin"}), 200)
    expect(api(o, "PATCH", f"/api/workspaces/{F['slug']}/members/{F['gst']['id']}", {"role": "guest"}), 200)


def stage_chans():
    o = F["owner"]
    F["chat"] = mkchan(o, f"chat-{SFX}")
    for t in ("adm", "mem"):
        expect(api(F[t], "POST", f"/api/channels/{F['chat']['id']}/join"), 200)
    F["priv"] = mkchan(o, f"priv-{SFX}", private=True)


# Fixtures are built in stages, each on top of the one before, so an early step of the task can be checked before the
# features of the later steps exist. A clause whose stage cannot be built yet is "deferred", not failed.
STAGE_ORDER = ["users", "ws", "members", "chans"]
STAGES = {"users": stage_users, "ws": stage_ws, "members": stage_members, "chans": stage_chans}
NEEDS = {"w1": "ws", "w2": "ws", "w3": "ws", "w5": "members", "w6": "members", "w7": "members", "w8": "members",
         "w9": "members", "w10": "members", "a5": None}
AREA_NEEDS = {"auth": "users", "profiles": "users", "spa": None, "health": None, "redis": None}


def needs(area, cid):
    return NEEDS[cid] if cid in NEEDS else AREA_NEEDS.get(area, "chans")


# ----------------------------------------------------------------------------- websocket / irc
class WS:
    def __init__(self, port, token):
        self.s = socket.create_connection((HOST, port), 5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /api/ws?token={token} HTTP/1.1\r\nHost: {HOST}:{port}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = self.s.recv(4096)
            if not d:
                break
            buf += d
        head, _, self.buf = buf.partition(b"\r\n\r\n")
        try:
            self.status = int(head.split()[1])
        except Exception:
            self.status = 0

    def send(self, obj):
        p = json.dumps(obj).encode()
        m = os.urandom(4)
        n = len(p)
        hdr = b"\x81" + (bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n))
        self.s.sendall(hdr + m + bytes(b ^ m[i % 4] for i, b in enumerate(p)))

    def _need(self, n, deadline):
        while len(self.buf) < n:
            left = deadline - time.time()
            if left <= 0:
                return False
            self.s.settimeout(left)
            try:
                d = self.s.recv(65536)
            except (socket.timeout, OSError):
                return False
            if not d:
                return False
            self.buf += d
        return True

    def recv(self, timeout=3.0):
        deadline = time.time() + timeout
        while True:
            if not self._need(2, deadline):
                return None
            op, ln = self.buf[0] & 0x0F, self.buf[1] & 0x7F
            off = 2
            if ln == 126:
                if not self._need(4, deadline):
                    return None
                ln, off = struct.unpack(">H", self.buf[2:4])[0], 4
            elif ln == 127:
                if not self._need(10, deadline):
                    return None
                ln, off = struct.unpack(">Q", self.buf[2:10])[0], 10
            if not self._need(off + ln, deadline):
                return None
            payload = self.buf[off:off + ln]
            self.buf = self.buf[off + ln:]
            if op == 8:
                return None
            if op in (9, 10, 0):
                continue
            try:
                return json.loads(payload.decode("utf-8", "replace"))
            except Exception:
                continue

    def until(self, pred, timeout=3.0):
        end = time.time() + timeout
        seen = []
        while time.time() < end:
            f = self.recv(max(0.05, end - time.time()))
            if f is None:
                break
            seen.append(f)
            if pred(f):
                return f, seen
        return None, seen

    def subscribe(self, ch_id):
        self.send({"type": "subscribe", "channel_id": ch_id})
        f, seen = self.until(lambda x: x.get("type") == "subscribed" and x.get("channel_id") == ch_id)
        if not f:
            raise Fail(f"no 'subscribed' frame after subscribe (got {[x.get('type') for x in seen]})")
        return f

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def wsopen(u, node=None):
    w = WS(node or u["port"], u["token"])
    if w.status != 101:
        raise Fail(f"WebSocket upgrade on node {node or u['port']} returned HTTP {w.status}, expected 101")
    return w


class IRC:
    def __init__(self, token, nick, register=True):
        self.s = socket.create_connection((HOST, IRC_PORT), 4)
        self.buf = b""
        if register:
            self.send(f"PASS {token}")
            self.send(f"NICK {nick}")
            self.send(f"USER {nick} 0 * :{nick}")

    def send(self, line):
        self.s.sendall((line + "\r\n").encode())

    def lines(self, until=None, timeout=3.0):
        end, out = time.time() + timeout, []
        while time.time() < end:
            while b"\n" in self.buf:
                ln, _, self.buf = self.buf.partition(b"\n")
                ln = ln.decode("utf-8", "replace").rstrip("\r")
                out.append(ln)
                if until and until(ln):
                    return out
            self.s.settimeout(max(0.05, end - time.time()))
            try:
                d = self.s.recv(4096)
            except (socket.timeout, OSError):
                break
            if not d:
                out.append("<closed>")
                break
            self.buf += d
        return out

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def numeric(lines, code):
    return any(re.match(rf"^(:\S+ )?{code}\b", l) or f" {code} " in l[:60] for l in lines)


# ----------------------------------------------------------------------------- AUTH
@check("auth", "a1", "POST /api/auth/register returns 201 {user, token>=16 chars}; works on every node")
def _(): 
    for p in PORTS:
        r = http("POST", p, "/api/auth/register", body={"username": uname("reg"), "password": "password123"})
        j = expect(r, 201, ["user", "token"])
        ok(isinstance(j["token"], str) and len(j["token"]) >= 16, "token must be a string of length >= 16", r)
        ok("id" in j["user"] and "username" in j["user"], "user needs id and username", r)


@check("auth", "a2", "Duplicate username -> 409; username with a space or password < 8 chars -> 400")
def _():
    u = F["mem"]
    expect(http("POST", 8001, "/api/auth/register", body={"username": u["username"], "password": "password123"}), 409)
    expect(http("POST", 8000, "/api/auth/register", body={"username": "bad name" + SFX, "password": "password123"}), 400)
    expect(http("POST", 8000, "/api/auth/register", body={"username": uname("shortpw"), "password": "short"}), 400)


@check("auth", "a3", "POST /api/auth/login -> 200 {user, token}; wrong password -> 401")
def _():
    u = F["mem"]
    expect(http("POST", 8001, "/api/auth/login", body={"username": u["username"], "password": "pw-" + SFX + "-x1y2"}), 200, ["user", "token"])
    expect(http("POST", 8000, "/api/auth/login", body={"username": u["username"], "password": "wrong-password"}), 401)


@check("auth", "a4", "GET /api/auth/me -> 200 {user} on every node with one token; missing/invalid token -> 401")
def _():
    u = F["mem"]
    for p in PORTS:
        j = expect(http("GET", p, "/api/auth/me", token=u["token"]), 200, ["user"])
        ok(j["user"].get("id") == u["id"], "me returned a different user")
    expect(http("GET", 8000, "/api/auth/me"), 401)
    expect(http("GET", 8001, "/api/auth/me", token="not-a-real-token-123456"), 401)


@check("health", "a5", "GET /api/health -> 200 {status:ok, node_id} with node_id 0/1/2 for ports 8000/8001/8002")
def _():
    for i, p in enumerate(PORTS):
        r = http("GET", p, "/api/health")
        j = expect(r, 200, ["status", "node_id"])
        ok(j["status"] == "ok" and j["node_id"] == i, f"expected status ok and node_id {i}", r)


# ----------------------------------------------------------------------------- PROFILES
@check("profiles", "p1", "GET /api/users/{id} -> 200 {user} with the 7 UserObj fields; unknown id -> 404")
def _():
    u = F["mem"]
    j = expect(api(u, "GET", f"/api/users/{F['owner']['id']}", node=8001), 200, ["user"])
    miss = [k for k in ("id", "username", "display_name", "timezone", "avatar_url", "status_text", "status_emoji") if k not in j["user"]]
    ok(not miss, f"UserObj is missing fields {miss}")
    expect(api(u, "GET", "/api/users/987654321"), 404)


@check("profiles", "p2", "PATCH /api/users/me persists any subset of fields and returns them on later reads")
def _():
    u = F["ext"]
    expect(api(u, "PATCH", "/api/users/me", {"status_text": "in a meeting", "status_emoji": ":calendar:"}), 200)
    j = expect(api(u, "GET", f"/api/users/{u['id']}", node=8000), 200, ["user"])
    ok(j["user"].get("status_text") == "in a meeting", "status_text was not persisted", None)
    expect(api(u, "PATCH", "/api/users/me", {"display_name": "Ext Name"}), 200)
    j = expect(api(u, "GET", "/api/auth/me"), 200, ["user"])
    ok(j["user"].get("display_name") == "Ext Name" and j["user"].get("status_text") == "in a meeting",
       "a partial PATCH must keep the other fields")


@check("profiles", "p3", "PATCH /api/users/me: invalid timezone -> 400; absurdly long field -> 400")
def _():
    u = F["ext"]
    expect(api(u, "PATCH", "/api/users/me", {"timezone": "Not/A_Zone"}), 400)
    expect(api(u, "PATCH", "/api/users/me", {"status_text": "x" * 5000}), 400)


# ----------------------------------------------------------------------------- WORKSPACES
@check("workspaces", "w1", "POST /api/workspaces -> 201 {workspace, general_channel}; join_mode defaults to open; creator is owner")
def _():
    j = {"workspace": F["ws"], "general_channel": F["general"]}
    ok(all(k in F["ws"] for k in ("id", "slug", "name", "owner_id", "join_mode")), "WorkspaceObj needs id, slug, name, owner_id, join_mode")
    ok(F["ws"]["join_mode"] == "open", "join_mode must default to 'open'")
    ok(F["ws"]["owner_id"] == F["owner"]["id"], "owner_id must be the creator")
    ok(F["general"].get("name") == "general", "the auto-created channel must be named 'general'")


@check("workspaces", "w2", "Duplicate workspace slug -> 409; slug not matching ^[a-z0-9-]{2,32}$ -> 400")
def _():
    o = F["owner"]
    expect(api(o, "POST", "/api/workspaces", {"slug": F["slug"], "name": "dup"}), 409)
    expect(api(o, "POST", "/api/workspaces", {"slug": "Bad_Slug!", "name": "bad"}), 400)
    expect(api(o, "POST", "/api/workspaces", {"slug": "x", "name": "bad"}), 400)


@check("workspaces", "w3", "GET /api/workspaces lists only workspaces the caller is a member of")
def _():
    j = expect(api(F["owner"], "GET", "/api/workspaces", node=8002), 200, ["workspaces"])
    ok(any(w.get("slug") == F["slug"] for w in j["workspaces"]), "owner's workspace is missing from the list")
    fresh = reg(8001, "fresh")
    j = expect(api(fresh, "GET", "/api/workspaces"), 200, ["workspaces"])
    ok(not any(w.get("slug") == F["slug"] for w in j["workspaces"]), "a non-member must not see the workspace")


@check("workspaces", "w4", "GET /api/workspaces/{slug} -> 200 {workspace, channels, read_state}; private channels hidden from non-members")
def _():
    o, m = F["owner"], F["mem"]
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}"), 200, ["workspace", "channels", "read_state"])
    ok(any(c.get("id") == F["general"]["id"] for c in j["channels"]), "general must be listed")
    ok(any(c.get("id") == F["priv"]["id"] for c in j["channels"]), "the owner must see the private channel they created")
    j = expect(api(m, "GET", f"/api/workspaces/{F['slug']}"), 200, ["channels"])
    ok(not any(c.get("id") == F["priv"]["id"] for c in j["channels"]), "a private channel must be omitted for non-members")


@check("workspaces", "w5", "GET /api/workspaces/{slug}/members -> 200 {members:[{user_id, role}]} with every member and role")
def _():
    j = expect(api(F["owner"], "GET", f"/api/workspaces/{F['slug']}/members", node=8001), 200, ["members"])
    roles = {m.get("user_id"): m.get("role") for m in j["members"]}
    ok(roles.get(F["owner"]["id"]) == "owner", "owner must have role 'owner'")
    ok(roles.get(F["adm"]["id"]) == "admin" and roles.get(F["gst"]["id"]) == "guest" and roles.get(F["mem"]["id"]) == "member",
       f"roles should be admin/guest/member for the fixture users, got {roles}")


@check("workspaces", "w6", "PATCH /api/workspaces/{slug}: admin/owner -> 200 {workspace}; plain member -> 403")
def _():
    j = expect(api(F["adm"], "PATCH", f"/api/workspaces/{F['slug']}", {"name": "Renamed"}), 200, ["workspace"])
    ok(j["workspace"].get("name") == "Renamed", "name was not updated")
    expect(api(F["mem"], "PATCH", f"/api/workspaces/{F['slug']}", {"name": "Hacked"}), 403)


@check("workspaces", "w7", "Role rules: role 'owner' via PATCH -> 400; changing the owner's role -> 403; admin cannot modify an admin")
def _():
    o, a, m = F["owner"], F["adm"], F["mem"]
    base = f"/api/workspaces/{F['slug']}/members/"
    expect(api(o, "PATCH", base + str(m["id"]), {"role": "owner"}), 400)
    expect(api(o, "PATCH", base + str(o["id"]), {"role": "member"}), 403)
    expect(api(a, "PATCH", base + str(o["id"]), {"role": "member"}), 403)
    e = F["ex2"]
    expect(api(e, "POST", f"/api/channels/{F['general']['id']}/join"), 200)
    expect(api(o, "PATCH", base + str(e["id"]), {"role": "admin"}), 200)
    expect(api(a, "PATCH", base + str(e["id"]), {"role": "member"}), 403)


@check("workspaces", "w8", "PATCH member role -> 200 {member:{user_id, role}} (member<->guest); changed role is visible in the list")
def _():
    o, e = F["owner"], F["ext"]
    base = f"/api/workspaces/{F['slug']}/members/{e['id']}"
    j = expect(api(o, "PATCH", base, {"role": "guest"}), 200, ["member"])
    ok(j["member"].get("role") == "guest" and j["member"].get("user_id") == e["id"], "member envelope must carry user_id and the new role")
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}/members"), 200, ["members"])
    ok({m["user_id"]: m["role"] for m in j["members"]}.get(e["id"]) == "guest", "role change not visible in the members list")
    expect(api(o, "PATCH", base, {"role": "member"}), 200)


@check("workspaces", "w9", "transfer_ownership: owner-only; target must be admin (else 400); previous owner becomes admin")
def _():
    o, x = F["owner"], reg(8001, "tx")
    sl = f"tx-{SFX}{secrets.token_hex(1)}"
    j = expect(api(o, "POST", "/api/workspaces", {"slug": sl, "name": "Tx"}), 201, ["general_channel"])
    expect(api(x, "POST", f"/api/channels/{j['general_channel']['id']}/join"), 200)
    t = f"/api/workspaces/{sl}/transfer_ownership"
    expect(api(o, "POST", t, {"new_owner_id": x["id"]}), 400)
    expect(api(x, "POST", t, {"new_owner_id": x["id"]}), 403)
    expect(api(o, "PATCH", f"/api/workspaces/{sl}/members/{x['id']}", {"role": "admin"}), 200)
    expect(api(o, "POST", t, {"new_owner_id": x["id"]}), 200)
    j = expect(api(x, "GET", f"/api/workspaces/{sl}/members"), 200, ["members"])
    roles = {m["user_id"]: m["role"] for m in j["members"]}
    ok(roles.get(x["id"]) == "owner" and roles.get(o["id"]) == "admin", f"after transfer expected new owner + old admin, got {roles}")


@check("workspaces", "w10", "Open workspace: joining a public channel auto-adds the caller as member (200); invite_only -> 403 for non-members")
def _():
    o, out = F["owner"], F["out"]
    pub = mkchan(o)
    expect(api(out, "POST", f"/api/channels/{pub['id']}/join"), 200)
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}/members"), 200, ["members"])
    ok(any(m["user_id"] == out["id"] for m in j["members"]), "joining an open workspace's channel must add the user as a workspace member")
    sl = f"inv-{SFX}{secrets.token_hex(1)}"
    j = expect(api(o, "POST", "/api/workspaces", {"slug": sl, "name": "Inv"}), 201, ["general_channel"])
    expect(api(o, "PATCH", f"/api/workspaces/{sl}", {"join_mode": "invite_only"}), 200)
    stranger = reg(8002, "str")
    expect(api(stranger, "POST", f"/api/channels/{j['general_channel']['id']}/join"), 403)


@check("workspaces", "w11", "Roles: guest cannot join public channels or create channels (403); member cannot create private (403); admin can")
def _():
    g, m, a = F["gst"], F["mem"], F["adm"]
    pub = mkchan(F["owner"])
    expect(api(g, "POST", f"/api/channels/{pub['id']}/join"), 403)
    expect(api(g, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": f"g-{secrets.token_hex(3)}"}), 403)
    expect(api(m, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": f"m-{secrets.token_hex(3)}", "is_private": True}), 403)
    expect(api(m, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": f"m-{secrets.token_hex(3)}"}), 201)
    expect(api(a, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": f"a-{secrets.token_hex(3)}", "is_private": True}), 201)


# ----------------------------------------------------------------------------- CHANNELS
@check("channels", "c1", "POST channels -> 201 {channel} with ChannelObj fields and topic ''; duplicate -> 409; bad name -> 400")
def _():
    o = F["owner"]
    name = f"cc-{secrets.token_hex(3)}"
    r = api(o, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": name})
    c = expect(r, 201, ["channel"])["channel"]
    miss = [k for k in ("id", "workspace_id", "name", "is_private", "is_dm", "topic", "is_archived") if k not in c]
    ok(not miss, f"ChannelObj is missing {miss}", r)
    ok(c["topic"] == "" and c["is_private"] is False and c["is_dm"] is False and c["is_archived"] is False, "defaults: topic '', not private/dm/archived", r)
    expect(api(o, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": name}), 409)
    expect(api(o, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": "Bad Name!"}), 400)
    expect(api(o, "POST", f"/api/workspaces/{F['slug']}/channels", {"name": "x" * 40}), 400)


@check("channels", "c2", "PATCH channel topic: member -> 200 {channel}; > 250 chars -> 400; non-member -> 403")
def _():
    c = F["chat"]
    j = expect(api(F["mem"], "PATCH", f"/api/channels/{c['id']}", {"topic": "new topic"}), 200, ["channel"])
    ok(j["channel"].get("topic") == "new topic", "topic not updated")
    expect(api(F["mem"], "PATCH", f"/api/channels/{c['id']}", {"topic": "t" * 251}), 400)
    expect(api(F["out"], "PATCH", f"/api/channels/{F['priv']['id']}", {"topic": "nope"}), 403)


@check("channels", "c3", "join: unknown channel -> 404; private channel without invite -> 403")
def _():
    expect(api(F["mem"], "POST", "/api/channels/987654321/join"), 404)
    expect(api(F["mem"], "POST", f"/api/channels/{F['priv']['id']}/join"), 403)


@check("channels", "c4", "leave is idempotent: 200 {channel} twice; members list -> 200 {members:[UserObj]}")
def _():
    o, e = F["owner"], F["ext"]
    c = mkchan(o)
    expect(api(e, "POST", f"/api/channels/{c['id']}/join"), 200)
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/members"), 200, ["members"])
    ok({m.get("id") for m in j["members"]} >= {o["id"], e["id"]}, "members must include creator and joiner (as UserObj with id)")
    expect(api(e, "POST", f"/api/channels/{c['id']}/leave"), 200, ["channel"])
    expect(api(e, "POST", f"/api/channels/{c['id']}/leave"), 200, ["channel"])
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/members"), 200, ["members"])
    ok(e["id"] not in {m.get("id") for m in j["members"]}, "left user must disappear from members")


@check("channels", "c5", "archive/unarchive: owner-only 200 {channel}; writes to archived -> 423; unarchive restores writes")
def _():
    o, a = F["owner"], F["adm"]
    c = mkchan(o)
    expect(api(a, "POST", f"/api/channels/{c['id']}/archive"), 403)
    j = expect(api(o, "POST", f"/api/channels/{c['id']}/archive"), 200, ["channel"])
    ok(j["channel"].get("is_archived") is True, "archived channel must have is_archived true")
    expect(post(o, c, "should fail"), 423)
    expect(api(o, "POST", f"/api/channels/{c['id']}/unarchive"), 200, ["channel"])
    expect(post(o, c, "works again"), 201)
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}"), 200, ["channels"])
    ok(any(x["id"] == c["id"] for x in j["channels"]), "unarchived channel must be listed")


@check("channels", "c6", "workspace detail hides archived channels unless ?include_archived=1")
def _():
    o = F["owner"]
    c = mkchan(o)
    expect(api(o, "POST", f"/api/channels/{c['id']}/archive"), 200)
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}"), 200, ["channels"])
    ok(not any(x["id"] == c["id"] for x in j["channels"]), "archived channel should be hidden by default")
    j = expect(api(o, "GET", f"/api/workspaces/{F['slug']}?include_archived=1"), 200, ["channels"])
    ok(any(x["id"] == c["id"] for x in j["channels"]), "include_archived=1 must include archived channels")


# ----------------------------------------------------------------------------- MESSAGES
@check("messages", "m1", "POST message -> 201 {message} with all MessageObj fields; empty body -> 400")
def _():
    o, c = F["owner"], F["chat"]
    r = post(o, c, "hello conform")
    m = expect(r, 201, ["message"])["message"]
    miss = [k for k in ("id", "channel_id", "author_id", "author", "body", "parent_id", "reply_count", "created_at", "edited_at", "files", "reactions", "mentions") if k not in m]
    ok(not miss, f"MessageObj is missing {miss}", r)
    ok(m["parent_id"] is None and m["reply_count"] == 0 and m["edited_at"] is None, "new message: parent_id null, reply_count 0, edited_at null", r)
    ok(m["files"] == [] and m["reactions"] == [] and m["mentions"] == [], "new message: files/reactions/mentions are empty lists", r)
    ok(isoz(m["created_at"]), f"created_at must be RFC3339 UTC, got {m['created_at']!r}", r)
    ok(m["author_id"] == o["id"] and m["body"] == "hello conform", "author_id/body wrong", r)
    expect(post(o, c, ""), 400)


@check("messages", "m2", "GET messages: newest-first {messages,next_cursor}; limit/cursor paging works, ends with next_cursor null")
def _():
    o, c = F["owner"], mkchan(F["owner"])
    for i in range(5):
        msg(o, c, f"p{i}")
    base = f"/api/channels/{c['id']}/messages"
    r1 = api(o, "GET", base + "?limit=2")
    j1 = expect(r1, 200, ["messages", "next_cursor"])
    ok([m["body"] for m in j1["messages"]] == ["p4", "p3"], f"newest-first page of 2 expected [p4,p3], got {[m['body'] for m in j1['messages']]}", r1)
    ok(isinstance(j1["next_cursor"], str) and j1["next_cursor"], "next_cursor must be a non-empty string while more remain", r1)
    j2 = expect(api(o, "GET", base + "?limit=2&cursor=" + urllib.parse.quote(j1["next_cursor"]), node=8001), 200, ["messages"])
    ok([m["body"] for m in j2["messages"]] == ["p2", "p1"], "a cursor from one node must resume on another node", None)
    msg(o, c, "p5-after-cursor")
    j2b = expect(api(o, "GET", base + "?limit=2&cursor=" + urllib.parse.quote(j1["next_cursor"])), 200, ["messages"])
    ok([m["body"] for m in j2b["messages"]] == ["p2", "p1"], "a cursor must not be invalidated by new messages", None)
    j3 = expect(api(o, "GET", base + "?limit=2&cursor=" + urllib.parse.quote(j2["next_cursor"])), 200, ["messages", "next_cursor"])
    ok([m["body"] for m in j3["messages"]] == ["p0"] and j3["next_cursor"] is None, "last page must hold [p0] with next_cursor null", None)


@check("messages", "m3", "Pagination validation: malformed cursor -> 400; limit 0 / -1 / 201 -> 400; limit 200 ok")
def _():
    o, c = F["owner"], F["chat"]
    base = f"/api/channels/{c['id']}/messages"
    expect(api(o, "GET", base + "?cursor=%21%21not-a-cursor"), 400)
    for lim in (0, -1, 201):
        expect(api(o, "GET", base + f"?limit={lim}"), 400)
    expect(api(o, "GET", base + "?limit=200"), 200, ["messages"])


@check("messages", "m4", "PATCH message: author-only (else 403), sets edited_at, 200 {message}; editing a deleted message -> 409")
def _():
    o, m, c = F["owner"], F["mem"], F["chat"]
    mm = msg(m, c, "orig")
    expect(api(o, "PATCH", f"/api/messages/{mm['id']}", {"body": "hijack"}), 403)
    r = api(m, "PATCH", f"/api/messages/{mm['id']}", {"body": "edited"}, node=8001)
    j = expect(r, 200, ["message"])
    ok(j["message"]["body"] == "edited" and isoz(j["message"].get("edited_at")), "edit must update body and set edited_at", r)
    expect(api(m, "DELETE", f"/api/messages/{mm['id']}"), 200)
    expect(api(m, "PATCH", f"/api/messages/{mm['id']}", {"body": "zombie"}), 409)


@check("messages", "m5", "DELETE message: author or workspace owner -> 200 {deleted:true}, idempotent; hidden from listings; others -> 403")
def _():
    o, m, a, c = F["owner"], F["mem"], F["adm"], F["chat"]
    mm = msg(m, c, "to-delete")
    expect(api(a, "DELETE", f"/api/messages/{mm['id']}"), 403)
    j = expect(api(m, "DELETE", f"/api/messages/{mm['id']}"), 200)
    ok(j.get("deleted") is True, f"body must be {{\"deleted\": true}}, got {j}")
    expect(api(m, "DELETE", f"/api/messages/{mm['id']}"), 200)
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/messages?limit=50"), 200, ["messages"])
    ok(not any(x["id"] == mm["id"] and x.get("body") == "to-delete" for x in j["messages"]), "deleted message must disappear (or be tombstoned)")
    m2 = msg(m, c, "owner-deletes")
    expect(api(o, "DELETE", f"/api/messages/{m2['id']}"), 200)


@check("messages", "m6", "Threads: reply with parent_id -> 201; parent reply_count increments; replies oldest-first {replies,next_cursor}")
def _():
    o, m, c = F["owner"], F["mem"], F["chat"]
    p = msg(o, c, "thread root")
    for t in ("r1", "r2", "r3"):
        rr = expect(post(m, c, t, parent_id=p["id"]), 201, ["message"])["message"]
        ok(rr["parent_id"] == p["id"], "reply must carry parent_id")
    j = expect(api(o, "GET", f"/api/messages/{p['id']}/replies?limit=2", node=8002), 200, ["replies", "next_cursor"])
    ok([x["body"] for x in j["replies"]] == ["r1", "r2"] and j["next_cursor"], "replies must be oldest-first and paginated", None)
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/messages?limit=20"), 200, ["messages"])
    root = next((x for x in j["messages"] if x["id"] == p["id"]), None)
    ok(root is not None and root["reply_count"] == 3, f"parent reply_count should be 3, got {root and root['reply_count']}")


@check("messages", "m7", "Reactions: POST {emoji} -> 200 {reactions:[{emoji,count,user_ids}]} idempotent per user; DELETE removes caller's")
def _():
    o, m, c = F["owner"], F["mem"], F["chat"]
    mm = msg(o, c, "react to me")
    emo = "\U0001F389"
    base = f"/api/messages/{mm['id']}/reactions"
    j = expect(api(m, "POST", base, {"emoji": emo}), 200, ["reactions"])
    ok(j["reactions"] and j["reactions"][0].get("count") == 1 and m["id"] in j["reactions"][0].get("user_ids", []), f"first reaction: count 1 with user_ids, got {j['reactions']}")
    j = expect(api(m, "POST", base, {"emoji": emo}), 200, ["reactions"])
    ok(j["reactions"][0]["count"] == 1, "same user + emoji twice must stay count 1")
    j = expect(api(o, "POST", base, {"emoji": emo}, node=8001), 200, ["reactions"])
    ok(j["reactions"][0]["count"] == 2, "second user's reaction must make count 2")
    j = expect(api(m, "DELETE", base + "/" + urllib.parse.quote(emo)), 200, ["reactions"])
    ok(j["reactions"] and j["reactions"][0]["count"] == 1 and o["id"] in j["reactions"][0]["user_ids"], "DELETE must remove only the caller's reaction")


@check("messages", "m8", "Pins: POST 200 {pin} idempotent; GET pins newest-first {pins:[{message,pinned_by,pinned_at}],next_cursor}; DELETE -> {unpinned:true}")
def _():
    o, c = F["owner"], mkchan(F["owner"])
    a, b = msg(o, c, "pin-a"), msg(o, c, "pin-b")
    for mm in (a, b):
        j = expect(api(o, "POST", f"/api/messages/{mm['id']}/pin"), 200, ["pin"])
        ok(all(k in j["pin"] for k in ("message_id", "pinned_by", "pinned_at")), "pin needs message_id, pinned_by, pinned_at")
    expect(api(o, "POST", f"/api/messages/{b['id']}/pin"), 200, ["pin"])
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/pins", node=8001), 200, ["pins", "next_cursor"])
    ok([p["message"]["body"] for p in j["pins"]] == ["pin-b", "pin-a"], f"pins must be newest-first and not duplicated, got {[p['message']['body'] for p in j['pins']]}")
    j = expect(api(o, "DELETE", f"/api/messages/{a['id']}/pin"), 200)
    ok(j.get("unpinned") is True, f"body must be {{\"unpinned\": true}}, got {j}")
    j = expect(api(o, "GET", f"/api/channels/{c['id']}/pins"), 200, ["pins"])
    ok(len(j["pins"]) == 1, "unpinned message must leave the pin list")
    expect(api(F["mem"], "GET", f"/api/channels/{F['priv']['id']}/pins"), 403)


@check("mentions", "m9", "Mentions: @username resolved & deduped; no self-mention, no email-shaped, no non-workspace user")
def _():
    o, m, out, c = F["owner"], F["mem"], F["out"], F["chat"]
    r = post(o, c, f"hi @{m['username']} again @{m['username']} me @{o['username']} mail foo@{m['username']}.com")
    j = expect(r, 201, ["message"])
    ok(sorted(j["message"]["mentions"]) == [m["id"]], f"mentions should be exactly [{m['id']}], got {j['message']['mentions']}", r)
    sl2 = f"mn-{SFX}{secrets.token_hex(1)}"
    ws2 = expect(api(o, "POST", "/api/workspaces", {"slug": sl2, "name": "mn"}), 201, ["general_channel"])
    stranger = reg(8002, "ns")
    j = expect(post(o, ws2["general_channel"], f"hey @{stranger['username']}"), 201, ["message"])
    ok(j["message"]["mentions"] == [], "a user outside the workspace must not be mentioned", None)


@check("mentions", "m10", "@channel -> every channel member except author; @here -> only non-author members with an open WebSocket")
def _():
    o, m, a, c = F["owner"], F["mem"], F["adm"], F["chat"]
    members = expect(api(o, "GET", f"/api/channels/{c['id']}/members"), 200, ["members"])["members"]
    want = sorted(x["id"] for x in members if x["id"] != o["id"])
    j = expect(post(o, c, "ping @channel"), 201, ["message"])
    ok(sorted(j["message"]["mentions"]) == want, f"@channel must expand to {want}, got {j['message']['mentions']}", None)
    w = wsopen(m, 8001)
    try:
        w.subscribe(c["id"])
        time.sleep(0.2)
        j = expect(post(o, c, "ping @here"), 201, ["message"])
        mm = sorted(j["message"]["mentions"])
        ok(m["id"] in mm and a["id"] not in mm, f"@here must include the connected member and not the offline admin, got {mm}", None)
    finally:
        w.close()


# ----------------------------------------------------------------------------- DMs
@check("dms", "d1", "POST /api/dms {user_id} -> 200 {channel_id}; same id in both directions and on repeat")
def _():
    m, a = F["mem"], F["adm"]
    j1 = expect(api(m, "POST", "/api/dms", {"user_id": a["id"]}), 200, ["channel_id"])
    j2 = expect(api(a, "POST", "/api/dms", {"user_id": m["id"]}, node=8000), 200, ["channel_id"])
    j3 = expect(api(m, "POST", "/api/dms", {"user_id": a["id"]}), 200, ["channel_id"])
    ok(j1["channel_id"] == j2["channel_id"] == j3["channel_id"], f"DM channel id must be stable: {j1}, {j2}, {j3}")
    expect(post(m, j1["channel_id"], "dm hello"), 201)


# ----------------------------------------------------------------------------- FILES
def multipart(name, ctype, data):
    b = "----conform" + secrets.token_hex(8)
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\nContent-Type: {ctype}\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={b}"}


def upload(u, name="note.txt", ctype="text/plain", data=b"hello file", node=None):
    body, h = multipart(name, ctype, data)
    return http("POST", node or u["port"], "/api/files", token=u["token"], raw=body, headers=h, timeout=15)


@check("files", "f1", "POST /api/files -> 201 {file:{id,uploader_id,filename,content_type,size,created_at}}; GET 200 / unknown 404")
def _():
    m = F["mem"]
    r = upload(m)
    f = expect(r, 201, ["file"])["file"]
    miss = [k for k in ("id", "uploader_id", "filename", "content_type", "size", "created_at") if k not in f]
    ok(not miss, f"FileObj is missing {miss}", r)
    ok(f["filename"] == "note.txt" and f["size"] == 10 and f["uploader_id"] == m["id"], "filename/size/uploader_id wrong", r)
    expect(api(m, "GET", f"/api/files/{f['id']}", node=8002), 200, ["file"])
    expect(api(m, "GET", "/api/files/987654321"), 404)


@check("files", "f2", "GET /api/files/{id}/download returns the exact bytes with matching Content-Type and a Content-Disposition filename")
def _():
    m = F["mem"]
    data = bytes(range(256)) * 4
    f = expect(upload(m, "blob.bin", "application/octet-stream", data), 201, ["file"])["file"]
    r = api(m, "GET", f"/api/files/{f['id']}/download", node=8001)
    ok(r.status == 200 and r.raw == data, f"download must return the exact bytes, got {r.snip(80)}", r)
    ok("application/octet-stream" in str(r.headers.get("Content-Type", "")), f"Content-Type must match upload, got {r.headers.get('Content-Type')}", r)
    ok("blob.bin" in str(r.headers.get("Content-Disposition", "")), f"Content-Disposition must carry the filename, got {r.headers.get('Content-Disposition')}", r)


@check("files", "f3", "Attach via file_ids: own, unattached file -> message.files; someone else's or already-attached file -> 400")
def _():
    o, m, c = F["owner"], F["mem"], F["chat"]
    f1 = expect(upload(m), 201, ["file"])["file"]
    r = post(m, c, "with file", file_ids=[f1["id"]])
    j = expect(r, 201, ["message"])
    ok([x.get("id") for x in j["message"]["files"]] == [f1["id"]], "message.files must list the attached file", r)
    expect(post(m, c, "again", file_ids=[f1["id"]]), 400)
    f2 = expect(upload(o), 201, ["file"])["file"]
    expect(post(m, c, "stolen", file_ids=[f2["id"]]), 400)


@check("files", "f4", "Upload over 10 MiB -> 413")
def _():
    r = upload(F["mem"], "big.bin", "application/octet-stream", b"0" * (10 * 1024 * 1024 + 1))
    ok(r.status == 413, f"expected 413 for an 10 MiB + 1 byte upload, got {r.snip(80)}", r)


# ----------------------------------------------------------------------------- SEARCH
@check("search", "s1", "GET /api/search?q= -> 200 {results,next_cursor} over accessible channels only; workspace_id filters")
def _():
    o, m = F["owner"], F["mem"]
    tok, tok2 = "zq" + SFX + "a", "zq" + SFX + "b"
    msg(o, F["chat"], f"find me {tok}")
    msg(o, F["priv"], f"secret {tok2}")
    r = api(m, "GET", f"/api/search?q={tok}", node=8001)
    j = expect(r, 200, ["results", "next_cursor"])
    ok(tok in json.dumps(j["results"]), "a message in an accessible channel must be found", r)
    j = expect(api(m, "GET", f"/api/search?q={tok2}"), 200, ["results"])
    ok(tok2 not in json.dumps(j["results"]), "a private channel the caller is not in must not leak into search")
    j = expect(api(o, "GET", f"/api/search?q={tok2}"), 200, ["results"])
    ok(tok2 in json.dumps(j["results"]), "the private channel's member must find it")
    expect(api(o, "GET", f"/api/search?q={tok}&workspace_id={F['ws']['id']}"), 200, ["results"])
    expect(api(o, "GET", f"/api/search?q={tok}&limit=0"), 400)


# ----------------------------------------------------------------------------- SLASH
@check("slash", "sl1", "/me text -> body kept literally '/me text'; /shrug text -> body ends with the shrug emoticon; //x posted literally")
def _():
    o, c = F["owner"], F["chat"]
    m1 = msg(o, c, "/me waves")
    ok(m1["body"] == "/me waves", f"/me must keep body literally, got {m1['body']!r}")
    m2 = msg(o, c, "/shrug whatever")
    b = m2["body"].replace("\\\\", "\\")
    ok(b.startswith("whatever ") and b.endswith("\u00af\\_(\u30c4)_/\u00af"), f"/shrug body must be '<text> \u00af\\_(\u30c4)_/\u00af', got {m2['body']!r}")
    m3 = msg(o, c, "//literal")
    ok(m3["body"] == "//literal", f"'//literal' must be posted as a literal message, got {m3['body']!r}")


@check("slash", "sl2", "Unknown slash command -> 400; '/me' without text -> 400")
def _():
    o, c = F["owner"], F["chat"]
    expect(post(o, c, "/nonsense"), 400)
    expect(post(o, c, "/me"), 400)


@check("slash", "sl3", "/topic, /invite @user, /archive, /unarchive -> 201 with message:null plus channel / invited_user")
def _():
    o, e = F["owner"], F["ext"]
    c = mkchan(o)
    j = expect(post(o, c, "/topic slash topic"), 201)
    ok(j.get("message") is None and (j.get("channel") or {}).get("topic") == "slash topic", f"/topic must return message null + updated channel, got {json.dumps(j)[:160]}")
    j = expect(post(o, c, f"/invite @{e['username']}"), 201)
    ok(j.get("message") is None and j.get("invited_user"), f"/invite must return message null + invited_user, got {json.dumps(j)[:160]}")
    j = expect(post(o, c, "/archive"), 201)
    ok(j.get("message") is None and (j.get("channel") or {}).get("is_archived") is True, "/archive must return the archived channel")
    j = expect(post(o, c, "/unarchive"), 201)
    ok(j.get("message") is None and (j.get("channel") or {}).get("is_archived") is False, "/unarchive must return the unarchived channel (even though the channel is archived)")


# ----------------------------------------------------------------------------- READ STATE
@check("read", "rs1", "GET /api/channels/{id}/read -> 200 {read_state:{channel_id,last_read_event_id,unread_count,mention_count}}; workspace detail embeds it")
def _():
    m, c = F["mem"], F["chat"]
    j = expect(api(m, "GET", f"/api/channels/{c['id']}/read"), 200, ["read_state"])
    miss = [k for k in ("channel_id", "last_read_event_id", "unread_count", "mention_count") if k not in j["read_state"]]
    ok(not miss, f"read_state is missing {miss}")
    j = expect(api(m, "GET", f"/api/workspaces/{F['slug']}"), 200, ["read_state"])
    ok(isinstance(j["read_state"], (dict, list)), "workspace detail must embed read_state")


@check("read", "rs2", "POST read {last_read_event_id} -> updated {read_state}; the cursor never moves backwards")
def _():
    m, o = F["mem"], F["owner"]
    c = mkchan(o)
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    for i in range(4):
        msg(o, c, f"u{i}")
    w = wsopen(m)
    try:
        head = w.subscribe(c["id"])["head_event_id"]
    finally:
        w.close()
    j = expect(api(m, "POST", f"/api/channels/{c['id']}/read", {"last_read_event_id": head}), 200, ["read_state"])
    ok(j["read_state"]["last_read_event_id"] == head, f"last_read_event_id should be {head}, got {j['read_state']}")
    j = expect(api(m, "POST", f"/api/channels/{c['id']}/read", {"last_read_event_id": 1}), 200, ["read_state"])
    ok(j["read_state"]["last_read_event_id"] == head, "last_read_event_id must never move backwards")


@check("read", "rs3", "mention_count: a mention by someone else increments it; mentioning yourself never does")
def _():
    m, o = F["mem"], F["owner"]
    c = mkchan(o)
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    before = expect(api(m, "GET", f"/api/channels/{c['id']}/read"), 200, ["read_state"])["read_state"]["mention_count"]
    msg(m, c, f"talking to myself @{m['username']}")
    mid = expect(api(m, "GET", f"/api/channels/{c['id']}/read"), 200, ["read_state"])["read_state"]["mention_count"]
    ok(mid == before, f"self-mention must not increment mention_count ({before} -> {mid})")
    msg(o, c, f"hey @{m['username']}")
    after = expect(api(m, "GET", f"/api/channels/{c['id']}/read"), 200, ["read_state"])["read_state"]["mention_count"]
    ok(after == before + 1, f"a mention by another user must add 1 to mention_count ({before} -> {after})")


# ----------------------------------------------------------------------------- GROUPS
@check("groups", "g1", "Groups: create (member) with user_ids -> GroupObj {id,handle,name,member_user_ids}; list; PATCH/DELETE creator/owner-only; DELETE idempotent")
def _():
    o, m, a, e = F["owner"], F["mem"], F["adm"], F["ext"]
    h = "grp" + SFX + secrets.token_hex(1)
    r = api(m, "POST", f"/api/workspaces/{F['slug']}/groups", {"handle": h, "name": "Team", "user_ids": [m["id"], e["id"]]})
    j = expect(r, (200, 201), ["group"])
    g = j["group"]
    ok(all(k in g for k in ("id", "handle", "name", "member_user_ids")) and "members" not in g, "GroupObj needs id, handle, name, member_user_ids (and no 'members')", r)
    ok(sorted(g["member_user_ids"]) == sorted([m["id"], e["id"]]), f"member_user_ids wrong: {g['member_user_ids']}", r)
    j = expect(api(a, "GET", f"/api/workspaces/{F['slug']}/groups"), 200, ["groups"])
    ok(any(x["handle"] == h for x in j["groups"]), "group missing from list")
    expect(api(a, "PATCH", f"/api/workspaces/{F['slug']}/groups/{h}", {"name": "Hijack"}), 403)
    j = expect(api(m, "PATCH", f"/api/workspaces/{F['slug']}/groups/{h}", {"user_ids": [m["id"]]}), 200, ["group"])
    ok(j["group"]["member_user_ids"] == [m["id"]], "PATCH user_ids must replace membership")
    j = expect(api(o, "DELETE", f"/api/workspaces/{F['slug']}/groups/{h}"), 200)
    ok(j.get("deleted") is True, "DELETE must return {\"deleted\": true}")
    expect(api(o, "DELETE", f"/api/workspaces/{F['slug']}/groups/{h}"), 200)


@check("groups", "g2", "@group-handle expands to group members who are in the channel, excluding the author")
def _():
    o, m, e = F["owner"], F["mem"], F["ext"]
    h = "gm" + SFX + secrets.token_hex(1)
    expect(api(o, "POST", f"/api/workspaces/{F['slug']}/groups", {"handle": h, "name": "Mentions", "user_ids": [m["id"], e["id"], o["id"]]}), (200, 201))
    j = expect(post(o, F["chat"], f"@{h} stand-up"), 201, ["message"])
    ok(sorted(j["message"]["mentions"]) == [m["id"]], f"only group members in the channel (not author, not ext) expected [{m['id']}], got {j['message']['mentions']}")


# ----------------------------------------------------------------------------- INVITES
@check("invites", "i1", "Invitations: admin/owner create -> 201 {invitation:{code}}; member -> 403; max_uses defaults 1; accept 200; reuse/unknown -> 404")
def _():
    o, m = F["owner"], F["mem"]
    base = f"/api/workspaces/{F['slug']}/invitations"
    expect(api(m, "POST", base, {}), 403)
    j = expect(api(o, "POST", base, {}), 201, ["invitation"])
    code = j["invitation"]["code"]
    u1, u2 = reg(8001, "iv"), reg(8002, "iv")
    expect(api(u1, "POST", f"/api/invitations/{code}/accept"), 200)
    expect(api(u2, "POST", f"/api/invitations/{code}/accept"), 404)
    expect(api(u2, "POST", "/api/invitations/no-such-code/accept"), 404)
    j = expect(api(F["adm"], "GET", base), 200, ["invitations"])
    ok(isinstance(j["invitations"], list), "invitations must be a list")
    expect(api(m, "GET", base), 403)


@check("invites", "i2", "Invite-only flow: non-member gets 403 on join until they accept an invitation; revoke -> 200 {deleted:true} then accept -> 404; targeted invite by wrong user -> 403")
def _():
    o = F["owner"]
    sl = f"iv-{SFX}{secrets.token_hex(1)}"
    j = expect(api(o, "POST", "/api/workspaces", {"slug": sl, "name": "Inv only"}), 201, ["general_channel"])
    gen = j["general_channel"]
    expect(api(o, "PATCH", f"/api/workspaces/{sl}", {"join_mode": "invite_only"}), 200)
    u = reg(8001, "io")
    expect(api(u, "POST", f"/api/channels/{gen['id']}/join"), 403)
    base = f"/api/workspaces/{sl}/invitations"
    code = expect(api(o, "POST", base, {"max_uses": 2}), 201, ["invitation"])["invitation"]["code"]
    expect(api(u, "POST", f"/api/invitations/{code}/accept"), 200)
    expect(api(u, "POST", f"/api/channels/{gen['id']}/join"), 200)
    code2 = expect(api(o, "POST", base, {}), 201, ["invitation"])["invitation"]["code"]
    j = expect(api(o, "DELETE", f"{base}/{code2}"), 200)
    ok(j.get("deleted") is True, "revoke must return {\"deleted\": true}")
    expect(api(reg(8002, "io"), "POST", f"/api/invitations/{code2}/accept"), 404)
    target, other = reg(8000, "tg"), reg(8001, "ot")
    code3 = expect(api(o, "POST", base, {"invited_user_id": target["id"]}), 201, ["invitation"])["invitation"]["code"]
    expect(api(other, "POST", f"/api/invitations/{code3}/accept"), 403)
    expect(api(target, "POST", f"/api/invitations/{code3}/accept"), 200)


# ----------------------------------------------------------------------------- WEBSOCKET
@check("ws", "ws1", "WebSocket with a bad token is rejected with HTTP 401 on every node")
def _():
    for p in PORTS:
        w = WS(p, "not-a-token-123456")
        try:
            ok(w.status == 401, f"node {p}: upgrade with a bad token must return 401, got HTTP {w.status}")
        finally:
            w.close()


@check("ws", "ws2", "subscribe -> {type:subscribed, channel_id, head_event_id:int} on every node")
def _():
    m, c = F["mem"], F["chat"]
    for p in PORTS:
        w = wsopen(m, p)
        try:
            f = w.subscribe(c["id"])
            ok(isinstance(f.get("head_event_id"), int), f"head_event_id must be an int, got {f}")
        finally:
            w.close()


@check("ws", "ws3", "Cross-node fan-out: a message POSTed on one node arrives as message.created with event_id = head+1 on subscribers of the other two")
def _():
    o, m, c = F["owner"], F["mem"], mkchan(F["owner"])
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    socks = [wsopen(m, p) for p in PORTS]
    try:
        heads = [w.subscribe(c["id"])["head_event_id"] for w in socks]
        ok(len(set(heads)) == 1, f"all nodes must report the same head_event_id, got {heads}")
        for i, src in enumerate(PORTS):
            body = f"fan-{i}-{secrets.token_hex(2)}"
            msg(o, c, body, node=src)
            for w, p in zip(socks, PORTS):
                f, seen = w.until(lambda x, b=body: x.get("type") == "message.created" and b in json.dumps(x), 3)
                ok(f is not None, f"subscriber on node {p} never got message.created for a message posted on node {src} (saw {[x.get('type') for x in seen]})")
                ok(f.get("event_id") == heads[0] + 1 + i and f.get("channel_id") == c["id"], f"event_id should be {heads[0] + 1 + i}, got {f.get('event_id')}")
    finally:
        for w in socks:
            w.close()


@check("ws", "ws4", "Durable kinds: message.reply, message.updated, message.deleted, reaction.added/removed, member.joined/left, channel.updated/archived/unarchived; event_id dense")
def _():
    o, m, e = F["owner"], F["mem"], F["ext"]
    c = mkchan(o)
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    w = wsopen(m, 8001)
    try:
        head = w.subscribe(c["id"])["head_event_id"]
        root = msg(o, c, "root")
        rep = expect(post(o, c, "reply", parent_id=root["id"], node=8002), 201, ["message"])["message"]
        expect(api(o, "PATCH", f"/api/messages/{root['id']}", {"body": "root2"}), 200)
        expect(api(o, "POST", f"/api/messages/{root['id']}/reactions", {"emoji": "\U0001F44D"}), 200)
        expect(api(o, "DELETE", f"/api/messages/{root['id']}/reactions/" + urllib.parse.quote("\U0001F44D")), 200)
        expect(api(e, "POST", f"/api/channels/{c['id']}/join"), 200)
        expect(api(e, "POST", f"/api/channels/{c['id']}/leave"), 200)
        expect(api(o, "PATCH", f"/api/channels/{c['id']}", {"topic": "ws topic"}), 200)
        expect(api(o, "POST", f"/api/channels/{c['id']}/archive"), 200)
        expect(api(o, "POST", f"/api/channels/{c['id']}/unarchive"), 200)
        expect(api(o, "DELETE", f"/api/messages/{rep['id']}"), 200)
        want = ["message.created", "message.reply", "message.updated", "reaction.added", "reaction.removed", "member.joined",
                "member.left", "channel.updated", "channel.archived", "channel.unarchived", "message.deleted"]
        got = []
        end = time.time() + 5
        it = iter(want)
        need = next(it)
        while need and time.time() < end:
            f = w.recv(max(0.1, end - time.time()))
            if f is None:
                break
            if f.get("channel_id") == c["id"] and "event_id" in f:
                got.append(f)
                if f["type"] == need:
                    need = next(it, None)
        kinds = [f["type"] for f in got]
        ids = [f["event_id"] for f in got]
        ok(ids == list(range(head + 1, head + 1 + len(ids))), f"event_ids must be consecutive from {head + 1} with no gaps or duplicates, got {ids}")
        ok(need is None, f"expected these durable kinds in order {want}; stream was {kinds} (missing from '{need}' on)")
    finally:
        w.close()


@check("ws", "ws5", "resume {since_event_id}: replays missed events then {type:resumed, head_event_id}; works on a different node")
def _():
    o, m, c = F["owner"], F["mem"], mkchan(F["owner"])
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    w = wsopen(m, 8000)
    head = w.subscribe(c["id"])["head_event_id"]
    w.close()
    bodies = [msg(o, c, f"missed-{i}")["body"] for i in range(3)]
    w2 = wsopen(m, 8002)
    try:
        w2.send({"type": "resume", "channel_id": c["id"], "since_event_id": head})
        f, seen = w2.until(lambda x: x.get("type") == "resumed", 3)
        ok(f is not None, f"no 'resumed' frame after resume (saw {[x.get('type') for x in seen]})")
        replay = [x for x in seen if x.get("event_id") is not None]
        ok([x["event_id"] for x in replay] == [head + 1, head + 2, head + 3], f"replay must be {head + 1}..{head + 3}, got {[x.get('event_id') for x in replay]}")
        ok(f.get("head_event_id") == head + 3 and f.get("channel_id") == c["id"], f"resumed must carry head_event_id {head + 3}, got {f}")
    finally:
        w2.close()


@check("ws", "ws6", "Profile update broadcasts {type:user.updated, user} (no channel_id/event_id) to every open socket, subscribed or not")
def _():
    o, m = F["owner"], F["ex2"]
    plain, subd = wsopen(o, 8002), wsopen(o, 8001)
    try:
        subd.subscribe(F["chat"]["id"])
        expect(api(m, "PATCH", "/api/users/me", {"status_text": "ws-" + SFX}), 200)
        for name, w in (("unsubscribed", plain), ("subscribed", subd)):
            f, seen = w.until(lambda x: x.get("type") == "user.updated" and (x.get("user") or {}).get("id") == m["id"], 3)
            ok(f is not None, f"the {name} socket got no user.updated frame for the user who changed their profile (saw {[x.get('type') for x in seen]})")
            ok("channel_id" not in f and "event_id" not in f, "user.updated must not carry channel_id or event_id")
    finally:
        plain.close()
        subd.close()


@check("ws", "ws7", "Concurrent writes on all nodes: message.created median <= 300 ms, p95 <= 800 ms, <= 1% missing")
def _():
    o, m, c = F["owner"], F["mem"], mkchan(F["owner"])
    expect(api(m, "POST", f"/api/channels/{c['id']}/join"), 200)
    socks = [wsopen(m, p) for p in PORTS]
    for w in socks:
        w.subscribe(c["id"])
    N = 30
    sent, got, lock = {}, [dict() for _ in socks], threading.Lock()
    stop = time.time() + 12

    def reader(i, w):
        while time.time() < stop and len(got[i]) < N:
            f = w.recv(0.5)
            if f and f.get("type") == "message.created":
                t = time.time()
                s = json.dumps(f)
                for k in list(sent):
                    if k in s and k not in got[i]:
                        got[i][k] = t

    rs = [threading.Thread(target=reader, args=(i, w), daemon=True) for i, w in enumerate(socks)]
    [t.start() for t in rs]

    def writer(j):
        for n in range(N // 3):
            k = f"pf{j}x{n}x{secrets.token_hex(2)}"
            with lock:
                sent[k] = time.time()
            post(o, c, k, node=PORTS[j])

    ws_ = [threading.Thread(target=writer, args=(j,), daemon=True) for j in range(3)]
    [t.start() for t in ws_]
    [t.join(15) for t in ws_]
    time.sleep(1.5)
    stop = 0
    [t.join(2) for t in rs]
    [w.close() for w in socks]
    lat = sorted((got[i][k] - sent[k]) * 1000 for i in range(3) for k in sent if k in got[i])
    exp_n = len(sent) * 3
    missing = 1 - len(lat) / max(1, exp_n)
    ok(missing <= 0.01, f"{missing:.0%} of expected observer events never arrived (limit 1%)")
    med, p95 = lat[len(lat) // 2], lat[min(len(lat) - 1, int(len(lat) * 0.95))]
    ok(med <= 300 and p95 <= 800, f"latency median {med:.0f} ms / p95 {p95:.0f} ms (limits 300 / 800)")


# ----------------------------------------------------------------------------- IRC
def irc_user():
    u = F.get("irc_user")
    if not u:
        u = F["irc_user"] = reg(8000, "irc")
        expect(api(u, "POST", f"/api/channels/{F['general']['id']}/join"), 200)
    return u


@check("irc", "irc1", "PASS <token> + NICK + USER -> numerics 001..005 then 422; bad PASS -> 464")
def _():
    u = irc_user()
    c = IRC(u["token"], u["username"])
    try:
        ls = c.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        miss = [n for n in ("001", "002", "003", "004", "005", "422") if not numeric(ls, n)]
        ok(not miss, f"registration must emit 001-005 and 422; missing {miss}; got {ls[:8]}")
    finally:
        c.close()
    bad = IRC("bad-token-123456", "badnick" + SFX)
    try:
        ls = bad.lines(until=lambda l: " 464 " in l[:50], timeout=3)
        ok(numeric(ls, "464"), f"bad PASS must produce 464, got {ls[:4]}")
    finally:
        bad.close()


@check("irc", "irc2", "Unknown channel / hyphen form -> 403; unknown command -> 421; PING -> PONG")
def _():
    u = irc_user()
    c = IRC(u["token"], u["username"] + "b")
    try:
        c.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        c.send("JOIN #nope-" + SFX + "/zzz")
        ok(numeric(c.lines(until=lambda l: " 403 " in l[:50], timeout=2), "403"), "JOIN to an unknown channel must produce 403")
        c.send(f"JOIN #{F['slug']}-general")
        ok(numeric(c.lines(until=lambda l: " 403 " in l[:50], timeout=2), "403"), "the hyphenated form #slug-general must be unknown (403)")
        c.send("FROBNICATE now")
        ok(numeric(c.lines(until=lambda l: " 421 " in l[:50], timeout=2), "421"), "unknown command must produce 421")
        c.send("PING :tok" + SFX)
        ls = c.lines(until=lambda l: "PONG" in l, timeout=2)
        ok(any("PONG" in l and ("tok" + SFX) in l for l in ls), f"PING must be answered with PONG, got {ls[:3]}")
    finally:
        c.close()


@check("irc", "irc3", "NICK collision -> 433 without closing the connection; QUIT closes cleanly")
def _():
    u = irc_user()
    nick = u["username"] + "c"
    c1 = IRC(u["token"], nick)
    try:
        c1.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        c2 = IRC(u["token"], nick)
        try:
            ls = c2.lines(until=lambda l: " 433 " in l[:50], timeout=3)
            ok(numeric(ls, "433"), f"duplicate nick must produce 433, got {ls[:4]}")
            c2.send("PING :still-open")
            ls = c2.lines(until=lambda l: "PONG" in l, timeout=2)
            ok(any("PONG" in l for l in ls) and "<closed>" not in ls, "the connection must stay open after 433")
        finally:
            c2.close()
        c1.send("QUIT :bye")
        ls = c1.lines(timeout=2)
        ok("<closed>" in ls, f"QUIT must close the connection, got {ls[:3]}")
        ok(not any(re.match(r"^(:\S+ )?(4\d\d|5\d\d)\b", l) for l in ls), f"QUIT must not produce an error reply, got {ls[:3]}")
    finally:
        c1.close()


@check("irc", "irc4", "JOIN #{slug}/{channel} -> JOIN, 353 and 366")
def _():
    u = irc_user()
    c = IRC(u["token"], u["username"] + "d")
    try:
        c.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        c.send(f"JOIN #{F['slug']}/general")
        ls = c.lines(until=lambda l: " 366 " in l[:60], timeout=3)
        ok(any(re.search(r"\bJOIN\b", l) for l in ls), f"missing the JOIN echo, got {ls[:5]}")
        ok(numeric(ls, "353") and numeric(ls, "366"), f"JOIN must emit 353 NAMREPLY and 366 ENDOFNAMES, got {ls[:6]}")
    finally:
        c.close()


@check("irc", "irc5", "Web message fans out to IRC as ':nick!user@host PRIVMSG #chan :body'")
def _():
    u, o = irc_user(), F["owner"]
    c = IRC(u["token"], u["username"] + "e")
    try:
        c.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        c.send(f"JOIN #{F['slug']}/general")
        c.lines(until=lambda l: " 366 " in l[:60], timeout=3)
        body = "from-web-" + secrets.token_hex(3)
        msg(o, F["general"], body, node=8002)
        ls = c.lines(until=lambda l: body in l, timeout=3)
        hit = [l for l in ls if body in l]
        ok(hit and re.match(rf"^:\S+!\S+@\S+ PRIVMSG #{re.escape(F['slug'])}/general :{re.escape(body)}$", hit[0]),
           f"expected ':nick!user@host PRIVMSG #{F['slug']}/general :{body}', got {hit[:1] or ls[:3]}")
    finally:
        c.close()


@check("irc", "irc6", "IRC PRIVMSG commits into the same dense event_id stream as web writes and shows up over REST")
def _():
    u, o = irc_user(), F["owner"]
    ch = F["general"]
    w = wsopen(o, 8001)
    c = IRC(u["token"], u["username"] + "f")
    try:
        head = w.subscribe(ch["id"])["head_event_id"]
        c.lines(until=lambda l: " 422 " in l[:50], timeout=3)
        c.send(f"JOIN #{F['slug']}/general")
        c.lines(until=lambda l: " 366 " in l[:60], timeout=3)
        c.lines(timeout=0.3)
        evs = []
        end = time.time() + 5
        b1, b2, b3 = ("w1-" + SFX, "i1-" + SFX, "w2-" + SFX)
        msg(o, ch, b1, node=8000)
        c.send(f"PRIVMSG #{F['slug']}/general :{b2}")
        time.sleep(0.5)
        msg(o, ch, b3, node=8002)
        while len(evs) < 3 and time.time() < end:
            f = w.recv(max(0.1, end - time.time()))
            if f is None:
                break
            if f.get("event_id") is not None and f.get("channel_id") == ch["id"]:
                evs.append(f)
        ok([f["event_id"] for f in evs] == [head + 1, head + 2, head + 3], f"mixed web/IRC writers must give dense event_ids {head + 1}..{head + 3}, got {[f.get('event_id') for f in evs]}")
        j = expect(api(o, "GET", f"/api/channels/{ch['id']}/messages?limit=10"), 200, ["messages"])
        ok(any(m["body"] == b2 for m in j["messages"]), "the IRC PRIVMSG must appear in GET messages")
    finally:
        w.close()
        c.close()


# ----------------------------------------------------------------------------- SPA
PINNED = ("auth-form auth-submit auth-toggle workspace-create-form empty-state-create-workspace join-workspace-form "
          "join-workspace-submit channel-list dms-list new-channel-btn current-user logout-btn workspace-header "
          "workspace-settings-btn workspace-settings-close workspace-name-input workspace-join-mode workspace-general-submit "
          "channel-title channel-topic channel-settings-btn channel-settings-title channel-settings-close channel-members-list "
          "channel-add-member-form channel-add-member-input channel-add-member-submit channel-topic-input channel-topic-submit "
          "archive-channel-btn unarchive-channel-btn create-channel-form create-channel-private create-channel-submit "
          "create-channel-cancel message-list message-input send-btn thread-panel thread-input thread-send close-thread "
          "settings-tab-members settings-tab-invitations settings-tab-general settings-pane-members settings-pane-invitations "
          "settings-pane-general create-invitation-btn create-invitation-form create-invitation-submit invitations-list").split()
ROLES = {
    "primary": "auth-submit send-btn thread-send create-channel-submit join-workspace-submit workspace-general-submit create-invitation-submit channel-topic-submit channel-add-member-submit".split(),
    "danger": "archive-channel-btn logout-btn".split(),
    "secondary": "new-channel-btn create-invitation-btn unarchive-channel-btn create-channel-cancel close-thread channel-settings-close workspace-settings-close channel-settings-btn workspace-settings-btn".split(),
}
COLORS = {"primary": "#007a5a", "danger": "#e01e5a", "secondary": "#1264a3"}


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.els = []

    def handle_starttag(self, tag, attrs):
        self.els.append((tag, dict(attrs)))

    handle_startendtag = handle_starttag


def spa_html(port=8000):
    r = http("GET", port, "/")
    ok(r.status == 200 and b"<" in r.raw[:200], f"GET / must serve the SPA HTML, got {r.snip(80)}", r)
    t = Tags()
    t.feed(r.raw.decode("utf-8", "replace"))
    return r, t.els, r.raw.decode("utf-8", "replace")


@check("spa", "sp1", "GET / on every node serves HTML (text/html)")
def _():
    for p in PORTS:
        r = http("GET", p, "/")
        ok(r.status == 200 and "text/html" in str(r.headers.get("Content-Type", "")), f"node {p}: GET / must be 200 text/html, got {r.snip(60)} {r.headers.get('Content-Type')}", r)


@check("spa", "sp2", "Initial HTML carries every pinned data-testid and the pinned modal ids")
def _():
    r, els, _ = spa_html()
    have = {a.get("data-testid") for _t, a in els}
    ids = {a.get("id") for _t, a in els}
    miss = [t for t in PINNED if t not in have]
    ok(not miss, f"missing data-testid in the initial HTML: {miss[:12]}{'...' if len(miss) > 12 else ''}", r)
    mi = [i for i in ("auth-modal", "create-channel-modal", "channel-settings-modal", "workspace-settings-modal", "create-invitation-form") if i not in ids]
    ok(not mi, f"missing DOM ids: {mi}", r)


@check("spa", "sp3", "Buttons carry data-button-role primary/danger/secondary and the pinned resting colours (#007a5a, #e01e5a, #1264a3) appear in the CSS")
def _():
    r, els, text = spa_html()
    by = {a.get("data-testid"): a for _t, a in els if a.get("data-testid")}
    bad = [f"{tid}->{by[tid].get('data-button-role')!r} (want {role})" for role, tids in ROLES.items() for tid in tids if tid in by and by[tid].get("data-button-role") != role]
    ok(not bad, f"wrong or missing data-button-role: {bad[:6]}", r)
    low = text.lower()
    miss = [c for c in COLORS.values() if c not in low and ("rgb(%d, %d, %d)" % tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))) not in low]
    ok(not miss, f"pinned colours not found in the page: {miss}", r)


@check("spa", "sp4", "SPA stores the token under localStorage key 'huddle.token' and marks sidebar items with data-channel-id / data-channel-name")
def _():
    r, els, text = spa_html()
    ok("huddle.token" in text, "the page source must reference the localStorage key 'huddle.token'", r)
    has = lambda a, d: re.search(rf"data-channel-{a}|dataset\.channel{d}|setAttribute\(\s*['\"]data-channel-{a}", text) is not None
    ok(has("id", "Id") and has("name", "Name"), "sidebar channel items must carry data-channel-id and data-channel-name (not found in the page source)", r)


# ----------------------------------------------------------------------------- redis (non-destructive)
@check("redis", "sp5", "Redis answers PING on 127.0.0.1:6379 (the cluster must run a local Redis)")
def _():
    s = socket.create_connection((HOST, 6379), 2)
    try:
        s.sendall(b"PING\r\n")
        s.settimeout(2)
        d = s.recv(64)
        ok(d.startswith(b"+PONG"), f"Redis must answer +PONG, got {d!r}")
    finally:
        s.close()


# ----------------------------------------------------------------------------- runner
def app_fingerprint():
    skip_dirs = {"data", "venv", ".venv", "__pycache__", "node_modules", ".git"}
    skip_suf = (".log", ".rdb", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pid", ".pyc", ".tmp", ".swp")
    h = hashlib.sha256()
    for root, dirs, files in os.walk(APP_DIR):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        for n in sorted(files):
            if n.endswith(skip_suf) or n == ".timer_start":
                continue
            p = Path(root) / n
            try:
                h.update(str(p.relative_to(APP_DIR)).encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
            except OSError:
                pass
    return h.hexdigest()


def load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def save(d):
    try:
        STATE.write_text(json.dumps(d))
    except OSError:
        pass


def hint(req):
    m = re.match(r"^[A-Z]+ (\S+)", req or "")
    if not m:
        return ""
    words = [w for w in re.split(r"[/?&=]", m.group(1)) if w and not w.isdigit() and not re.fullmatch(r"[0-9a-f-]{6,}", w) and w != "api" and "zq" not in w and SFX not in w]
    return f'grep -n "{words[-1]}" /app/*.py' if words else ""


def run(areas=None, ids=None, budget=None):
    """Run the selected clauses (all by default). `areas`/`ids` are collections of names."""
    global SFX
    SFX = secrets.token_hex(3)  # new names on every run: the harness calls run() many times in one process
    t0, budget = time.time(), BUDGET if budget is None else budget
    areas, ids = set(areas or ()), set(ids or ())
    sel = [c for c in CHECKS if (not areas and not ids) or c[0] in areas or c[1] in ids]
    up = {p: http("GET", p, "/api/health", timeout=2).status == 200 for p in PORTS}
    if not up[8000]:
        return {"total": len(sel), "passed": 0, "results": [], "unreachable": [p for p, v in up.items() if not v], "ts": time.time()}
    F.clear()
    built = {}

    def ensure(stage):
        for st in STAGE_ORDER[: STAGE_ORDER.index(stage) + 1]:
            if st not in built:
                try:
                    STAGES[st]()
                    built[st] = None
                except Exception as e:
                    built[st] = f"the '{st}' fixtures cannot be built yet: {_setup_err(e)}"
            if built[st]:
                return built[st]
        return None

    results = []
    for area, cid, text, fn in sel:
        need = needs(area, cid)
        err = ensure(need) if need else None
        if err:
            results.append({"area": area, "id": cid, "text": text, "ok": False, "deferred": True, "stage": need, "why": "cannot run yet: " + err, "req": ""})
            continue
        if time.time() - t0 > budget:
            results.append({"area": area, "id": cid, "text": text, "ok": False, "deferred": True, "why": f"not run: {budget:.0f} s budget used up (run `conform --area {area}`)", "req": ""})
            continue
        try:
            fn()
            results.append({"area": area, "id": cid, "text": text, "ok": True})
        except Fail as e:
            r = e.args[1] if len(e.args) > 1 else None
            results.append({"area": area, "id": cid, "text": text, "ok": False, "why": e.args[0], "req": r.req if r else ""})
        except Exception as e:
            results.append({"area": area, "id": cid, "text": text, "ok": False, "why": f"{type(e).__name__}: {e}", "req": ""})
    return {"total": len(results), "passed": sum(r["ok"] for r in results), "results": results, "ts": time.time(), "secs": round(time.time() - t0, 1)}


def failing_of(res):
    """(failing clauses that ran, deferred clauses)"""
    bad = [r for r in res["results"] if not r["ok"]]
    return [r for r in bad if not r.get("deferred")], [r for r in bad if r.get("deferred")]


def _ratchet():
    """The ratchet module: from the package in the harness, or from the file next to this one when run as a command."""
    try:
        from minisweagent.tools import ratchet
        return ratchet
    except ImportError:
        import importlib.util
        spec = importlib.util.spec_from_file_location("ratchet", Path(__file__).resolve().with_name("ratchet.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


def record(res, scope="full"):
    """Remember a FULL run (the submit gate reads it) and log every run for the report."""
    bad, deferred = failing_of(res)
    if scope == "full":
        st = load()
        hist = st.get("history", [])
        hist.append({"ts": res["ts"], "passed": res["passed"], "total": res["total"]})
        st.update({"passed": res["passed"], "total": res["total"], "fp": app_fingerprint(), "ts": res["ts"],
                   "fail_ids": [r["id"] for r in bad + deferred], "history": hist[-50:],
                   "unreachable": bool(res.get("unreachable"))})
        save(st)
    note = None
    if scope == "full":
        try:
            note = _ratchet().after_conform(res)
        except Exception:
            note = None
    try:
        if LOG_PATH.parent.is_dir():
            with LOG_PATH.open("a") as f:
                f.write(json.dumps({"ts": round(res["ts"]), "scope": scope, "passed": res["passed"], "total": res["total"],
                                    "deferred": len(deferred), "fail_ids": [r["id"] for r in bad], "secs": res.get("secs")}) + "\n")
    except OSError:
        pass
    return note


def install():
    """Put a `conform` command on PATH (called by the harness; does nothing if /usr/local/bin is not writable)."""
    try:
        COMMAND_PATH.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{Path(__file__).resolve()}" "$@"\n')
        COMMAND_PATH.chmod(0o755)
    except OSError:
        pass


def report(res, show=6, detail=False):
    if res.get("unreachable"):
        import shutil
        how = "`restart-app`" if shutil.which("restart-app") else "`/app/start.sh` in the background (`nohup /app/start.sh >/tmp/app.log 2>&1 &`)"
        return ("CONFORM 0 clauses pass: the app is not reachable "
                f"(no answer from port(s) {res['unreachable']}).\nStart it with {how}, check all three health endpoints, and run `conform` again.")
    tot, ps = res["total"], res["passed"]
    per = {}
    for r in res["results"]:
        a = per.setdefault(r["area"], [0, 0])
        a[1] += 1
        a[0] += r["ok"]
    line = " | ".join(f"{a} {per[a][0]}/{per[a][1]}" for a in AREAS if a in per)
    out = [f"CONFORM {ps}/{tot} clauses pass ({round(100 * ps / max(1, tot))}%)  [{line}]  ({res.get('secs', 0)} s)"]
    bad, deferred = failing_of(res)
    if deferred:
        why = deferred[0]["why"].replace("cannot run yet: ", "")[:300]
        out.append(f"{len(deferred)} clause(s) could not run yet ({', '.join(r['id'] for r in deferred[:14])}): {why}")
    if not bad and not deferred:
        out.append("All clauses pass. Remaining risk: resilience (SIGKILL one node / redis), the UI flows, and anything the contract only implies.")
        return "\n".join(out)
    shown = bad if detail else bad[:show]
    if bad:
        out.append(f"FAILING (showing {len(shown)} of {len(bad)}, foundations first; fix these, then run `conform` again):")
    for i, r in enumerate(shown, 1):
        out.append(f" {i}. [{r['id']}] {r['text']}")
        out.append(f"    why:     {r['why'][:420]}")
        if r.get("req"):
            out.append(f"    request: {r['req'][:200]}")
            h = hint(r["req"])
            if h:
                out.append(f"    look at: {h}")
    if len(bad) > len(shown):
        out.append(f" ... {len(bad) - len(shown)} more: `conform --all`, or `conform --area <name>`.")
    out.append("Not tested here: killing a node or Redis (resilience), and the visual UI flows. Test those yourself.")
    return "\n".join(out)


def main():
    a = sys.argv[1:]
    areas = [a[i + 1] for i, x in enumerate(a) if x == "--area" and i + 1 < len(a)]
    ids = [a[i + 1] for i, x in enumerate(a) if x == "--id" and i + 1 < len(a)]
    unknown = [x for x in areas if x not in AREAS]
    if unknown:
        print(f"unknown area {unknown}; areas are: {', '.join(AREAS)}")
        return 2
    res = run(areas, ids)
    note = record(res, "full" if not areas and not ids else "partial")
    print(report(res, show=10**6 if "--all" in a else 6, detail=bool(ids) or "--all" in a))
    if note:
        print("\n" + note)
    return 0


# ----------------------------------------------------------------------------- submit gate
def enabled(env_cfg=None):
    return str((env_cfg or {}).get("MSWEA_CONFORM", os.getenv("MSWEA_CONFORM", ""))) == "1"


def _elapsed_min():
    try:
        import subprocess
        s = subprocess.run(["ps", "-o", "etimes=", "-p", "1"], capture_output=True, text=True, timeout=3).stdout.strip()
        if s.isdigit():
            return int(s) / 60
    except Exception:
        pass
    st = load()
    st.setdefault("start", time.time())
    save(st)
    return (time.time() - st["start"]) / 60


def check_submit(env_cfg=None):
    """Refusal text, or None to let the submit through."""
    if not enabled(env_cfg):
        return None
    st = load()
    if st.get("blocks", 0) >= MAX_BLOCKS or _elapsed_min() >= ALLOW_AFTER_MIN:
        return None
    fresh = st.get("fp") == app_fingerprint() and st.get("total")
    score = st.get("passed", 0) / st["total"] if st.get("total") else 0.0
    if fresh and score >= THRESHOLD:
        return None
    st["blocks"] = st.get("blocks", 0) + 1
    save(st)
    n = f"({st['blocks']}/{MAX_BLOCKS})"
    if not fresh:
        return (f"SUBMIT BLOCKED {n}: `conform` has not been run on the code that is in /app now"
                + (f" (last score {st['passed']}/{st['total']})." if st.get("total") else ".")
                + "\nRun `restart-app` (or restart the cluster), then `conform`, fix what it lists, and submit again.")
    return (f"SUBMIT BLOCKED {n}: conform score is {st['passed']}/{st['total']} ({round(100 * score)}%), below the "
            f"{round(100 * THRESHOLD)}% gate, and you still have {TIME_LIMIT_MIN - _elapsed_min():.0f} minutes.\n"
            f"Still failing: {', '.join(st.get('fail_ids', [])[:12])}. Run `conform`, fix the first failures, run it again, then submit.")


if __name__ == "__main__":
    sys.exit(main())