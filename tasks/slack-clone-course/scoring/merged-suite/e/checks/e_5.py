"""Scenario for E.5 (IRC bridging on any channel and node, repeated delete, PONG). Run by check_e_5.sh."""
import sys, time
sys.path.insert(0, __import__("os").path.dirname(__file__))
from ws import *

R = ["5.%d" % i for i in range(1, 7)]
o = mkuser("o"); m = mkuser("m")
if not (o and m):
    fail_rest(R, "setup failed: could not register users"); sys.exit()
slug = "e5w%d" % RUN
s, wb = api("POST", 0, "/api/workspaces", {"slug": slug, "name": "E5 Workspace"}, o["token"])
if s != 201:
    fail_rest(R, "setup failed: create workspace returned %s" % s); sys.exit()
gid = wb["general_channel"]["id"]
api("POST", 0, "/api/channels/%s/join" % gid, {}, m["token"])     # m is in the workspace, not in the new channel
name = "bridge-%d" % RUN
s, cb = api("POST", 0, "/api/workspaces/%s/channels" % slug, {"name": name}, o["token"])
ch = ((cb or {}).get("channel") or {}).get("id")
if ch is None:
    fail_rest(R, "setup failed: create channel returned %s" % s); sys.exit()
chan = "#%s/%s" % (slug, name)
try:
    s0 = Sub(0, o["token"]); s0.subscribe(ch)
    s2 = Sub(2, o["token"]); s2.subscribe(ch)
except Exception as e:
    fail_rest(R, "setup failed: WebSocket: %s" % e); sys.exit()

# 5.1 a repeated delete adds no second event
_, mid = post(0, ch, "to delete %d" % RUN, o["token"])
api("DELETE", 0, "/api/messages/%s" % mid, None, o["token"])
again = api("DELETE", 1, "/api/messages/%s" % mid, None, o["token"])[0]
time.sleep(1.0)
dels = [f for f in s0.events(ch, ("message.deleted",))]
rule("5.1", again == 200 and len(dels) == 1,
     "deleting the same message twice: second DELETE %s (want 200), message.deleted frames seen %d (want exactly 1)" % (again, len(dels)))

try:
    c = Irc()
    reg = c.register(m["token"], "e5m%d" % RUN)
except Exception as e:
    fail_rest(R[1:], "setup failed: IRC gateway on 6667: %s" % e); sys.exit()
if not reg:
    fail_rest(R[1:], "setup failed: IRC registration did not finish"); sys.exit()

# 5.2 PONG is accepted
c.lines.clear(); c.send("PONG :e5"); c.pump(0.8)
bad421 = [l for l in c.lines if len(l.split()) > 1 and l.split()[1] == "421"]
rule("5.2", not bad421 and not c.eof, "PONG from the client got %s (want no 421 and the connection open)" % (bad421 or "the connection closed"))

# 5.3 a workspace member who is not in the channel joins over IRC and can then post
c.lines.clear(); c.send("JOIN " + chan)
joined = c.wait(c.numeric("366"), 3)
own = any(" JOIN " in l and chan in l and l.startswith(":e5m%d!" % RUN) for l in c.lines)
n0, n2 = len(s0.events(ch)), len(s2.events(ch))
c.send("PRIVMSG %s :e5-irc-a-%d" % (chan, RUN))
seen = wait_until(lambda: "e5-irc-a-%d" % RUN in (bodies(1, ch, o["token"]) or []), 3)
rule("5.3", joined is not None and own and bool(seen),
     "a workspace member not yet in %s: IRC JOIN gave own JOIN line %s and 366 %s; their PRIVMSG shows on the web %s (want all True)" % (chan, own, joined is not None, bool(seen)))

# 5.4 an IRC PRIVMSG reaches WebSocket subscribers on other nodes
f0 = wait_until(lambda: len(s0.events(ch)) > n0, 3)
f2 = wait_until(lambda: len(s2.events(ch)) > n2, 1)
rule("5.4", bool(f0) and bool(f2),
     "the IRC PRIVMSG arrived as message.created on the WebSocket of node 0: %s, node 2: %s (want both within 3s)" % (bool(f0), bool(f2)))

# 5.5 web posts from every node reach the IRC client
miss = []
for n in (0, 1, 2):
    txt = "e5-web-n%d-%d" % (n, RUN)
    post(n, ch, txt, o["token"])
    line = c.wait(lambda l: txt in l, 3)
    if not (line and line.startswith(":") and (" PRIVMSG %s :" % chan) in line):
        miss.append(n)
rule("5.5", not miss, "web posts on node(s) %s did not reach IRC as ':nick!user@host PRIVMSG %s :<body>' within 3s" % (miss, chan))

# 5.6 mixed writers keep one dense stream on this channel
try:
    s1 = Sub(1, o["token"]); s1.subscribe(ch)
except Exception as e:
    rule("5.6", False, "WebSocket on 8001: %s" % e); sys.exit()
for i in range(3):
    post(i, ch, "e5-mix-web-%d-%d" % (i, RUN), o["token"])
    c.send("PRIVMSG %s :e5-mix-irc-%d-%d" % (chan, i, RUN)); time.sleep(0.2)
wait_until(lambda: len(s1.event_ids(ch)) >= 6, 4)
ids = s1.event_ids(ch)
rule("5.6", len(ids) >= 6 and dense(ids), "3 web and 3 IRC messages in turn gave message.created event_ids %s on node 1 (want 6, consecutive)" % ids)
for x in (s0, s1, s2, c):
    x.close()
