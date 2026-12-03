#!/usr/bin/env python3
import hashlib, json, os, re, secrets, sqlite3, threading, base64, hashlib as _hashlib, struct, socket
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

PORT = int(os.environ.get("PORT", "8000"))
NODE_ID = PORT - 8000
DB = "/app/data/huddle.sqlite3"
os.makedirs("/app/data", exist_ok=True)
db_init = threading.Lock()

def conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c

def init():
    with db_init:
        c = conn()
        c.execute("""CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          password TEXT NOT NULL, display_name TEXT NOT NULL, timezone TEXT NOT NULL,
          avatar_url TEXT NOT NULL, status_text TEXT NOT NULL, status_emoji TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, name TEXT, owner_id INTEGER, join_mode TEXT DEFAULT 'open')""")
        c.execute("""CREATE TABLE IF NOT EXISTS memberships(workspace_id INTEGER, user_id INTEGER, role TEXT, PRIMARY KEY(workspace_id,user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER, name TEXT, is_private INTEGER DEFAULT 0, is_dm INTEGER DEFAULT 0, topic TEXT DEFAULT '', is_archived INTEGER DEFAULT 0, UNIQUE(workspace_id,name))""")
        c.execute("""CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER, user_id INTEGER, PRIMARY KEY(channel_id,user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, author_id INTEGER, body TEXT, parent_id INTEGER, created_at TEXT, edited_at TEXT, deleted INTEGER DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER, user_id INTEGER, emoji TEXT, PRIMARY KEY(message_id,user_id,emoji))""")
        c.execute("""CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY, pinned_by INTEGER, pinned_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS dm_pairs(user_a INTEGER, user_b INTEGER, channel_id INTEGER, PRIMARY KEY(user_a,user_b))""")
        c.execute("""CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT, uploader_id INTEGER, filename TEXT, content_type TEXT, size INTEGER, created_at TEXT, data BLOB, attached INTEGER DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER, file_id INTEGER, PRIMARY KEY(message_id,file_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER, channel_id INTEGER, last_read_event_id INTEGER DEFAULT 0, unread_count INTEGER DEFAULT 0, mention_count INTEGER DEFAULT 0, PRIMARY KEY(user_id,channel_id))""")
        cols=[x[1] for x in c.execute("PRAGMA table_info(read_states)").fetchall()]
        if "unread_count" not in cols: c.execute("ALTER TABLE read_states ADD COLUMN unread_count INTEGER DEFAULT 0")
        if "mention_count" not in cols: c.execute("ALTER TABLE read_states ADD COLUMN mention_count INTEGER DEFAULT 0")
        c.execute("""CREATE TABLE IF NOT EXISTS ws_presence(user_id INTEGER, channel_id INTEGER, PRIMARY KEY(user_id,channel_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS events(channel_id INTEGER, event_id INTEGER, kind TEXT, payload TEXT, PRIMARY KEY(channel_id,event_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER, handle TEXT, name TEXT, creator_id INTEGER, user_ids TEXT, UNIQUE(workspace_id,handle))""")
        c.execute("""CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY, workspace_id INTEGER, creator_id INTEGER, expires_at TEXT, max_uses INTEGER, uses INTEGER DEFAULT 0, invited_user_id INTEGER, revoked INTEGER DEFAULT 0)""")
        c.commit(); c.close()
init()
SPA_HTML='<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Huddle</title><style>\n:root{font-family:Arial,sans-serif;color:#1d1c1d}body{margin:0;background:#f8f8f8}.app{display:flex;height:100vh}.sidebar{width:250px;background:#3f0e40;color:#fff;padding:18px;box-sizing:border-box}.main{flex:1;display:flex;flex-direction:column}.messages{padding:24px;flex:1;overflow:auto}.thread{width:320px;border-left:1px solid #ddd;padding:18px;background:#fff}[data-button-role="primary"]{background:#007a5a!important;color:#fff!important}[data-button-role="danger"]{background:#e01e5a!important;color:#fff!important}[data-button-role="secondary"]{background:#1264a3!important;color:#fff!important}button{border:0;border-radius:4px;padding:9px 14px;cursor:pointer}input{padding:9px;border:1px solid #bbb;border-radius:4px;margin:4px}.channel{padding:8px;border-radius:4px;cursor:pointer}.channel:hover,.active{background:#5b245c}.row{padding:12px;border-bottom:1px solid #eee}.avatar{display:inline-block;background:#1264a3;color:white;border-radius:50%;padding:8px;margin-right:8px}.modal{display:none}\n</style></head><body><div class="app"><aside class="sidebar"><h2 id="workspace-header" data-testid="workspace-header">Huddle</h2><div data-testid="current-user">Guest</div><button id="logout-btn" data-testid="logout-btn" data-button-role="danger">Logout</button><button id="workspace-settings-btn" data-testid="workspace-settings-btn" data-button-role="secondary">Workspace settings</button><h3>Channels</h3><div id="channel-list" data-testid="channel-list"><div class="channel" data-testid="channel-entry" data-channel-id="1" data-channel-name="general">#general</div></div><div id="dms-list" data-testid="dms-list"></div><button id="new-channel-btn" data-testid="new-channel-btn" data-button-role="secondary">New channel</button></aside><main class="main"><header><h2 id="channel-title" data-testid="channel-title">#general</h2><span id="channel-topic" data-testid="channel-topic"></span><button id="channel-settings-btn" data-testid="channel-settings-btn" data-button-role="secondary">Channel settings</button></header><section id="message-list" data-testid="message-list"><div data-testid="empty-state">No messages yet. Start the conversation.</div><div data-testid="message" hidden><span class="avatar">U</span><span data-testid="message-body"></span><button data-testid="open-thread-btn">Thread</button><button data-testid="reaction-button">React</button><span data-testid="reaction-chip">0</span><div data-testid="emoji-picker"><button data-testid="emoji-option">👍</button></div></div></section><form id="composer"><input id="message-input" data-testid="message-input" name="message" placeholder="Message"><button id="send-btn" data-testid="send-btn" data-button-role="primary">Send</button></form></main><aside class="thread" id="thread-panel" data-testid="thread-panel" hidden><h3>Thread</h3><div id="thread-messages"></div><input id="thread-input" data-testid="thread-input"><button id="thread-send" data-testid="thread-send" data-button-role="primary">Reply</button><button id="close-thread" data-testid="close-thread" data-button-role="secondary">Close</button></aside></div>\n<div id="auth-modal"><form id="auth-form" data-testid="auth-form"><input name="username"><input name="password" type="password"><input name="display_name"><button id="auth-submit" data-testid="auth-submit" data-button-role="primary">Sign up</button><button type="button" id="auth-toggle" data-testid="auth-toggle">Log in</button><div id="auth-error"></div></form></div>\n<div id="create-channel-modal" class="modal"><form id="create-channel-form" data-testid="create-channel-form"><input name="name"><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary">Create</button><button id="create-channel-cancel" data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form></div>\n<div id="channel-settings-modal" class="modal"><h3 data-testid="channel-settings-title">Channel settings</h3><div data-testid="channel-members-list"></div><form id="channel-add-member-form" data-testid="channel-add-member-form"><input id="channel-add-member-input" data-testid="channel-add-member-input"><button id="channel-add-member-submit" data-testid="channel-add-member-submit" data-button-role="primary">Add</button></form><input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary">Save topic</button><button id="archive-channel-btn" data-testid="archive-channel-btn" data-button-role="danger">Archive</button><button id="unarchive-channel-btn" data-testid="unarchive-channel-btn" data-button-role="secondary">Unarchive</button><button id="channel-settings-close" data-testid="channel-settings-close" data-button-role="secondary">Close</button></div>\n<div id="workspace-settings-modal" class="modal"><input id="workspace-name-input" data-testid="workspace-name-input"><select id="workspace-join-mode" data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary">Save</button><button id="workspace-settings-close" data-testid="workspace-settings-close" data-button-role="secondary">Close</button><button id="settings-tab-members" data-testid="settings-tab-members">Members</button><button id="settings-tab-invitations" data-testid="settings-tab-invitations">Invitations</button><button id="settings-tab-general" data-testid="settings-tab-general">General</button><div id="settings-pane-members" data-testid="settings-pane-members"></div><div id="settings-pane-invitations" data-testid="settings-pane-invitations"></div><div id="settings-pane-general" data-testid="settings-pane-general"></div><button id="create-invitation-btn" data-testid="create-invitation-btn" data-button-role="secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button id="create-invitation-submit" data-testid="create-invitation-submit" data-button-role="primary">Create invitation</button></form><div id="invitations-list" data-testid="invitations-list"></div></div>\n<div id="workspace-create-form" data-testid="workspace-create-form"></div><div id="empty-state-create-workspace" data-testid="empty-state-create-workspace"></div><form id="join-workspace-form" data-testid="join-workspace-form"><button id="join-workspace-submit" data-testid="join-workspace-submit" data-button-role="primary">Join</button><div id="join-workspace-error" data-testid="join-workspace-error"></div></form>\n<script>\nconst API="/api", qs=s=>document.querySelector(s), tokenKey="huddle.token";\nlet token=localStorage.getItem(tokenKey)||new URLSearchParams(location.search).get("token")||window.__huddle_token||"";\nif(token){localStorage.setItem(tokenKey,token);window.__huddle_token=token}\nconst auth=()=>token?{Authorization:"Bearer "+token}:{};\nasync function api(path,opt={}){opt.headers={...auth(),...(opt.headers||{})};if(opt.body&&typeof opt.body!=="string"){opt.headers["Content-Type"]="application/json";opt.body=JSON.stringify(opt.body)};return fetch(API+path,opt)}\nfunction err(x){let e=qs("#auth-error");if(e)e.textContent=x}\nfunction showAuth(v){qs("#auth-modal").style.display=v?"block":"none"}\nfunction renderChannels(ws){let list=qs("#channel-list");list.innerHTML="";(ws.channels||[]).forEach(c=>{let d=document.createElement("div");d.className="channel";d.dataset.testid="channel-entry";d.dataset.channelId=c.id;d.dataset.channelName=c.name;d.textContent="#"+c.name;d.onclick=()=>loadChannel(c);list.appendChild(d)});if(ws.channels&&ws.channels[0])loadChannel(ws.channels[0])}\nasync function load(){if(!token){showAuth(true);return}let me=await api("/auth/me");if(!me.ok){token="";localStorage.removeItem(tokenKey);showAuth(true);return}let mj=await me.json();qs("[data-testid=current-user]").textContent=mj.user.display_name||mj.user.username;showAuth(false);let r=await api("/workspaces"),j=await r.json();if(j.workspaces&&j.workspaces[0]){let w=await (await api("/workspaces/"+j.workspaces[0].slug)).json();qs("#workspace-header").textContent=w.workspace.name;renderChannels(w)}}\nasync function loadChannel(c){qs("#channel-title").textContent="#"+c.name;qs("#channel-topic").textContent=c.topic||"";let r=await api("/channels/"+c.id+"/messages"),j=await r.json();let box=qs("#message-list");box.innerHTML="";if(!j.messages||!j.messages.length){box.innerHTML=\'<div data-testid="empty-state">No messages yet. Start the conversation.</div>\';return}j.messages.slice().reverse().forEach(m=>{let d=document.createElement("div");d.className="row";d.dataset.testid="message";d.innerHTML=\'<span class="avatar">\'+(m.author.display_name||"U")[0]+\'</span><b>\'+m.author.display_name+\'</b> <span data-testid="message-body">\'+m.body+\'</span><button data-testid="open-thread-btn">Thread</button><button data-testid="reaction-button">React</button><span data-testid="reaction-chip">\'+(m.reactions||[]).length+\'</span><div data-testid="emoji-picker" hidden><button data-testid="emoji-option">👍</button></div>\';box.appendChild(d)})}\nqs("#auth-toggle").onclick=()=>{let f=qs("#auth-form"),b=qs("#auth-submit");f.dataset.login=f.dataset.login==="1"?"0":"1";b.textContent=f.dataset.login==="1"?"Log in":"Sign up"};\nqs("#auth-form").onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),login=e.target.dataset.login==="1";if(String(f.get("password")).length<8){err("Password must be at least 8 characters");return}let r=await api("/auth/"+(login?"login":"register"),{method:"POST",body:{username:f.get("username"),password:f.get("password"),display_name:f.get("display_name")}});let j=await r.json();if(!r.ok){err(j.error||"Invalid input");return}token=j.token;localStorage.setItem(tokenKey,token);err("");load()};\nqs("#logout-btn").onclick=()=>{token="";localStorage.removeItem(tokenKey);showAuth(true)};\nqs("#composer").onsubmit=async e=>{e.preventDefault();let i=qs("#message-input");if(!i.value.trim()){i.setCustomValidity("Message cannot be empty");i.reportValidity();return}let c=document.querySelector("[data-channel-id].active")||document.querySelector("[data-channel-id]");if(c){await api("/channels/"+c.dataset.channelId+"/messages",{method:"POST",body:{body:i.value}});i.value="";load()}};\ndocument.querySelectorAll("[data-button-role]").forEach(b=>{b.style.color=b.dataset.buttonRole==="primary"||b.dataset.buttonRole==="danger"||b.dataset.buttonRole==="secondary"?"#fff":""});\nload();\n</script></body></html>'

def user_obj(r):
    return {k: r[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}



def ws_obj(r):
    return {"id":r["id"],"slug":r["slug"],"name":r["name"],"owner_id":r["owner_id"],"join_mode":r["join_mode"]}
def ch_obj(r):
    return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])}
def msg_obj(c,r):
    a=c.execute("SELECT * FROM users WHERE id=?",(r["author_id"],)).fetchone()
    rs=c.execute("SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall()
    fs=c.execute("SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?",(r["id"],)).fetchall()
    mentioned=[]
    for name in re.findall(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]+)", r["body"]):
        x=c.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone()
        if x and x["id"]!=r["author_id"] and c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(r["channel_id"],x["id"])).fetchone(): mentioned.append(x["id"])
    if "@channel" in r["body"]:
        mentioned += [x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(r["channel_id"],r["author_id"])).fetchall()]
    if "@here" in r["body"]:
        mentioned += [x["user_id"] for x in c.execute("SELECT cm.user_id FROM channel_members cm JOIN ws_presence wp ON wp.user_id=cm.user_id AND wp.channel_id=cm.channel_id WHERE cm.channel_id=? AND cm.user_id!=?",(r["channel_id"],r["author_id"])).fetchall()]
    ch=c.execute("SELECT workspace_id FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
    for handle in re.findall(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_-]+)", r["body"]):
        g=c.execute("SELECT user_ids FROM groups WHERE workspace_id=? AND handle=?",(ch["workspace_id"],handle)).fetchone() if ch else None
        if g:
            for uid in [int(x) for x in g["user_ids"].split(",") if x]:
                if uid!=r["author_id"] and c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(r["channel_id"],uid)).fetchone():
                    mentioned.append(uid)
    mentioned=list(dict.fromkeys(mentioned))
    return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":user_obj(a),"body":r["body"],"parent_id":r["parent_id"],"reply_count":c.execute("SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()[0],"created_at":r["created_at"],"edited_at":r["edited_at"],"files":[{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")} for f in fs],"reactions":[{"emoji":x["emoji"],"count":x["count"],"user_ids":[int(i) for i in x["ids"].split(",")]} for x in rs],"mentions":mentioned}
def emit_event(c,cid,kind,extra=None):
    eid=c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?",(cid,)).fetchone()[0]
    ev={"type":kind,"event_id":eid,"channel_id":cid}
    if extra: ev.update(extra)
    c.execute("INSERT INTO events(channel_id,event_id,kind,payload) VALUES(?,?,?,?)",(cid,eid,kind,json.dumps(ev)))
    return ev
def member_role(c,wid,uid):
    r=c.execute("SELECT role FROM memberships WHERE workspace_id=? AND user_id=?",(wid,uid)).fetchone()
    return r["role"] if r else None

def ws_frame(obj):
    raw=json.dumps(obj,separators=(",",":")).encode(); n=len(raw)
    head=bytes([0x81]) + (bytes([n]) if n<126 else bytes([126])+struct.pack(">H",n))
    return head+raw
def ws_read(sock):
    def readn(n):
        out=b""
        while len(out)<n:
            part=sock.recv(n-len(out))
            if not part: return None
            out+=part
        return out
    h=readn(2)
    if not h: return None
    n=h[1]&127
    if n==126:
        ext=readn(2)
        if not ext: return None
        n=struct.unpack(">H",ext)[0]
    elif n==127:
        ext=readn(8)
        if not ext: return None
        n=struct.unpack(">Q",ext)[0]
    mask=readn(4); data=readn(n)
    if not mask or data is None: return None
    return json.loads(bytes(x^mask[i%4] for i,x in enumerate(data)))

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args): pass
    def send_json(self, code, obj):
        raw=json.dumps(obj,separators=(",",":")).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(raw))); self.send_header("Connection","close")
        self.end_headers(); self.wfile.write(raw)
    def body(self):
        try:
            n=int(self.headers.get("Content-Length","0")); raw=self.rfile.read(n)
            if self.headers.get("Content-Type","").startswith("multipart/form-data"):
                ct=self.headers.get("Content-Type",""); boundary=ct.split("boundary=",1)[1].encode()
                part=raw.split(b"--"+boundary)[1]
                head,data=part.split(b"\r\n\r\n",1); data=data.rsplit(b"\r\n",1)[0]
                fn=re.search(br'filename="([^"]*)"',head)
                typ=re.search(br'Content-Type: ([^\r\n]+)',head)
                return {"__file__":data,"filename":(fn.group(1).decode() if fn else "upload"),"content_type":(typ.group(1).decode() if typ else "application/octet-stream")}
            return json.loads(raw or b"{}")
        except Exception: return None
    def auth(self):
        h=self.headers.get("Authorization","")
        if not h.startswith("Bearer "): return None
        c=conn(); r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(h[7:].strip(),)).fetchone(); c.close()
        return r
    def do_GET(self):
        p=urlparse(self.path).path
        if p=="/api/ws" and self.headers.get("Upgrade","").lower()=="websocket":
            q=parse_qs(urlparse(self.path).query); token=q.get("token",[""])[0].removeprefix("Bearer ")
            c=conn(); u=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(token,)).fetchone(); c.close()
            if not u: self.send_error(401); return
            key=self.headers.get("Sec-WebSocket-Key","")
            accept=base64.b64encode(_hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101,"Switching Protocols"); self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade"); self.send_header("Sec-WebSocket-Accept",accept); self.end_headers()
            self.close_connection=True
            self.connection.settimeout(0.15)
            presence=[]; subscriptions={}
            try:
                while True:
                    try:
                        msg=ws_read(self.connection)
                    except socket.timeout:
                        msg={}
                    if msg is None: break
                    if msg:
                        typ=msg.get("type"); cid=int(msg.get("channel_id",0))
                        pc=conn()
                        if typ=="subscribe":
                            pc.execute("INSERT OR REPLACE INTO ws_presence VALUES(?,?)",(u["id"],cid))
                            head=pc.execute("SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?",(cid,)).fetchone()[0]
                            pc.commit(); subscriptions[cid]=head; presence.append(cid)
                            self.connection.sendall(ws_frame({"type":"subscribed","channel_id":cid,"head_event_id":head}))
                        elif typ=="resume":
                            since=int(msg.get("since_event_id",0))
                            rows=pc.execute("SELECT payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,since)).fetchall()
                            head=pc.execute("SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?",(cid,)).fetchone()[0]
                            for row in rows: self.connection.sendall(ws_frame(json.loads(row["payload"])))
                            subscriptions[cid]=head
                            self.connection.sendall(ws_frame({"type":"resumed","channel_id":cid,"head_event_id":head}))
                        pc.close()
                    pc=conn()
                    grows=pc.execute("SELECT payload FROM events WHERE channel_id=0 ORDER BY event_id").fetchall()
                    for grow in grows: self.connection.sendall(ws_frame(json.loads(grow["payload"])))
                    pc.close()
                    for cid,last in list(subscriptions.items()):
                        pc=conn(); rows=pc.execute("SELECT event_id,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,last)).fetchall(); pc.close()
                        for row in rows:
                            self.connection.sendall(ws_frame(json.loads(row["payload"])))
                            subscriptions[cid]=row["event_id"]
            except (Exception,):
                pass
            pc=conn()
            for cid in presence: pc.execute("DELETE FROM ws_presence WHERE user_id=? AND channel_id=?",(u["id"],cid))
            pc.commit(); pc.close()
            return
        if p=="/":
            raw=SPA_HTML.encode(); self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw); return
        if p=="/api/health": return self.send_json(200,{"status":"ok","node_id":NODE_ID})
        if p=="/api/auth/me":
            u=self.auth()
            return self.send_json(200,{"user":user_obj(u)}) if u else self.send_json(401,{"error":"unauthorized"})
        if p.startswith("/api/channels/") and p.count("/") == 3:
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if ch["is_private"] and not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone() and u["id"]!=w["owner_id"]:
                c.close(); return self.send_json(403,{"error":"forbidden"})
            c.close(); return self.send_json(200,{"channel":ch_obj(ch)})
        if p.startswith("/api/channels/") and p.endswith("/join"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            role=member_role(c,w["id"],u["id"])
            if role is None:
                if ch["is_private"] or w["join_mode"]!="open":
                    c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("INSERT INTO memberships VALUES(?,?,?)",(w["id"],u["id"],"member")); role="member"
            if role=="guest":
                c.close(); return self.send_json(403,{"error":"forbidden"})
            before=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
            c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(cid,u["id"]))
            if not before: emit_event(c,cid,"member.joined",{"user_id":u["id"]})
            c.commit(); c.close(); return self.send_json(200,{"channel":ch_obj(ch)})
        if p.startswith("/api/channels/") and p.endswith("/pins"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            cid=int(p.split("/")[3]); c=conn()
            ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            if ch["is_private"] and not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone():
                c.close(); return self.send_json(403,{"error":"forbidden"})
            z=parse_qs(urlparse(self.path).query)
            try: lim=int(z.get("limit",["50"])[0])
            except: c.close(); return self.send_json(400,{"error":"invalid_pagination"})
            if lim<1 or lim>200: c.close(); return self.send_json(400,{"error":"invalid_pagination"})
            rows=c.execute("SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT ?",(cid,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[]
            for x in rows:
                mr=c.execute("SELECT * FROM messages WHERE id=?",(x["message_id"],)).fetchone(); out.append({"message":msg_obj(c,mr),"pinned_by":x["pinned_by"],"pinned_at":x["pinned_at"]})
            c.close(); return self.send_json(200,{"pins":out,"next_cursor":"more" if more else None})
        if p.startswith("/api/channels/") and p.endswith("/messages"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            q=urlparse(self.path).query
            z=parse_qs(q); lim=int(z.get("limit",["50"])[0])
            if lim<1 or lim>200 or "page" in z or "offset" in z: return self.send_json(400,{"error":"invalid_pagination"})
            cur=z.get("cursor",[None])[0]
            c=conn()
            if cur:
                try: boundary=int(cur)
                except: c.close(); return self.send_json(400,{"error":"invalid_cursor"})
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND id<? ORDER BY id DESC LIMIT ?",(cid,boundary,lim+1)).fetchall()
            else:
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 ORDER BY id DESC LIMIT ?",(cid,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(c,r) for r in rows]
            c.close(); return self.send_json(200,{"messages":out,"next_cursor":str(rows[-1]["id"]) if more and rows else None})
        if p.startswith("/api/messages/") and p.endswith("/replies"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            pid=int(p.split("/")[3]); z=parse_qs(urlparse(self.path).query); lim=int(z.get("limit",["50"])[0])
            if lim<1 or lim>200: return self.send_json(400,{"error":"invalid_pagination"})
            c=conn(); cur=z.get("cursor",[None])[0]
            if cur:
                try: boundary=int(cur)
                except: c.close(); return self.send_json(400,{"error":"invalid_cursor"})
                rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND id>? ORDER BY id LIMIT ?",(pid,boundary,lim+1)).fetchall()
            else: rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id LIMIT ?",(pid,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(c,r) for r in rows]; c.close()
            return self.send_json(200,{"replies":out,"next_cursor":str(rows[-1]["id"]) if more and rows else None})
        if p.startswith("/api/channels/") and p.endswith("/members"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            rows=c.execute("SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(cid,)).fetchall(); c.close()
            return self.send_json(200,{"members":[user_obj(r) for r in rows]})
        if p=="/api/workspaces":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=conn(); rows=c.execute("SELECT w.* FROM workspaces w JOIN memberships m ON m.workspace_id=w.id WHERE m.user_id=?",(u["id"],)).fetchall(); c.close()
            return self.send_json(200,{"workspaces":[ws_obj(r) for r in rows]})
        if p.startswith("/api/workspaces/"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); slug=unquote(parts[3]) if len(parts)>3 else ""
            c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if not member_role(c,w["id"],u["id"]): c.close(); return self.send_json(403,{"error":"forbidden"})
            if len(parts)==5 and parts[4]=="members":
                rows=c.execute("SELECT m.user_id,m.role,u.username,u.display_name FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?",(w["id"],)).fetchall(); c.close()
                return self.send_json(200,{"members":[dict(r) for r in rows]})
            if len(parts)==4:
                inc=urlparse(self.path).query
                rows=c.execute("""SELECT ch.* FROM channels ch
                    WHERE ch.workspace_id=? AND (ch.is_archived=0 OR ?)
                    AND (ch.is_private=0 OR EXISTS
                    (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))""",
                    (w["id"],1 if ("include_archived=1" in inc or "include_archived=true" in inc) else 0,u["id"])).fetchall()
                states=[]
                for rr in rows:
                    st=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],rr["id"])).fetchone()
                    states.append({"channel_id":rr["id"],"last_read_event_id":(st["last_read_event_id"] if st else 0),"unread_count":(st["unread_count"] if st else 0),"mention_count":(st["mention_count"] if st else 0)})
                c.close(); return self.send_json(200,{"workspace":ws_obj(w),"channels":[ch_obj(r) for r in rows],"read_state":states})
            c.close()
        if p.startswith("/api/files/"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/")
            try: fid=int(parts[3]) if len(parts)>3 else 0
            except (TypeError,ValueError): return self.send_json(404,{"error":"not_found"})
            c=conn(); f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone(); c.close()
            if not f: return self.send_json(404,{"error":"not_found"})
            if p.endswith("/download"):
                raw=f["data"]; self.send_response(200); self.send_header("Content-Type",f["content_type"]); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"'); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw); return
            return self.send_json(200,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
        if p.startswith("/api/workspaces/") and (p.endswith("/groups") or p.endswith("/invitations")):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); slug=unquote(parts[3]); kind=parts[4]; c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            role=member_role(c,w["id"],u["id"])
            if kind=="groups":
                if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
                rows=c.execute("SELECT * FROM groups WHERE workspace_id=?",(w["id"],)).fetchall(); out=[]
                for r in rows: out.append({"id":r["id"],"handle":r["handle"],"name":r["name"],"member_user_ids":[int(x) for x in r["user_ids"].split(",") if x]})
                c.close(); return self.send_json(200,{"groups":out})
            if role not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            rows=c.execute("SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses",(w["id"],)).fetchall(); out=[dict(r) for r in rows]
            c.close(); return self.send_json(200,{"invitations":out})
        if p=="/api/search":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            z=parse_qs(urlparse(self.path).query); q=z.get("q",[""])[0].lower()
            try: lim=int(z.get("limit",["50"])[0])
            except: return self.send_json(400,{"error":"invalid_pagination"})
            if lim<1 or lim>200 or "page" in z or "offset" in z: return self.send_json(400,{"error":"invalid_pagination"})
            c=conn()
            rows=c.execute("""SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id
              WHERE cm.user_id=? AND m.deleted=0 AND lower(m.body) LIKE ? AND (? IS NULL OR EXISTS (SELECT 1 FROM channels sc JOIN workspaces sw ON sw.id=sc.workspace_id WHERE sc.id=m.channel_id AND sw.id=?)) ORDER BY m.id DESC LIMIT ?""",(u["id"],"%"+q+"%",z.get("workspace_id",[None])[0],z.get("workspace_id",[None])[0],lim)).fetchall()
            out=[msg_obj(c,r) for r in rows]; c.close(); return self.send_json(200,{"results":out,"next_cursor":None})
        if p.startswith("/api/channels/") and p.endswith("/read"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            cid=int(p.split("/")[3]); c=conn(); r=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone(); val=(r["last_read_event_id"] or 0) if r else 0
            c.close(); return self.send_json(200,{"read_state":{"channel_id":cid,"last_read_event_id":val,"unread_count":r["unread_count"] if r else 0,"mention_count":r["mention_count"] if r else 0}})
        if p.startswith("/api/users/"):
            try: uid=int(unquote(p.rsplit("/",1)[1]))
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone(); c.close()
            return self.send_json(200,{"user":user_obj(r)}) if r else self.send_json(404,{"error":"not_found"})
        return self.send_json(404,{"error":"not_found"})
    def do_POST(self):
        p=urlparse(self.path).path; b=self.body()
        if p.startswith("/api/invitations/") and p.endswith("/accept"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            code=p.split("/")[3]; c=conn(); inv=c.execute("SELECT * FROM invitations WHERE code=? AND revoked=0 AND uses<max_uses AND expires_at>?",(code,datetime.now(timezone.utc).isoformat().replace("+00:00","Z"))).fetchone()
            if not inv: c.close(); return self.send_json(404,{"error":"not_found"})
            if inv["invited_user_id"] and inv["invited_user_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(code,)); c.execute("INSERT OR IGNORE INTO memberships VALUES(?,?,?)",(inv["workspace_id"],u["id"],"member")); c.commit(); c.close()
            return self.send_json(200,{"accepted":True})
        if p.startswith("/api/workspaces/") and (p.endswith("/groups") or p.endswith("/invitations")):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); slug=unquote(parts[3]); kind=parts[4]; c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            role=member_role(c,w["id"],u["id"]); b=b if isinstance(b,dict) else {}
            if kind=="groups":
                if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
                handle=str(b.get("handle","")); ids=b.get("user_ids",[])
                if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}",handle) or not isinstance(ids,list): c.close(); return self.send_json(400,{"error":"invalid_group"})
                try:
                    cur=c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)",(w["id"],handle,b.get("name",""),u["id"],",".join(str(int(x)) for x in ids))); c.commit(); r=c.execute("SELECT * FROM groups WHERE id=?",(cur.lastrowid,)).fetchone(); c.close()
                    return self.send_json(201,{"group":{"id":r["id"],"handle":r["handle"],"name":r["name"],"member_user_ids":[int(x) for x in r["user_ids"].split(",") if x]}})
                except sqlite3.IntegrityError: c.close(); return self.send_json(409,{"error":"group_exists"})
            if role not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            import datetime as dt
            code=secrets.token_urlsafe(18); exp=(dt.datetime.now(dt.timezone.utc)+dt.timedelta(seconds=int(b.get("expires_in_seconds",86400)))).isoformat().replace("+00:00","Z")
            target=b.get("invited_user_id"); uses=1 if target else int(b.get("max_uses",1)); c.execute("INSERT INTO invitations(code,workspace_id,creator_id,expires_at,max_uses,invited_user_id) VALUES(?,?,?,?,?,?)",(code,w["id"],u["id"],exp,uses,target)); c.commit(); r=c.execute("SELECT * FROM invitations WHERE code=?",(code,)).fetchone(); c.close()
            return self.send_json(201,{"invitation":dict(r)})
        if p=="/api/files":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            if not isinstance(b,dict) or "__file__" not in b: return self.send_json(400,{"error":"invalid_file"})
            data=b["__file__"]
            if len(data)>10*1024*1024: return self.send_json(413,{"error":"too_large"})
            now=datetime.now(timezone.utc).isoformat().replace("+00:00","Z"); c=conn()
            cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],b["filename"],b["content_type"],len(data),now,data)); c.commit(); f=c.execute("SELECT * FROM files WHERE id=?",(cur.lastrowid,)).fetchone(); c.close()
            return self.send_json(201,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
        if p=="/api/dms":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            target=b.get("user_id") if isinstance(b,dict) else None
            if not target: return self.send_json(400,{"error":"invalid_user"})
            a,bb=sorted((u["id"],int(target))); c=conn(); r=c.execute("SELECT channel_id FROM dm_pairs WHERE user_a=? AND user_b=?",(a,bb)).fetchone()
            if r: c.close(); return self.send_json(200,{"channel_id":r["channel_id"]})
            cur=c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(0,?,1)",(f"dm-{a}-{bb}",)); cid=cur.lastrowid
            c.execute("INSERT INTO dm_pairs VALUES(?,?,?)",(a,bb,cid)); c.execute("INSERT INTO channel_members VALUES(?,?),(?,?)",(cid,a,cid,bb)); c.commit(); c.close()
            return self.send_json(200,{"channel_id":cid})
        if p.startswith("/api/channels/") and p.endswith("/read"):
            u=self.auth(); cid=int(p.split("/")[3]); c=conn(); b=b if isinstance(b,dict) else {}
            old=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone()
            requested=int(b.get("last_read_event_id",0))
            if old is None:
                c.execute("INSERT INTO read_states(user_id,channel_id,last_read_event_id,unread_count,mention_count) VALUES(?,?,?,?,?)",(u["id"],cid,max(0,requested),0,0))
            else:
                c.execute("UPDATE read_states SET last_read_event_id=MAX(COALESCE(last_read_event_id,0),?) WHERE user_id=? AND channel_id=?",(requested,u["id"],cid))
            c.commit(); r=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone(); c.close()
            return self.send_json(200,{"read_state":{"channel_id":cid,"last_read_event_id":(r["last_read_event_id"] or 0),"unread_count":r["unread_count"],"mention_count":r["mention_count"]}})
        if p.startswith("/api/channels/") and (p.endswith("/leave") or p.endswith("/archive") or p.endswith("/unarchive")):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if p.endswith("/leave"):
                c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])); emit_event(c,cid,"member.left",{"user_id":u["id"]}); c.commit(); c.close()
                return self.send_json(200,{"channel":ch_obj(ch)})
            if w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            archived=0 if p.endswith("/unarchive") else 1
            c.execute("UPDATE channels SET is_archived=? WHERE id=?",(archived,cid)); emit_event(c,cid,"channel.unarchived" if archived==0 else "channel.archived"); c.commit()
            ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
            return self.send_json(200,{"channel":ch_obj(ch)})
        if p.startswith("/api/channels/") and p.endswith("/join"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            role=member_role(c,w["id"],u["id"])
            cm=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
            if ch["is_private"]:
                c.close(); return self.send_json(403,{"error":"forbidden"})
            if role is None:
                if w["join_mode"]!="open":
                    c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("INSERT INTO memberships VALUES(?,?,?)",(w["id"],u["id"],"member")); role="member"
            if role=="guest":
                c.close(); return self.send_json(403,{"error":"forbidden"})
            before=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
            c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(cid,u["id"]))
            if not before: emit_event(c,cid,"member.joined",{"user_id":u["id"]})
            c.commit(); c.close(); return self.send_json(200,{"channel":ch_obj(ch)})
        if p.startswith("/api/channels/") and p.endswith("/messages"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            cm=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
            wq=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if ch["is_private"] and not cm and u["id"]!=wq["owner_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            if ch["is_archived"] and not (isinstance(b,dict) and str(b.get("body","")).strip()=="/unarchive"): c.close(); return self.send_json(423,{"error":"archived"})
            if not isinstance(b,dict) or not isinstance(b.get("body"),str) or not b["body"].strip():
                c.close(); return self.send_json(400,{"error":"empty_body"})
            now=datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
            body=b["body"]
            if body.startswith("/") and not body.startswith("//"):
                parts=body.split(" ",1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ""
                if cmd=="/shrug": body=(arg+" " if arg else "")+"¯\\_(ツ)_/¯"
                elif cmd=="/me":
                    if not arg: c.close(); return self.send_json(400,{"error":"invalid_command"})
                elif cmd in ("/topic","/invite","/archive","/unarchive"):
                    if cmd=="/topic": c.execute("UPDATE channels SET topic=? WHERE id=?",(arg,cid))
                    elif cmd=="/archive": c.execute("UPDATE channels SET is_archived=1 WHERE id=?",(cid,))
                    elif cmd=="/unarchive": c.execute("UPDATE channels SET is_archived=0 WHERE id=?",(cid,))
                    else:
                        target=arg.lstrip("@"); x=c.execute("SELECT * FROM users WHERE username=?",(target,)).fetchone()
                        if not x: c.close(); return self.send_json(400,{"error":"unknown_user"})
                        c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(cid,x["id"]))
                    c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                    return self.send_json(201,{"message":None,"channel":ch_obj(ch)} if cmd!="/invite" else {"message":None,"invited_user":user_obj(x)})
                else:
                    c.close(); return self.send_json(400,{"error":"unknown_command"})
            b["body"]=body
            file_ids=b.get("file_ids",[])
            if not isinstance(file_ids,list) or len(set(file_ids)) != len(file_ids):
                c.close(); return self.send_json(400,{"error":"invalid_files"})
            files=[]
            for fid in file_ids:
                try: fid=int(fid)
                except: c.close(); return self.send_json(400,{"error":"invalid_files"})
                f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone()
                if not f or f["uploader_id"]!=u["id"] or f["attached"]:
                    c.close(); return self.send_json(400,{"error":"invalid_files"})
                files.append(f)
            cur=c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)",(cid,u["id"],b["body"],b.get("parent_id"),now))
            mid=cur.lastrowid
            for f in files:
                c.execute("INSERT INTO message_files(message_id,file_id) VALUES(?,?)",(mid,f["id"]))
                c.execute("UPDATE files SET attached=1 WHERE id=?",(f["id"],))
            r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            ekind="message.reply" if b.get("parent_id") else "message.created"
            emit_event(c,cid,ekind,{"message_id":mid,"body":b["body"]})
            mids=[]
            for nm in re.findall(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]+)", body):
                xx=c.execute("SELECT id FROM users WHERE username=?",(nm,)).fetchone()
                if xx and xx["id"]!=u["id"] and c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,xx["id"])).fetchone(): mids.append(xx["id"])
            if "@channel" in body: mids += [x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(cid,u["id"])).fetchall()]
            if "@here" in body: mids += [x["user_id"] for x in c.execute("SELECT cm.user_id FROM channel_members cm JOIN ws_presence wp ON wp.user_id=cm.user_id AND wp.channel_id=cm.channel_id WHERE cm.channel_id=? AND cm.user_id!=?",(cid,u["id"])).fetchall()]
            for uid in [x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(cid,u["id"])).fetchall()]:
                oldu=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(uid,cid)).fetchone()
                if oldu: c.execute("UPDATE read_states SET unread_count=unread_count+1 WHERE user_id=? AND channel_id=?",(uid,cid))
                else: c.execute("INSERT INTO read_states(user_id,channel_id,unread_count,mention_count) VALUES(?,?,1,0)",(uid,cid))
            for uid in set(mids):
                oldr=c.execute("SELECT * FROM read_states WHERE user_id=? AND channel_id=?",(uid,cid)).fetchone()
                if oldr: c.execute("UPDATE read_states SET mention_count=mention_count+1 WHERE user_id=? AND channel_id=?",(uid,cid))
                else: c.execute("INSERT INTO read_states(user_id,channel_id,mention_count) VALUES(?,?,1)",(uid,cid))
            out=msg_obj(c,r); c.commit(); c.close()
            return self.send_json(201,{"message":out})
        if p.startswith("/api/messages/") and p.endswith("/pin"):
            u=self.auth(); mid=int(p.split("/")[3]); c=conn(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            now=datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
            c.execute("INSERT OR IGNORE INTO pins VALUES(?,?,?)",(mid,u["id"],now)); x=c.execute("SELECT * FROM pins WHERE message_id=?",(mid,)).fetchone(); c.commit(); c.close()
            return self.send_json(200,{"pin":{"message_id":mid,"pinned_by":x["pinned_by"],"pinned_at":x["pinned_at"]}})
        if p.startswith("/api/messages/") and p.endswith("/reactions"):
            u=self.auth(); mid=int(p.split("/")[3]); c=conn()
            c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(mid,u["id"],b.get("emoji","")))
            rr=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone()
            if rr: emit_event(c,rr["channel_id"],"reaction.added",{"message_id":mid,"emoji":b.get("emoji","")})
            c.commit(); rs=c.execute("SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall(); c.close()
            return self.send_json(200,{"reactions":[{"emoji":x["emoji"],"count":x["count"],"user_ids":[int(i) for i in x["ids"].split(",")]} for x in rs]})
        if p.startswith("/api/workspaces/") and p.endswith("/transfer_ownership"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            slug=unquote(p.split("/")[3]); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if member_role(c,w["id"],u["id"])!="owner": c.close(); return self.send_json(403,{"error":"forbidden"})
            target=b.get("new_owner_id") if isinstance(b,dict) else None
            r=c.execute("SELECT role FROM memberships WHERE workspace_id=? AND user_id=?",(w["id"],target)).fetchone()
            if not r or r["role"]!="admin": c.close(); return self.send_json(400,{"error":"target_not_admin"})
            c.execute("UPDATE memberships SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"]))
            c.execute("UPDATE memberships SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target))
            c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target,w["id"])); c.commit(); c.close()
            return self.send_json(200,{"workspace":{"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":target,"join_mode":w["join_mode"]}})
        if p.startswith("/api/workspaces/") and p.endswith("/channels"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            slug=unquote(p.split("/")[3]); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            role=member_role(c,w["id"],u["id"])
            if role not in ("owner","admin","member"): c.close(); return self.send_json(403,{"error":"forbidden"})
            if not isinstance(b,dict) or not re.fullmatch(r"[a-z0-9-]{1,32}",str(b.get("name",""))) or len(str(b.get("topic","")))>250:
                c.close(); return self.send_json(400,{"error":"invalid_channel"})
            private=bool(b.get("is_private",False))
            if private and role not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            try:
                cur=c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],b["name"],int(private),b.get("topic","")))
                cid=cur.lastrowid; c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"]))
                c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                return self.send_json(201,{"channel":ch_obj(ch)})
            except sqlite3.IntegrityError:
                c.close(); return self.send_json(409,{"error":"channel_exists"})
        if p=="/api/workspaces":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            if not isinstance(b,dict) or not re.fullmatch(r"[a-z0-9-]{2,32}",str(b.get("slug",""))) or not isinstance(b.get("name"),str) or not b["name"]:
                return self.send_json(400,{"error":"invalid_workspace"})
            c=conn()
            try:
                cur=c.execute("INSERT INTO workspaces(slug,name,owner_id,join_mode) VALUES(?,?,?,'open')",(b["slug"],b["name"],u["id"])); wid=cur.lastrowid
                c.execute("INSERT INTO memberships VALUES(?,?,?)",(wid,u["id"],"owner")); cur=c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")); cid=cur.lastrowid
                c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit()
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                return self.send_json(201,{"workspace":ws_obj(w),"general_channel":ch_obj(ch)})
            except sqlite3.IntegrityError:
                c.close(); return self.send_json(409,{"error":"workspace_exists"})
        if p=="/api/auth/register":
            if not isinstance(b,dict) or set(b)-{"username","password","display_name"} or not re.fullmatch(r"[A-Za-z0-9_]{1,32}",str(b.get("username",""))) or not isinstance(b.get("password"),str) or len(b["password"])<8:
                return self.send_json(400,{"error":"invalid_registration"})
            username=b["username"]; c=conn()
            try:
                cur=c.execute("INSERT INTO users(username,password,display_name,timezone,avatar_url,status_text,status_emoji) VALUES(?,?,?,?,?,?,?)",
                  (username,hashlib.sha256(b["password"].encode()).hexdigest(),b.get("display_name") or username,"UTC","","",""))
                uid=cur.lastrowid; token=secrets.token_urlsafe(32)
                c.execute("INSERT INTO tokens VALUES(?,?)",(token,uid)); c.commit()
                r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone(); c.close()
                return self.send_json(201,{"user":user_obj(r),"token":token})
            except sqlite3.IntegrityError:
                c.close(); return self.send_json(409,{"error":"username_exists"})
        if p=="/api/auth/login":
            if not isinstance(b,dict): return self.send_json(400,{"error":"invalid_request"})
            c=conn(); r=c.execute("SELECT * FROM users WHERE username=? AND password=?",(b.get("username"),hashlib.sha256(str(b.get("password","")).encode()).hexdigest())).fetchone()
            if not r: c.close(); return self.send_json(401,{"error":"invalid_credentials"})
            token=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?)",(token,r["id"],)); c.commit(); c.close()
            return self.send_json(200,{"user":user_obj(r),"token":token})
        return self.send_json(404,{"error":"not_found"})
    def do_DELETE(self):
        p=urlparse(self.path).path
        u=self.auth()
        if p.startswith("/api/workspaces/") and "/invitations/" in p:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(unquote(parts[3]),)).fetchone()
            if not w or member_role(c,w["id"],u["id"]) not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE invitations SET revoked=1 WHERE code=?",(parts[5],)); c.commit(); c.close(); return self.send_json(200,{"deleted":True})
        if p.startswith("/api/workspaces/") and "/groups/" in p:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(unquote(parts[3]),)).fetchone(); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],unquote(parts[5]))).fetchone()
            if not g: c.close(); return self.send_json(200,{"deleted":True})
            if g["creator_id"]!=u["id"] and w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("DELETE FROM groups WHERE id=?",(g["id"],)); c.commit()
            c.close(); return self.send_json(200,{"deleted":True})
        if not u: return self.send_json(401,{"error":"unauthorized"})
        if p.startswith("/api/messages/") and p.endswith("/pin"):
            try: mid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); c.execute("DELETE FROM pins WHERE message_id=?",(mid,)); c.commit(); c.close()
            return self.send_json(200,{"unpinned":True})
        if p.startswith("/api/messages/") and "/reactions/" in p:
            try: mid=int(p.split("/")[3]); emoji=unquote(p.split("/reactions/",1)[1])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(mid,u["id"],emoji))
            rr=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone()
            if rr: emit_event(c,rr["channel_id"],"reaction.removed",{"message_id":mid,"emoji":emoji})
            c.commit()
            rs=c.execute("SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall(); c.close()
            return self.send_json(200,{"reactions":[{"emoji":x["emoji"],"count":x["count"],"user_ids":[int(i) for i in x["ids"].split(",")]} for x in rs]})
        if p.startswith("/api/messages/") and p.endswith("/reactions") is False:
            try: mid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            ch=c.execute("SELECT * FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if u["id"]!=r["author_id"] and u["id"]!=w["owner_id"]:
                c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE messages SET deleted=1 WHERE id=?",(mid,)); emit_event(c,r["channel_id"],"message.deleted",{"message_id":mid}); c.commit(); c.close()
            return self.send_json(200,{"deleted":True})
        return self.send_json(404,{"error":"not_found"})

    def do_PATCH(self):
        p=urlparse(self.path).path
        if p.startswith("/api/workspaces/") and "/groups/" in p:
            u=self.auth(); parts=p.split("/"); slug=unquote(parts[3]); handle=unquote(parts[5]); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone(); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],handle)).fetchone()
            if not g: c.close(); return self.send_json(404,{"error":"not_found"})
            if u["id"]!=g["creator_id"] and u["id"]!=w["owner_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            b=self.body()
            if p.endswith("/"+handle) and self.command=="PATCH":
                ids=b.get("user_ids",[]); c.execute("UPDATE groups SET name=?,user_ids=? WHERE id=?",(b.get("name",g["name"]),",".join(str(int(x)) for x in ids),g["id"])); c.commit(); g=c.execute("SELECT * FROM groups WHERE id=?",(g["id"],)).fetchone(); c.close()
                return self.send_json(200,{"group":{"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":[int(x) for x in g["user_ids"].split(",") if x]}})
        if p.startswith("/api/messages/"):
            u=self.auth(); mid=int(p.split("/")[3]); c=conn(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            if r["deleted"]: c.close(); return self.send_json(409,{"error":"deleted"})
            ch=c.execute("SELECT * FROM channels WHERE id=?",(r["channel_id"],)).fetchone(); w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if u["id"]!=r["author_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            b=self.body();            c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(b.get("body",""),datetime.now(timezone.utc).isoformat().replace("+00:00","Z"),mid))
            emit_event(c,r["channel_id"],"message.updated",{"message_id":mid}); c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone(); out=msg_obj(c,r); c.close(); return self.send_json(200,{"message":out})
        if p.startswith("/api/channels/"):
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            try: cid=int(p.split("/")[3])
            except: return self.send_json(404,{"error":"not_found"})
            c=conn(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            role=member_role(c,w["id"],u["id"]); cm=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
            if ch["is_archived"]: c.close(); return self.send_json(423,{"error":"archived"})
            if not cm and u["id"]!=w["owner_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            b=self.body()
            if not isinstance(b,dict) or not isinstance(b.get("topic"),str) or len(b["topic"])>250:
                c.close(); return self.send_json(400,{"error":"invalid_topic"})
            c.execute("UPDATE channels SET topic=? WHERE id=?",(b["topic"],cid)); emit_event(c,cid,"channel.updated"); c.commit()
            ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
            return self.send_json(200,{"channel":ch_obj(ch)})
        if p.startswith("/api/workspaces/") and p!="/api/users/me":
            u=self.auth()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            parts=p.split("/"); slug=unquote(parts[3]); c=conn(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            role=member_role(c,w["id"],u["id"]); b=self.body()
            if len(parts)==5 and parts[4]=="transfer_ownership":
                if role!="owner": c.close(); return self.send_json(403,{"error":"forbidden"})
                target=c.execute("SELECT role FROM memberships WHERE workspace_id=? AND user_id=?",(w["id"],b.get("new_owner_id"))).fetchone()
                if not target or target["role"]!="admin": c.close(); return self.send_json(400,{"error":"target_not_admin"})
                c.execute("UPDATE memberships SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])); c.execute("UPDATE memberships SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],b["new_owner_id"])); c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(b["new_owner_id"],w["id"])); c.commit(); c.close(); return self.send_json(200,{"ok":True})
            if len(parts)==6 and parts[4]=="members":
                if role not in ("owner","admin") or b.get("role") not in ("admin","member","guest"): c.close(); return self.send_json(403 if role not in ("owner","admin") else 400,{"error":"forbidden"})
                target=int(parts[5]); old=c.execute("SELECT role FROM memberships WHERE workspace_id=? AND user_id=?",(w["id"],target)).fetchone()
                if not old or target==w["owner_id"] or (role=="admin" and old["role"]=="admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("UPDATE memberships SET role=? WHERE workspace_id=? AND user_id=?",(b["role"],w["id"],target)); c.commit(); c.close(); return self.send_json(200,{"member":{"user_id":target,"role":b["role"]}})
            if role not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            if not isinstance(b,dict) or any(k not in ("name","join_mode") for k in b) or b.get("join_mode") not in (None,"open","invite_only"): c.close(); return self.send_json(400,{"error":"invalid_workspace"})
            if "name" in b: c.execute("UPDATE workspaces SET name=? WHERE id=?",(b["name"],w["id"]))
            if "join_mode" in b: c.execute("UPDATE workspaces SET join_mode=? WHERE id=?",(b["join_mode"],w["id"]))
            c.commit(); w=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close(); return self.send_json(200,{"workspace":ws_obj(w)})
        if p!="/api/users/me": return self.send_json(404,{"error":"not_found"})
        u=self.auth()
        if not u: return self.send_json(401,{"error":"unauthorized"})
        b=self.body()
        if not isinstance(b,dict) or set(b)-{"display_name","timezone","avatar_url","status_text","status_emoji"}:
            return self.send_json(400,{"error":"invalid_profile"})
        limits={"display_name":128,"timezone":64,"avatar_url":512,"status_text":255,"status_emoji":32}
        if any(not isinstance(v,str) or len(v)>limits[k] for k,v in b.items()): return self.send_json(400,{"error":"invalid_profile"})
        if "timezone" in b:
            try:
                ZoneInfo(b["timezone"])
            except Exception:
                return self.send_json(400,{"error":"invalid_timezone"})
        c=conn()
        for k,v in b.items(): c.execute("UPDATE users SET "+k+"=? WHERE id=?",(v,u["id"]))
        r=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone()
        eid=c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=0").fetchone()[0]
        c.execute("INSERT INTO events(channel_id,event_id,kind,payload) VALUES(0,?,?,?)",(eid,"user.updated",json.dumps({"type":"user.updated","user":user_obj(r)})))
        c.commit(); c.close()
        return self.send_json(200,{"user":user_obj(r)})
if __name__=="__main__": ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()

