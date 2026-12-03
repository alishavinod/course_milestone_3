"""Scenario for stage B.5 (access, archived channels, replies, mentions and read state). Run by check_b_5.sh."""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from ws import *

R = ["B5.%d" % i for i in range(1, 10)]


def ch_path(cid, rest=""):
    return "/api/channels/%s%s" % (cid, rest)


def read_state(node, cid, token):
    s, b = api("GET", node, ch_path(cid, "/read"), None, token)
    rs = (b or {}).get("read_state") or {}
    return s, rs.get("unread_count"), rs.get("mention_count")


def mark(node, cid, eid, token):
    return api("POST", node, ch_path(cid, "/read"), {"last_read_event_id": eid}, token)[0]


o = mkuser("o"); b = mkuser("b"); c = mkuser("c"); x = mkuser("x"); t = mkuser("t")
if not all([o, b, c, x, t]):
    fail_rest(R, "setup failed: could not register users"); sys.exit()
slug = "b5w%d" % RUN
s, wb = api("POST", 0, "/api/workspaces", {"slug": slug, "name": "B5 Workspace"}, o["token"])
if s != 201:
    fail_rest(R, "setup failed: create workspace returned %s" % s); sys.exit()
gid = wb["general_channel"]["id"]
for u in (b, c):
    api("POST", 0, ch_path(gid, "/join"), {}, u["token"])

# B5.1 targeted invitation by username
s, ib = api("POST", 0, "/api/workspaces/%s/invitations" % slug, {"invited_username": t["name"]}, o["token"])
code = ((ib or {}).get("invitation") or {}).get("code")
if s != 201 or not code:
    rule("B5.1", False, "creating an invitation with invited_username returned %s (want 201 with invitation.code)" % s)
else:
    wrong = api("POST", 1, "/api/invitations/%s/accept" % code, {}, x["token"])[0]
    right = api("POST", 2, "/api/invitations/%s/accept" % code, {}, t["token"])[0]
    rule("B5.1", wrong == 403 and right == 200,
         "an invitation with invited_username: another user accepting got %s (want 403), the named user got %s (want 200)" % (wrong, right))

# B5.2 private channel closed to non-members
s, pb = api("POST", 0, "/api/workspaces/%s/channels" % slug, {"name": "priv-%d" % RUN, "is_private": True}, o["token"])
priv = ((pb or {}).get("channel") or {}).get("id")
if priv is None:
    rule("B5.2", False, "setup: creating a private channel returned %s" % s)
else:
    post(0, priv, "secret %d" % RUN, o["token"])
    rd = api("GET", 1, ch_path(priv, "/messages"), None, b["token"])[0]
    wr = api("POST", 2, ch_path(priv, "/messages"), {"body": "let me in"}, b["token"])[0]
    rule("B5.2", rd == 403 and wr == 403,
         "a workspace member who is not in the private channel: read messages %s, post %s (want 403 each)" % (rd, wr))

# B5.3 outsider cannot post to a public channel
wr = api("POST", 0, ch_path(gid, "/messages"), {"body": "outsider"}, x["token"])[0]
rule("B5.3", wr == 403, "a user who is not in the workspace posts to its #general without joining: got %s (want 403)" % wr)

# B5.4 archived channel is read-only
s, ab = api("POST", 0, "/api/workspaces/%s/channels" % slug, {"name": "arch-%d" % RUN}, o["token"])
arch = ((ab or {}).get("channel") or {}).get("id")
if arch is None:
    rule("B5.4", False, "setup: creating a channel returned %s" % s)
else:
    _, pid = post(0, arch, "parent %d" % RUN, o["token"])
    a = api("POST", 0, ch_path(arch, "/archive"), {}, o["token"])[0]
    rep = api("POST", 0, ch_path(arch, "/messages"), {"body": "late reply", "parent_id": pid}, o["token"])[0]
    top = api("PATCH", 1, ch_path(arch), {"topic": "while archived"}, o["token"])[0]
    pin = api("POST", 2, "/api/messages/%s/pin" % pid, {}, o["token"])[0]
    u = api("POST", 0, ch_path(arch, "/unarchive"), {}, o["token"])[0]
    top2 = api("PATCH", 0, ch_path(arch), {"topic": "after unarchive"}, o["token"])[0]
    pin2 = api("POST", 0, "/api/messages/%s/pin" % pid, {}, o["token"])[0]
    rule("B5.4", (a, rep, top, pin, u, top2, pin2) == (200, 423, 423, 423, 200, 200, 200),
         "archive %s; while archived: reply %s, topic change %s, pin %s (want 423 each); unarchive %s; after: topic %s, pin %s (want 200 each)"
         % (a, rep, top, pin, u, top2, pin2))

# B5.5 reply to an unknown parent
s = api("POST", 0, ch_path(gid, "/messages"), {"body": "orphan", "parent_id": 999999999}, o["token"])[0]
rule("B5.5", s in (400, 404), "a reply with parent_id 999999999 returned %s (want 404 or 400)" % s)

# B5.6 mention of a workspace member who is not in this channel
s, cb = api("POST", 0, "/api/workspaces/%s/channels" % slug, {"name": "men-%d" % RUN}, o["token"])
men = ((cb or {}).get("channel") or {}).get("id")
if men is None:
    rule("B5.6", False, "setup: creating a channel returned %s" % s)
else:
    s, mb = api("POST", 0, ch_path(men, "/messages"), {"body": "hello @%s" % c["name"]}, o["token"])
    got = [str(v) for v in (((mb or {}).get("message") or {}).get("mentions") or [])]
    rule("B5.6", s == 201 and got == [str(c["id"])],
         "@%s names a workspace member who is not in the channel: status %s, mentions %s (want 201 and [%s])" % (c["name"], s, got, c["id"]))

# B5.7 no frames from a private channel to a non-member
if priv is None:
    rule("B5.7", False, "setup: no private channel")
else:
    try:
        sb = Sub(1, b["token"]); sb.subscribe(priv)
        post(0, priv, "hidden %d" % RUN, o["token"])
        f = sb.wait(lambda fr: fr.get("type") == "message.created" and str(fr.get("channel_id")) == str(priv), 1.5)
        sb.close()
        rule("B5.7", f is None, "a workspace member who is not in the private channel subscribed to it and still got its message.created frame")
    except Exception as e:
        rule("B5.7", True, "the server refused the WebSocket subscription (%s)" % e)

# B5.8 and B5.9 read state counts new messages by others and goes down when marked read
try:
    sb = Sub(2, b["token"]); head = sb.subscribe(gid)
except Exception as e:
    fail_rest(R[7:], "setup failed: WebSocket on 8002: %s" % e); sys.exit()
if not isinstance(head, int):
    fail_rest(R[7:], "setup failed: subscribe gave no integer head_event_id"); sys.exit()
mark(0, gid, head, b["token"])
for i, body in enumerate(["first %d" % RUN, "second %d" % RUN, "third @%s %d" % (b["name"], RUN)]):
    post(i, gid, body, o["token"])
wait_until(lambda: len(sb.event_ids(gid)) >= 3, 3)
ids = sb.event_ids(gid)[:3]
time.sleep(0.3)
s, un, mn = read_state(1, gid, b["token"])
rule("B5.8", s == 200 and un == 3 and mn == 1,
     "after B marked #general read, the owner posted 3 messages (the third mentions B): status %s, unread_count %s, mention_count %s (want 200, 3, 1)" % (s, un, mn))
if len(ids) < 3:
    rule("B5.9", False, "B's WebSocket got %d of 3 message.created frames, so the event ids to mark read are unknown" % len(ids))
else:
    mark(0, gid, ids[1], b["token"])
    _, un2, mn2 = read_state(2, gid, b["token"])
    mark(1, gid, ids[2], b["token"])
    _, un3, mn3 = read_state(0, gid, b["token"])
    rule("B5.9", (un2, mn2, un3, mn3) == (1, 1, 0, 0),
         "marking read up to the 2nd message gave unread %s, mentions %s (want 1, 1); up to the 3rd gave %s, %s (want 0, 0)" % (un2, mn2, un3, mn3))
sb.close()
