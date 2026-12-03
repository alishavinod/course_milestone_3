"""Scenario for C.6 (request validation, group mentions and @here across nodes). Run by check_c_6.sh."""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from ws import *

R = ["6.%d" % i for i in range(1, 5)]
o = mkuser("o"); b = mkuser("b"); d = mkuser("d")
if not all([o, b, d]):
    fail_rest(R, "setup failed: could not register users"); sys.exit()
slug = "c6w%d" % RUN
s, wb = api("POST", 0, "/api/workspaces", {"slug": slug, "name": "C6 Workspace"}, o["token"])
if s != 201:
    fail_rest(R, "setup failed: create workspace returned %s" % s); sys.exit()
gid = wb["general_channel"]["id"]
for u in (b, d):
    api("POST", 0, "/api/channels/%s/join" % gid, {}, u["token"])
s, cb = api("POST", 0, "/api/workspaces/%s/channels" % slug, {"name": "team-%d" % RUN}, o["token"])
ch = ((cb or {}).get("channel") or {}).get("id")
if ch is None:
    fail_rest(R, "setup failed: create channel returned %s" % s); sys.exit()
api("POST", 0, "/api/channels/%s/join" % ch, {}, b["token"])   # d stays out of this channel


def mentions(node, body):
    s, mb = api("POST", node, "/api/channels/%s/messages" % ch, {"body": body}, o["token"])
    return s, sorted(str(v) for v in (((mb or {}).get("message") or {}).get("mentions") or []))


s = api("POST", 1, "/api/dms", {}, o["token"])[0]
rule("6.1", s == 400, "POST /api/dms with no user_id returned %s (want 400)" % s)

s = api("POST", 2, "/api/workspaces/%s/groups" % slug, {"name": "No Handle", "user_ids": [b["id"]]}, o["token"])[0]
rule("6.2", s == 400, "creating a group with no handle returned %s (want 400)" % s)

h = "crew%d" % RUN
s = api("POST", 0, "/api/workspaces/%s/groups" % slug, {"handle": h, "name": "Crew", "user_ids": [o["id"], b["id"], d["id"]]}, o["token"])[0]
if s != 201:
    rule("6.3", False, "setup: creating a group returned %s" % s)
else:
    s, got = mentions(1, "ping @%s" % h)
    rule("6.3", s == 201 and got == [str(b["id"])],
         "@%s (group of the author, a channel member and a workspace member outside the channel) gave mentions %s (want only [%s])" % (h, got, b["id"]))

try:
    sb = Sub(1, b["token"]); sb.subscribe(ch)
    time.sleep(0.5)
    s1, on = mentions(0, "online @here")
    sb.close()
    time.sleep(2.5)
    s2, off = mentions(2, "offline @here")
    rule("6.4", on == [str(b["id"])] and off == [],
         "@here posted on 8000 while B had a WebSocket open on 8001 gave %s (want [%s]); 2.5s after B closed it, @here on 8002 gave %s (want [])" % (on, b["id"], off))
except Exception as e:
    rule("6.4", False, "WebSocket on 8001 failed: %s" % e)
