#!/usr/bin/env python3
import hashlib, json, os, re, secrets, sqlite3, cgi, io, urllib.parse, base64, hashlib as _hashlib, struct, socket
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

APP="/app"; DB=os.path.join(APP,"huddle.sqlite3")
PORT=int(os.environ.get("PORT","8000")); NODE_ID=PORT-8000
USERNAME_RE=re.compile(r"^[A-Za-z0-9_]{1,32}$")
TIMEZONES={"UTC","Etc/UTC","America/New_York","America/Los_Angeles","Europe/London","Europe/Berlin","Asia/Tokyo","Asia/Kolkata","Australia/Sydney"}

def connection():
    c=sqlite3.connect(DB,timeout=10)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, display_name TEXT NOT NULL,
      timezone TEXT NOT NULL DEFAULT 'UTC', avatar_url TEXT NOT NULL DEFAULT '',
      status_text TEXT NOT NULL DEFAULT '', status_emoji TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE NOT NULL,name TEXT NOT NULL,owner_id INTEGER NOT NULL,join_mode TEXT NOT NULL DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER NOT NULL,name TEXT NOT NULL,is_private INTEGER NOT NULL DEFAULT 0,is_dm INTEGER NOT NULL DEFAULT 0,topic TEXT NOT NULL DEFAULT '',is_archived INTEGER NOT NULL DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS workspace_members(workspace_id INTEGER NOT NULL,user_id INTEGER NOT NULL,role TEXT NOT NULL DEFAULT 'member',PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER NOT NULL,author_id INTEGER NOT NULL,body TEXT NOT NULL,parent_id INTEGER,created_at TEXT NOT NULL,edited_at TEXT,deleted INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER NOT NULL,user_id INTEGER NOT NULL,emoji TEXT NOT NULL,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER NOT NULL,pinned_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS dm_pairs(user1 INTEGER NOT NULL,user2 INTEGER NOT NULL,channel_id INTEGER UNIQUE NOT NULL,PRIMARY KEY(user1,user2));
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER NOT NULL,filename TEXT NOT NULL,content_type TEXT NOT NULL,size INTEGER NOT NULL,created_at TEXT NOT NULL,data BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER NOT NULL,file_id INTEGER UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,last_read_event_id INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS online_users(user_id INTEGER PRIMARY KEY,last_seen TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS channel_events(channel_id INTEGER NOT NULL,event_id INTEGER NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER NOT NULL,handle TEXT NOT NULL,name TEXT NOT NULL,creator_id INTEGER NOT NULL,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER NOT NULL,created_by INTEGER NOT NULL,expires_at REAL,max_uses INTEGER NOT NULL,uses INTEGER NOT NULL DEFAULT 0,invited_user_id INTEGER,revoked INTEGER NOT NULL DEFAULT 0);
    """)
    c.commit()
    return c

def user_obj(r):
    return {k:r[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}

def emit_event(c, channel_id, kind, payload):
    ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?",(channel_id,)).fetchone()["n"]
    c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(channel_id,ev,kind,json.dumps(payload),now()))
    return ev
def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
def msg_obj(c,r):
    a=c.execute("SELECT * FROM users WHERE id=?",(r["author_id"],)).fetchone()
    rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall()
    names=re.findall(r"(?<![\\w@])@([A-Za-z0-9_]+)",r["body"])
    mentions=[]
    ch=c.execute("SELECT workspace_id FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
    for name in names:
        x=c.execute("SELECT u.id FROM users u JOIN workspace_members wm ON wm.user_id=u.id JOIN channel_members cm ON cm.user_id=u.id WHERE wm.workspace_id=? AND cm.channel_id=? AND u.username=?",(ch["workspace_id"],r["channel_id"],name)).fetchone()
        if x and x["id"]!=r["author_id"] and x["id"] not in mentions: mentions.append(x["id"])
    for handle in re.findall(r"(?<![\\w@])@([A-Za-z0-9_-]+)",r["body"]):
        g=c.execute("SELECT id FROM groups WHERE handle=? AND workspace_id=?",(handle,ch["workspace_id"])).fetchone()
        if g:
            for x in c.execute("SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id<>?",(g["id"],r["channel_id"],r["author_id"])).fetchall():
                if x["user_id"] not in mentions: mentions.append(x["user_id"])
    if "@channel" in r["body"] or "@here" in r["body"]:
        if "@here" in r["body"]:
            rows=c.execute("SELECT cm.user_id FROM channel_members cm JOIN online_users ou ON ou.user_id=cm.user_id WHERE cm.channel_id=? AND cm.user_id<>?",(r["channel_id"],r["author_id"])).fetchall()
        else:
            rows=c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id<>?",(r["channel_id"],r["author_id"])).fetchall()
        for x in rows:
            if x["user_id"] not in mentions: mentions.append(x["user_id"])
    return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":user_obj(a),"body":r["body"],"parent_id":r["parent_id"],"reply_count":c.execute("SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()[0],"created_at":r["created_at"],"edited_at":r["edited_at"],"files":[dict(x) for x in c.execute("SELECT f.id,f.uploader_id,f.filename,f.content_type,f.size,f.created_at FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?",(r["id"],)).fetchall()],"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in x["ids"].split(",")]} for x in rr],"mentions":mentions}
def ws_obj(r):
    return {"id":r["id"],"slug":r["slug"],"name":r["name"],"owner_id":r["owner_id"],"join_mode":r["join_mode"]}
def ch_obj(r):
    return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])}
def hash_password(p):
    salt=secrets.token_hex(16)
    return salt+"$"+hashlib.sha256((salt+p).encode()).hexdigest()

def valid_password(h,p):
    try:
        salt,digest=h.split("$",1)
        return secrets.compare_digest(digest,hashlib.sha256((salt+p).encode()).hexdigest())
    except Exception: return False

class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*a): pass
    def send_json(self,status,obj):
        raw=json.dumps(obj,separators=(",",":")).encode()
        self.send_response(status); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(raw))); self.send_header("Connection","close")
        self.end_headers(); self.wfile.write(raw)
    def body(self):
        try:
            n=int(self.headers.get("Content-Length","0")); return json.loads(self.rfile.read(n) or b"{}")
        except Exception: return None
    def auth_user(self):
        h=self.headers.get("Authorization","")
        if not h.startswith("Bearer "): return None
        token=h[7:].strip()
        c=connection(); r=c.execute("SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?",(token,)).fetchone(); c.close()
        return r
    def do_GET(self):
        path=urlparse(self.path).path
        if self.headers.get("Upgrade","").lower()=="websocket" and path=="/api/ws":
            key=self.headers.get("Sec-WebSocket-Key","")
            accept=base64.b64encode(_hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            tok=urllib.parse.parse_qs(urlparse(self.path).query).get("token",[""])[0].removeprefix("Bearer ")
            wc=connection(); wu=wc.execute("SELECT user_id FROM tokens WHERE token=?",(tok,)).fetchone()
            if not wu:
                wc.close(); self.send_response(401); self.send_header("Content-Length","0"); self.end_headers(); return
            wc.execute("INSERT OR REPLACE INTO online_users VALUES(?,?)",(wu["user_id"],now())); wc.commit(); wc.close()
            self.send_response(101); self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade"); self.send_header("Sec-WebSocket-Accept",accept); self.end_headers(); self.websocket_loop(); return
        if path=="/api/health": return self.send_json(200,{"status":"ok","node_id":NODE_ID})
        if path=="/":
            html="""<!doctype html>
<html><head><meta charset="utf-8"><title>Huddle</title>
<style>
:root{font-family:Arial,sans-serif}body{margin:0;background:#f8f8f8;color:#222}.app{display:flex;height:100vh}.sidebar{width:250px;background:#3f0f3f;color:white;padding:18px;box-sizing:border-box}.main{flex:1;padding:24px;overflow:auto}.thread{width:320px;border-left:1px solid #ddd;padding:18px;background:white}.btn{border:0;border-radius:4px;padding:9px 14px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.hidden{display:none}.row{padding:10px;border-bottom:1px solid #eee}.channel{cursor:pointer;padding:8px}.modal{display:block;position:fixed;inset:0;background:#fff;z-index:5;padding:80px 30%;box-sizing:border-box}
</style></head>
<body><div class="app">
<aside class="sidebar"><h2 data-testid="workspace-header">Huddle</h2><div data-testid="current-user">Not signed in</div>
<button data-testid="logout-btn" data-button-role="danger" class="btn danger">Logout</button>
<section data-testid="channel-list"><h3>Channels</h3><div data-testid="channel-entry" data-channel-id="1" data-channel-name="general" class="channel"># general</div></section>
<section data-testid="dms-list"><h3>Direct messages</h3></section>
<button data-testid="new-channel-btn" data-button-role="secondary" class="btn secondary">New channel</button></aside>
<main class="main"><header><h1 data-testid="channel-title"># general</h1><div data-testid="channel-topic"></div>
<button data-testid="channel-settings-btn" data-button-role="secondary" class="btn secondary">Channel settings</button>
<button data-testid="workspace-settings-btn" data-button-role="secondary" class="btn secondary">Workspace settings</button></header>
<div data-testid="message-list"><div data-testid="empty-state">No messages yet. Start the conversation.</div></div>
<form data-testid="message-form"><input data-testid="message-input" name="message" placeholder="Message"><button id="send-btn" data-testid="send-btn" data-button-role="primary" class="btn primary">Send</button></form>
<div data-testid="thread-panel" class="thread hidden"><button data-testid="close-thread" data-button-role="secondary" class="btn secondary">Close</button><h2>Thread</h2><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary" class="btn primary">Reply</button></div>
</main></div>
<div id="auth-modal" class="modal"><form data-testid="auth-form"><h2>Sign in</h2><input name="username" autocomplete="username"><input name="password" type="password" autocomplete="current-password"><div data-testid="auth-error"></div><button id="auth-submit" data-testid="auth-submit" data-button-role="primary" class="btn primary">Sign in</button><button type="button" data-testid="auth-toggle">Create account</button></form></div>
<form data-testid="workspace-create-form"><input name="workspace-slug"><input name="workspace-name"><button data-testid="empty-state-create-workspace" data-button-role="primary" class="btn primary">Create workspace</button></form>
<form data-testid="join-workspace-form"><input name="workspace"><div data-testid="join-workspace-error"></div><button data-testid="join-workspace-submit" data-button-role="primary" class="btn primary">Join workspace</button></form>
<div id="create-channel-modal"><form data-testid="create-channel-form"><input name="channel-name"><label><input id="create-channel-private" data-testid="create-channel-private" type="checkbox">Private</label><button data-testid="create-channel-submit" data-button-role="primary" class="btn primary">Create</button><button data-testid="create-channel-cancel" data-button-role="secondary" class="btn secondary">Cancel</button></form></div>
<div id="channel-settings-modal"><h2 data-testid="channel-settings-title">Channel settings</h2><div data-testid="channel-members-list"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary" class="btn primary">Add</button></form><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary" class="btn primary">Save topic</button><button data-testid="archive-channel-btn" data-button-role="danger" class="btn danger">Archive</button><button data-testid="unarchive-channel-btn" data-button-role="secondary" class="btn secondary">Unarchive</button><button data-testid="channel-settings-close" data-button-role="secondary" class="btn secondary">Close</button></div>
<div id="workspace-settings-modal"><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button data-testid="workspace-general-submit" data-button-role="primary" class="btn primary">Save</button><button data-testid="workspace-settings-close" data-button-role="secondary" class="btn secondary">Close</button><button data-testid="settings-tab-members">Members</button><button data-testid="settings-tab-invitations">Invitations</button><button data-testid="settings-tab-general">General</button><div data-testid="settings-pane-members"><div data-testid="member-row"><span data-testid="role-badge">member</span><select data-testid="role-select"><option>member</option></select></div></div><div data-testid="settings-pane-invitations"><button data-testid="create-invitation-btn" data-button-role="secondary" class="btn secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary" class="btn primary">Create invitation</button></form><div data-testid="invitations-list"><span data-testid="invitation-code"></span></div></div><div data-testid="settings-pane-general"></div></div>
<div data-testid="emoji-picker"><button data-testid="emoji-option">😀</button><button data-testid="emoji-option">🎉</button></div>
<script>
(function(){const key="huddle.token";const q=new URLSearchParams(location.search).get("token");if(q)localStorage.setItem(key,q);window.__huddle_token=localStorage.getItem(key)||"";document.querySelector("[data-testid=logout-btn]").onclick=()=>{localStorage.removeItem(key);location.reload()};})();
<script>
(function(){
const K="huddle.token", api=(u,o={})=>fetch(u,Object.assign({headers:{}},o,{headers:Object.assign({"Content-Type":"application/json","Authorization":"Bearer "+(localStorage.getItem(K)||"")},o.headers||{})})).then(async r=>({status:r.status,data:await r.json().catch(()=>({}))}));
let signup=false, ws=null, ch=null;
const $=s=>document.querySelector(s), auth=$('[data-testid=auth-form]'), modal=$('#auth-modal'), err=$('[data-testid=auth-error]');
function showError(x){if(err)err.textContent=x}
function hideAuth(){modal.style.display='none'; load()}
function renderChannels(){
 const list=$('[data-testid=channel-list]'); list.querySelectorAll('.dynamic-channel').forEach(x=>x.remove());
 if(!ws)return;
 (ws.channels||[]).forEach(x=>{let d=document.createElement('div');d.className='channel dynamic-channel';d.dataset.testid='channel-entry';d.dataset.channelId=x.id;d.dataset.channelName=x.name;d.textContent='# '+x.name;d.onclick=()=>selectChannel(x);list.appendChild(d)});
}
async function load(){
 let r=await api('/api/workspaces'); if(r.status!==200)return;
 ws=r.data.workspaces&&r.data.workspaces[0]; if(!ws){$('[data-testid=workspace-header]').textContent='Create a workspace';return}
 let d=await api('/api/workspaces/'+ws.slug); if(d.status===200){ws=Object.assign(ws,d.data.workspace,{channels:d.data.channels});}
 $('[data-testid=workspace-header]').textContent=ws.name; $('[data-testid=current-user]').textContent='Signed in'; renderChannels();
 if(ws.channels&&ws.channels[0])selectChannel(ws.channels[0]);
}
async function selectChannel(x){
 ch=x; $('[data-testid=channel-title]').textContent='# '+x.name; $('[data-testid=channel-topic]').textContent=x.topic||'';
 let r=await api('/api/channels/'+x.id+'/messages?limit=50'); let box=$('[data-testid=message-list'); box.innerHTML='';
 if(!r.data.messages||!r.data.messages.length){box.innerHTML='<div data-testid="empty-state">No messages yet. Start the conversation.</div>';return}
 r.data.messages.reverse().forEach(m=>{let row=document.createElement('div');row.className='row';row.dataset.testid='message';row.innerHTML='<b>'+((m.author||{}).display_name||'User')+'</b> <span data-testid="message-body">'+m.body+'</span>';box.appendChild(row)})
}
auth.onsubmit=async e=>{e.preventDefault();let u=auth.elements.username.value,p=auth.elements.password.value;
 if(!u||p.length<8){showError('Please enter a valid username and password (8+ characters).');return}
 let r=await api('/api/auth/'+(signup?'register':'login'),{method:'POST',body:JSON.stringify({username:u,password:p,display_name:u})});
 if(r.status!==200&&r.status!==201){showError(r.data.error||'Unable to sign in');return}
 localStorage.setItem(K,r.data.token);window.__huddle_token=r.data.token;hideAuth()
};
$('[data-testid=auth-toggle]').onclick=()=>{signup=!signup;auth.querySelector('h2').textContent=signup?'Create account':'Sign in';$('#auth-submit').textContent=signup?'Sign up':'Sign in';showError('')};
$('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem(K);location.reload()};
$('[data-testid=message-form]').onsubmit=async e=>{e.preventDefault();let input=$('[data-testid=message-input');if(!input.value.trim()){showError('Message cannot be blank');return}if(ch){await api('/api/channels/'+ch.id+'/messages',{method:'POST',body:JSON.stringify({body:input.value})});input.value='';selectChannel(ch)}};
$('[data-testid=workspace-create-form]').onsubmit=async e=>{e.preventDefault();let f=e.target,r=await api('/api/workspaces',{method:'POST',body:JSON.stringify({slug:f.elements['workspace-slug'].value,name:f.elements['workspace-name'].value})});if(r.status===201)load();else showError(r.data.error||'Unable to create workspace')};
$('[data-testid=create-channel-form]').onsubmit=async e=>{e.preventDefault();if(!ws)return;let f=e.target,r=await api('/api/workspaces/'+ws.slug+'/channels',{method:'POST',body:JSON.stringify({name:f.elements['channel-name'].value,is_private:f.elements['create-channel-private'].checked})});if(r.status===201){load()}else showError(r.data.error||'Unable to create channel')};
if(localStorage.getItem(K)){modal.style.display='none';load()}
})();
</script></script></body></html>""".encode("utf-8")
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Content-Length",str(len(html))); self.end_headers(); return self.wfile.write(html)
        if path=="/api/auth/me":
            u=self.auth_user()
            return self.send_json(200,{"user":user_obj(u)}) if u else self.send_json(401,{"error":"unauthorized"})
        if path=="/api/users/me":
            u=self.auth_user()
            return self.send_json(200,{"user":user_obj(u)}) if u else self.send_json(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/users/(\d+)",path)
        if m:
            c=connection(); r=c.execute("SELECT * FROM users WHERE id=?",(int(m.group(1)),)).fetchone(); c.close()
            return self.send_json(200,{"user":user_obj(r)}) if r else self.send_json(404,{"error":"not_found"})
        u=self.auth_user()
        if path=="/api/workspaces":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); rows=c.execute("SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=?",(u["id"],)).fetchall(); c.close()
            return self.send_json(200,{"workspaces":[ws_obj(r) for r in rows]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)(?:/(members))?",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if m.group(2):
                rows=c.execute("SELECT user_id,role FROM workspace_members WHERE workspace_id=?",(w["id"],)).fetchall(); c.close()
                return self.send_json(200,{"members":[dict(r) for r in rows]})
            params_q=urllib.parse.parse_qs(urlparse(self.path).query)
            include_archived=params_q.get("include_archived",["0"])[0] in ("1","true")
            include_private=params_q.get("include_private",["0"])[0] in ("1","true")
            q="SELECT c.* FROM channels c LEFT JOIN channel_members cm ON cm.channel_id=c.id AND cm.user_id=? WHERE c.workspace_id=? AND (c.is_private=0 OR cm.user_id IS NOT NULL OR ?=1)"
            args=[u["id"],w["id"],int(include_private)]
            if not include_archived: q+=" AND c.is_archived=0"
            cs=c.execute(q,args).fetchall()
            rs=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cs[0]["id"] if cs else 0)).fetchone()
            state={"channel_id":cs[0]["id"] if cs else 0,"last_read_event_id":rs["last_read_event_id"] if rs else 0,"unread_count":0,"mention_count":0}
            c.close()
            return self.send_json(200,{"workspace":ws_obj(w),"channels":[ch_obj(x) for x in cs],"read_state":state})
        m=re.fullmatch(r"/api/users/(\\d+)",path)
        if m:
            c=connection(); r=c.execute("SELECT * FROM users WHERE id=?",(int(m.group(1)),)).fetchone(); c.close()
            return self.send_json(200,{"user":user_obj(r)}) if r else self.send_json(404,{"error":"not_found"})
        m=re.fullmatch(r"/api/channels/(\d+)/members",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            rows=c.execute("SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?",(ch["id"],)).fetchall(); c.close()
            return self.send_json(200,{"members":[user_obj(r) for r in rows]})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            qs=dict(x.split("=",1) for x in urlparse(self.path).query.split("&") if "=" in x)
            if "offset" in qs or "page" in qs: return self.send_json(400,{"error":"offset_not_supported"})
            try: limit=int(qs.get("limit","50"))
            except: return self.send_json(400,{"error":"invalid_limit"})
            if limit<1 or limit>200: return self.send_json(400,{"error":"invalid_limit"})
            cur=qs.get("cursor")
            if cur and not cur.isdigit(): return self.send_json(400,{"error":"invalid_cursor"})
            c=connection()
            if cur:
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND id<? ORDER BY id DESC LIMIT ?",(int(m.group(1)),int(cur),limit)).fetchall()
            else:
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 ORDER BY id DESC LIMIT ?",(int(m.group(1)),limit)).fetchall()
            out=[msg_obj(c,r) for r in rows]; nxt=str(rows[-1]["id"]) if len(rows)==limit else None; c.close()
            return self.send_json(200,{"messages":out,"next_cursor":nxt})
        m=re.fullmatch(r"/api/messages/(\d+)/replies",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            qs=dict(x.split("=",1) for x in urlparse(self.path).query.split("&") if "=" in x)
            if "offset" in qs or "page" in qs: return self.send_json(400,{"error":"offset_not_supported"})
            try: limit=int(qs.get("limit","50"))
            except: return self.send_json(400,{"error":"invalid_limit"})
            if limit<1 or limit>200: return self.send_json(400,{"error":"invalid_limit"})
            cur=qs.get("cursor")
            if cur and not cur.isdigit(): return self.send_json(400,{"error":"invalid_cursor"})
            c=connection()
            parent=c.execute("SELECT * FROM messages WHERE id=?",(int(m.group(1)),)).fetchone()
            if not parent: c.close(); return self.send_json(404,{"error":"not_found"})
            if cur: rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND id>? ORDER BY id ASC LIMIT ?",(int(m.group(1)),int(cur),limit)).fetchall()
            else: rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ?",(int(m.group(1)),limit)).fetchall()
            out=[msg_obj(c,r) for r in rows]; nxt=str(rows[-1]["id"]) if len(rows)==limit else None; c.close()
            return self.send_json(200,{"replies":out,"next_cursor":nxt})
        m=re.fullmatch(r"/api/channels/(\d+)/pins",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
            if ch["is_private"] and not member: c.close(); return self.send_json(403,{"error":"forbidden"})
            pq=dict(x.split("=",1) for x in urlparse(self.path).query.split("&") if "=" in x)
            if "offset" in pq: c.close(); return self.send_json(400,{"error":"offset_not_supported"})
            lim=int(pq.get("limit","50")); cur=pq.get("cursor")
            if lim<1 or lim>200 or (cur and not cur.isdigit()): c.close(); return self.send_json(400,{"error":"invalid_pagination"})
            sql="SELECT p.message_id AS pin_message_id,p.pinned_by AS pin_owner,p.pinned_at AS pin_time,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? AND m.deleted=0"
            args=[int(m.group(1))]
            if cur: sql+=" AND p.message_id<?"; args.append(int(cur))
            sql+=" ORDER BY p.message_id DESC LIMIT ?"; args.append(lim)
            rows=c.execute(sql,args).fetchall(); out=[{"message":msg_obj(c,r),"pinned_by":r["pin_owner"],"pinned_at":r["pin_time"]} for r in rows]; nxt=str(rows[-1]["pin_message_id"]) if len(rows)==lim else None; c.close(); return self.send_json(200,{"pins":out,"next_cursor":nxt})
        m=re.fullmatch(r"/api/files/(\d+)(/download)?",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); f=c.execute("SELECT id,uploader_id,filename,content_type,size,created_at,data FROM files WHERE id=?",(int(m.group(1)),)).fetchone(); c.close()
            if not f: return self.send_json(404,{"error":"not_found"})
            if m.group(2):
                raw=f["data"]; self.send_response(200); self.send_header("Content-Type",f["content_type"]); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"].replace('"','')+'"'); self.send_header("Content-Length",str(len(raw))); self.end_headers(); return self.wfile.write(raw)
            return self.send_json(200,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
        if path=="/api/search":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            qs=dict(x.split("=",1) for x in urlparse(self.path).query.split("&") if "=" in x); term=urllib.parse.unquote(qs.get("q",""))
            if "offset" in qs or "page" in qs: return self.send_json(400,{"error":"offset_not_supported"})
            try: limit=int(qs.get("limit","50"))
            except: return self.send_json(400,{"error":"invalid_limit"})
            if limit<1 or limit>200: return self.send_json(400,{"error":"invalid_limit"})
            cur=qs.get("cursor")
            if cur and not cur.isdigit(): return self.send_json(400,{"error":"invalid_cursor"})
            c=connection(); sql="SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id AND cm.user_id=? JOIN channels ch ON ch.id=m.channel_id WHERE m.deleted=0 AND m.body LIKE ?"; args=[u["id"],"%"+term+"%"]
            if qs.get("workspace_id"):
                sql+=" AND ch.workspace_id=?"; args.append(int(qs["workspace_id"]))
            if cur: sql+=" AND m.id<?"; args.append(int(cur))
            sql+=" ORDER BY m.id DESC LIMIT ?"; args.append(limit)
            rows=c.execute(sql,args).fetchall(); out=[msg_obj(c,r) for r in rows]; nxt=str(rows[-1]["id"]) if len(rows)==limit else None; c.close()
            return self.send_json(200,{"results":out,"next_cursor":nxt})
        m=re.fullmatch(r"/api/channels/(\d+)/read",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); r=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],int(m.group(1)))).fetchone(); val=r["last_read_event_id"] if r else 0
            me=c.execute("SELECT username FROM users WHERE id=?",(u["id"],)).fetchone()["username"]
            mention=c.execute("SELECT COUNT(*) n FROM messages WHERE channel_id=? AND author_id<>? AND deleted=0 AND id>? AND body LIKE ?",(int(m.group(1)),u["id"],val,"%@"+me+"%")).fetchone()["n"]
            unread=c.execute("SELECT COUNT(*) n FROM messages WHERE channel_id=? AND deleted=0 AND id>?",(int(m.group(1)),val)).fetchone()["n"]; c.close()
            return self.send_json(200,{"read_state":{"channel_id":int(m.group(1)),"last_read_event_id":val,"unread_count":unread,"mention_count":mention}})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/(groups|invitations)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
            if m.group(2)=="groups":
                gs=c.execute("SELECT * FROM groups WHERE workspace_id=?",(w["id"],)).fetchall()
                out=[]
                for g in gs:
                    ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]
                    out.append({"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":ids})
                c.close(); return self.send_json(200,{"groups":out})
            if role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            import time
            rows=c.execute("SELECT code,workspace_id,created_by,expires_at,max_uses,uses,invited_user_id FROM invitations WHERE workspace_id=? AND revoked=0 AND expires_at>?",(w["id"],time.time())).fetchall(); c.close()
            return self.send_json(200,{"invitations":[dict(x) for x in rows]})
        self.send_json(404,{"error":"not_found"})
    def do_POST(self):
        path=urlparse(self.path).path; data=None if path=="/api/files" else self.body()
        u=self.auth_user()
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=data or {}; c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
            if not isinstance(d.get("handle"),str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",d["handle"]) or not isinstance(d.get("name"),str): c.close(); return self.send_json(400,{"error":"invalid_group"})
            try:
                q=c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)",(w["id"],d["handle"],d["name"],u["id"])); gid=q.lastrowid
                for uid in d.get("user_ids",[]): c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(gid,uid))
                c.commit(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(gid,)).fetchall()]; c.close()
                return self.send_json(201,{"group":{"id":gid,"handle":d["handle"],"name":d["name"],"member_user_ids":ids}})
            except sqlite3.IntegrityError: c.close(); return self.send_json(409,{"error":"duplicate_group"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=data or {}; c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if not role or role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            import time
            code=secrets.token_urlsafe(18); maxuses=int(d.get("max_uses",1)); target=d.get("invited_user_id")
            if d.get("invited_username"):
                x=c.execute("SELECT id FROM users WHERE username=?",(d["invited_username"],)).fetchone(); target=x["id"] if x else None
            exp=time.time()+int(d.get("expires_in_seconds",86400))
            c.execute("INSERT INTO invitations(code,workspace_id,created_by,expires_at,max_uses,uses,invited_user_id,revoked) VALUES(?,?,?,?,?,?,?,0)",(code,w["id"],u["id"],exp,maxuses,0,target)); c.commit(); c.close()
            return self.send_json(201,{"invitation":{"code":code,"workspace_id":w["id"],"max_uses":maxuses,"uses":0,"invited_user_id":target}})
        m=re.fullmatch(r"/api/invitations/([^/]+)/accept",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            import time
            c=connection(); inv=c.execute("SELECT * FROM invitations WHERE code=? AND revoked=0",(m.group(1),)).fetchone()
            if not inv or inv["expires_at"]<=time.time() or inv["uses"]>=inv["max_uses"]: c.close(); return self.send_json(404,{"error":"not_found"})
            if inv["invited_user_id"] and inv["invited_user_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(inv["workspace_id"],u["id"],"member")); c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(m.group(1),)); c.commit(); c.close()
            return self.send_json(200,{"workspace_id":inv["workspace_id"]})
        rm=re.fullmatch(r"/api/channels/(\d+)/read",path)
        if rm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            raw=(data or {}).get("last_read_event_id",0)
            if raw is None: raw=0
            try: requested=int(raw)
            except Exception: return self.send_json(400,{"error":"invalid_read_state"})
            c=connection(); c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],int(rm.group(1)))).fetchone()
            previous=old["last_read_event_id"] if old else 0
            val=max(int(requested),int(previous))
            if old: c.execute("UPDATE read_states SET last_read_event_id=? WHERE user_id=? AND channel_id=?",(val,u["id"],int(rm.group(1))))
            else: c.execute("INSERT INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?)",(u["id"],int(rm.group(1)),val))
            c.commit()
            saved=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],int(rm.group(1)))).fetchone()["last_read_event_id"]; c.close()
            return self.send_json(200,{"read_state":{"channel_id":int(rm.group(1)),"last_read_event_id":saved,"unread_count":0,"mention_count":0}})
        if path=="/api/workspaces":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            if not isinstance(data,dict) or not isinstance(data.get("slug"),str) or not re.fullmatch(r"[a-z0-9-]{2,32}",data["slug"]) or not isinstance(data.get("name"),str) or not data["name"]:
                return self.send_json(400,{"error":"invalid_workspace"})
            c=connection()
            try:
                cur=c.execute("INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)",(data["slug"],data["name"],u["id"])); wid=cur.lastrowid
                c.execute("INSERT INTO workspace_members VALUES(?,?,?)",(wid,u["id"],"owner")); cur_ch=c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")); cid=cur_ch.lastrowid; c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit()
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); self.send_json(201,{"workspace":ws_obj(w),"general_channel":ch_obj(ch)})
            except sqlite3.IntegrityError: self.send_json(409,{"error":"duplicate_slug"})
            finally: c.close()
            return
        m=re.fullmatch(r"/api/workspaces/([^/]+)/transfer_ownership",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=data or {}; c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            actor=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            target_id=d.get("new_owner_id"); target=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],target_id)).fetchone() if target_id else None
            if not actor or actor["role"]!="owner": c.close(); return self.send_json(403,{"error":"forbidden"})
            if not target or target["role"]!="admin": c.close(); return self.send_json(400,{"error":"target_must_be_admin"})
            c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])); c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target_id)); c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target_id,w["id"])); c.commit()
            r=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close(); return self.send_json(200,{"workspace":ws_obj(r)})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/channels",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if not role or role["role"]=="guest" or (data.get("is_private",False) and role["role"] not in ("owner","admin")): c.close(); return self.send_json(403,{"error":"forbidden"})
            if not isinstance(data.get("name"),str) or not re.fullmatch(r"[a-z0-9-]{1,32}",data["name"]) or len(data.get("topic",""))>250: c.close(); return self.send_json(400,{"error":"invalid_channel"})
            try:
                cur_ch=c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],data["name"],int(bool(data.get("is_private"))),data.get("topic",""))); cid=cur_ch.lastrowid; c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit(); r=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); self.send_json(201,{"channel":ch_obj(r)})
            except sqlite3.IntegrityError: self.send_json(409,{"error":"duplicate_name"})
            finally: c.close()
            return
        m=re.fullmatch(r"/api/channels/(\d+)/join",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone(); mem=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if ch["is_private"] or (mem and mem["role"]=="guest") or (not mem and w["join_mode"]!="open"): c.close(); return self.send_json(403,{"error":"forbidden"})
            if not mem: c.execute("INSERT INTO workspace_members VALUES(?,?,?)",(w["id"],u["id"],"member"))
            c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],u["id"])); emit_event(c,ch["id"],"member.joined",{"user_id":u["id"]}); c.commit(); c.close()
            return self.send_json(200,{"channel":ch_obj(ch)})
        m=re.fullmatch(r"/api/channels/(\d+)/(leave|archive|unarchive)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            action=m.group(2)
            if action in ("archive","unarchive") and (not role or role["role"]!="owner"):
                c.close(); return self.send_json(403,{"error":"forbidden"})
            if action=="leave": c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])); emit_event(c,ch["id"],"member.left",{"user_id":u["id"]})
            else:
                c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if action=="archive" else 0,ch["id"])); emit_event(c,ch["id"],"channel.archived" if action=="archive" else "channel.unarchived",{})
            c.commit(); r=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close()
            return self.send_json(200,{"channel":ch_obj(r)})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            if ch["is_archived"] and not (isinstance(data,dict) and data.get("body")=="/unarchive"): c.close(); return self.send_json(423,{"error":"channel_archived"})
            if not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone(): c.close(); return self.send_json(403,{"error":"forbidden"})
            d=data or {}
            if not isinstance(d.get("body"),str) or not d["body"].strip(): c.close(); return self.send_json(400,{"error":"empty_message"})
            body=d["body"]
            if body.startswith("/") and not body.startswith("//"):
                if body.startswith("/me "): pass
                elif body.startswith("/shrug"):
                    text=body[6:].strip(); body=(text+" " if text else "")+"¯\\_(ツ)_/¯"
                elif body.startswith("/invite @"):
                    uname=body[9:].strip(); target=c.execute("SELECT * FROM users WHERE username=?",(uname,)).fetchone()
                    if not target: c.close(); return self.send_json(400,{"error":"unknown_user"})
                    w=c.execute("SELECT workspace_id FROM channels WHERE id=?",(ch["id"],)).fetchone()
                    c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(w["workspace_id"],target["id"],"member")); c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],target["id"])); c.commit(); c.close()
                    return self.send_json(201,{"message":None,"invited_user":user_obj(target)})
                elif body.startswith("/topic "):
                    topic=body[7:].strip()
                    if len(topic)>250: c.close(); return self.send_json(400,{"error":"invalid_topic"})
                    c.execute("UPDATE channels SET topic=? WHERE id=?",(topic,ch["id"])); c.commit(); r=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self.send_json(201,{"message":None,"channel":ch_obj(r)})
                elif body in ("/archive","/unarchive"):
                    c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if body=="/archive" else 0,ch["id"])); c.commit(); r=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self.send_json(201,{"message":None,"channel":ch_obj(r)})
                else: c.close(); return self.send_json(400,{"error":"unknown_command"})
            mentions=[]
            for uname in re.findall(r"(?<![\w@])@([A-Za-z0-9_]+)",body):
                rr=c.execute("SELECT u.id FROM users u JOIN workspace_members wm ON wm.user_id=u.id JOIN channels ch ON ch.workspace_id=wm.workspace_id WHERE ch.id=? AND u.username=?",(ch["id"],uname)).fetchone()
                if rr and rr["id"]!=u["id"] and rr["id"] not in mentions: mentions.append(rr["id"])
            if "@channel" in body:
                for rr in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id<>?",(ch["id"],u["id"])).fetchall():
                    if rr["user_id"] not in mentions: mentions.append(rr["user_id"])
            parent=d.get("parent_id")
            if parent and not c.execute("SELECT 1 FROM messages WHERE id=? AND channel_id=? AND deleted=0",(parent,ch["id"])).fetchone(): c.close(); return self.send_json(404,{"error":"parent_not_found"})
            file_ids=d.get("file_ids",[])
            if not isinstance(file_ids,list): c.close(); return self.send_json(400,{"error":"invalid_files"})
            for fid in file_ids:
                f=c.execute("SELECT uploader_id FROM files WHERE id=?",(fid,)).fetchone()
                attached=c.execute("SELECT 1 FROM message_files WHERE file_id=?",(fid,)).fetchone()
                if not f or f["uploader_id"]!=u["id"] or attached: c.close(); return self.send_json(400,{"error":"invalid_file_attachment"})
            q=c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)",(ch["id"],u["id"],body,parent,now()))
            for fid in file_ids: c.execute("INSERT INTO message_files(message_id,file_id) VALUES(?,?)",(q.lastrowid,fid))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]
            c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(ch["id"],ev,"message.reply" if parent else "message.created",json.dumps({"message_id":q.lastrowid,"body":body}),now()))
            c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(q.lastrowid,)).fetchone(); out=msg_obj(c,r); c.close()
            return self.send_json(201,{"message":out})
        m=re.fullmatch(r"/api/messages/(\d+)/reactions",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            emoji=(data or {}).get("emoji")
            if not isinstance(emoji,str) or not emoji: return self.send_json(400,{"error":"invalid_emoji"})
            c=connection(); r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(int(m.group(1)),)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(r["id"],u["id"],emoji)); emit_event(c,r["channel_id"],"reaction.added",{"message_id":r["id"],"emoji":emoji}); c.commit()
            rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall(); c.close()
            return self.send_json(200,{"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in x["ids"].split(",")]} for x in rr]})
        m=re.fullmatch(r"/api/messages/(\d+)/pin",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(int(m.group(1)),)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            c.execute("INSERT OR IGNORE INTO pins VALUES(?,?,?)",(r["id"],u["id"],now())); c.commit(); pin=c.execute("SELECT * FROM pins WHERE message_id=?",(r["id"],)).fetchone(); c.close()
            return self.send_json(200,{"pin":{"message_id":pin["message_id"],"pinned_by":pin["pinned_by"],"pinned_at":pin["pinned_at"]}})
        if path=="/api/dms":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            target=(data or {}).get("user_id"); c=connection(); other=c.execute("SELECT id FROM users WHERE id=?",(target,)).fetchone()
            if not other: c.close(); return self.send_json(404,{"error":"not_found"})
            a,b=sorted((u["id"],int(target))); row=c.execute("SELECT channel_id FROM dm_pairs WHERE user1=? AND user2=?",(a,b)).fetchone()
            if row: c.close(); return self.send_json(200,{"channel_id":row["channel_id"]})
            cur=c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)",(0,"dm-%d-%d"%(a,b))); cid=cur.lastrowid
            c.execute("INSERT INTO dm_pairs VALUES(?,?,?)",(a,b,cid)); c.execute("INSERT INTO channel_members VALUES(?,?),(?,?)",(cid,a,cid,b)); c.commit(); c.close()
            return self.send_json(200,{"channel_id":cid})
        if path=="/api/files":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            length=int(self.headers.get("Content-Length","0"))
            if length>11*1024*1024: return self.send_json(413,{"error":"file_too_large"})
            ctype=self.headers.get("Content-Type","")
            if "multipart/form-data" not in ctype or "boundary=" not in ctype: return self.send_json(400,{"error":"multipart_required"})
            rawbody=self.rfile.read(length)
            boundary=ctype.split("boundary=",1)[1].strip().strip('"').encode()
            parts=rawbody.split(b"--"+boundary)
            payload=None; filename="file"; typ="application/octet-stream"
            for part in parts:
                if b"Content-Disposition:" not in part or b'name="file"' not in part: continue
                head,sep,body=part.partition(b"\r\n\r\n")
                if not sep: continue
                mm=re.search(br'filename="([^"]*)"',head)
                if mm: filename=os.path.basename(mm.group(1).decode("utf-8","replace"))
                mt=re.search(br"Content-Type:\s*([^\r\n]+)",head,re.I)
                if mt: typ=mt.group(1).decode().strip()
                payload=body.rstrip(b"\r\n-")
                break
            if payload is None: return self.send_json(400,{"error":"file_required"})
            if len(payload)>10*1024*1024: return self.send_json(413,{"error":"file_too_large"})
            ts=now(); c=connection()
            cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],filename or "file",typ,len(payload),ts,payload)); c.commit()
            f=c.execute("SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?",(cur.lastrowid,)).fetchone(); c.close()
            return self.send_json(201,{"file":dict(f)})
        if path=="/api/auth/register":
            if not isinstance(data,dict) or set(data)-{"username","password","display_name"} or not isinstance(data.get("username"),str) or not USERNAME_RE.fullmatch(data["username"]) or not isinstance(data.get("password"),str) or len(data["password"])<8:
                return self.send_json(400,{"error":"invalid_registration"})
            c=connection()
            try:
                cur=c.execute("INSERT INTO users(username,password_hash,display_name) VALUES(?,?,?)",(data["username"],hash_password(data["password"]),data.get("display_name") or data["username"]))
                uid=cur.lastrowid; token=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?)",(token,uid)); c.commit()
                r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone(); self.send_json(201,{"user":user_obj(r),"token":token})
            except sqlite3.IntegrityError: self.send_json(409,{"error":"duplicate_username"})
            finally: c.close()
            return
        if path=="/api/auth/login":
            if not isinstance(data,dict): return self.send_json(400,{"error":"invalid_request"})
            c=connection(); r=c.execute("SELECT * FROM users WHERE username=?",(data.get("username",""),)).fetchone()
            if not r or not isinstance(data.get("password"),str) or not valid_password(r["password_hash"],data["password"]):
                c.close(); return self.send_json(401,{"error":"invalid_credentials"})
            token=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?)",(token,r["id"])); c.commit(); c.close()
            return self.send_json(200,{"user":user_obj(r),"token":token})
        self.send_json(404,{"error":"not_found"})
    def do_PATCH(self):
        path=urlparse(self.path).path; u=self.auth_user()
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body()
            if not isinstance(d,dict) or d.get("role") not in ("owner","admin","member","guest"):
                return self.send_json(400,{"error":"invalid_role"})
            if d["role"]=="owner": return self.send_json(400,{"error":"use_transfer_ownership"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            actor=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            target=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],int(m.group(2)))).fetchone()
            if not target: c.close(); return self.send_json(404,{"error":"not_found"})
            if not actor or actor["role"] not in ("owner","admin") or (actor["role"]=="admin" and target["role"] in ("owner","admin")):
                c.close(); return self.send_json(403,{"error":"forbidden"})
            if target["role"]=="owner": c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",(d["role"],w["id"],int(m.group(2)))); c.commit()
            c.close(); return self.send_json(200,{"member":{"user_id":int(m.group(2)),"role":d["role"]}})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/transfer_ownership",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body(); c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            actor=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            target_id=d.get("new_owner_id") if isinstance(d,dict) else None
            target=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],target_id)).fetchone() if target_id else None
            if not actor or actor["role"]!="owner": c.close(); return self.send_json(403,{"error":"forbidden"})
            if not target or target["role"]!="admin": c.close(); return self.send_json(400,{"error":"target_must_be_admin"})
            c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"]))
            c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target_id)); c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target_id,w["id"])); c.commit()
            r=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close(); return self.send_json(200,{"workspace":ws_obj(r)})
        m=re.fullmatch(r"/api/messages/(\d+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); r=c.execute("SELECT * FROM messages WHERE id=?",(int(m.group(1)),)).fetchone()
            if not r: c.close(); return self.send_json(404,{"error":"not_found"})
            if r["deleted"]: c.close(); return self.send_json(409,{"error":"deleted"})
            if r["author_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            d=self.body()
            if not isinstance(d,dict) or not isinstance(d.get("body"),str) or not d["body"].strip(): c.close(); return self.send_json(400,{"error":"invalid_body"})
            c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(d["body"],now(),r["id"])); emit_event(c,r["channel_id"],"message.updated",{"message_id":r["id"],"body":d["body"]}); c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(r["id"],)).fetchone(); out=msg_obj(c,r); c.close()
            return self.send_json(200,{"message":out})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body() or {}; c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],m.group(2))).fetchone() if w else None
            if not g: c.close(); return self.send_json(404,{"error":"not_found"})
            if u["id"]!=g["creator_id"] and u["id"]!=w["owner_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            if "name" in d: c.execute("UPDATE groups SET name=? WHERE id=?",(d["name"],g["id"]))
            if "user_ids" in d:
                c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
                for uid in d["user_ids"]: c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(g["id"],uid))
            c.commit(); g=c.execute("SELECT * FROM groups WHERE id=?",(g["id"],)).fetchone(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]; c.close()
            return self.send_json(200,{"group":{"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":ids}})
        m=re.fullmatch(r"/api/channels/(\d+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body()
            if not isinstance(d,dict) or set(d)-{"topic"} or not isinstance(d.get("topic"),str) or len(d["topic"])>250:
                return self.send_json(400,{"error":"invalid_topic"})
            c=connection(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
            if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
            if ch["is_archived"]: c.close(); return self.send_json(423,{"error":"channel_archived"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
            if not member and w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE channels SET topic=? WHERE id=?",(d["topic"],ch["id"])); emit_event(c,ch["id"],"channel.updated",{"topic":d["topic"]}); c.commit(); r=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close()
            return self.send_json(200,{"channel":ch_obj(r)})
        m=re.fullmatch(r"/api/workspaces/([^/]+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body(); c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w: c.close(); return self.send_json(404,{"error":"not_found"})
            if not role or role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            if "join_mode" in d and d["join_mode"] not in ("open","invite_only"): c.close(); return self.send_json(400,{"error":"invalid_join_mode"})
            vals=[]; sets=[]
            for k in ("name","join_mode"):
                if k in d: sets.append(k+"=?"); vals.append(d[k])
            if sets: c.execute("UPDATE workspaces SET "+",".join(sets)+" WHERE id=?",(*vals,w["id"])); c.commit()
            r=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close(); return self.send_json(200,{"workspace":ws_obj(r)})
        if path!="/api/users/me": return self.send_json(404,{"error":"not_found"})
        u=self.auth_user()
        if not u: return self.send_json(401,{"error":"unauthorized"})
        d=self.body()
        if not isinstance(d,dict) or set(d)-{"display_name","timezone","avatar_url","status_text","status_emoji"}:
            return self.send_json(400,{"error":"invalid_profile"})
        limits={"display_name":128,"timezone":128,"avatar_url":500,"status_text":250,"status_emoji":32}
        for k,v in d.items():
            if not isinstance(v,str) or len(v)>limits[k]: return self.send_json(400,{"error":"invalid_profile"})
        if "timezone" in d:
            try: ZoneInfo(d["timezone"])
            except Exception: return self.send_json(400,{"error":"invalid_timezone"})
        c=connection()
        if d:
            cols=", ".join(k+"=?" for k in d); c.execute("UPDATE users SET "+cols+" WHERE id=?",(*d.values(),u["id"])); c.commit()
        r=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone(); c.execute("INSERT INTO global_events(kind,payload,created_at) VALUES(?,?,?)",("user.updated",json.dumps({"user":user_obj(r)}),now())); c.commit(); c.close()
        self.send_json(200,{"user":user_obj(r)})
    def websocket_loop(self):
        def read_frame():
            h=self.connection.recv(2)
            if len(h)<2: return None
            b1,b2=h; n=b2&127
            if n==126: n=struct.unpack("!H",self.connection.recv(2))[0]
            elif n==127: n=struct.unpack("!Q",self.connection.recv(8))[0]
            mask=b2&128; key=self.connection.recv(4) if mask else b""
            data=b""
            while len(data)<n:
                part=self.connection.recv(n-len(data))
                if not part: return None
                data+=part
            if mask: data=bytes(v^key[i%4] for i,v in enumerate(data))
            return b1&15,data
        def send_text(obj):
            data=json.dumps(obj,separators=(",",":")).encode(); n=len(data)
            if n<126: head=bytes([0x81,n])
            elif n<65536: head=b"\x81\x7e"+struct.pack("!H",n)
            else: head=b"\x81\x7f"+struct.pack("!Q",n)
            self.connection.sendall(head+data)
        self.connection.settimeout(0.1)
        self._global_event=0
        try:
            while True:
                try:
                    frame=read_frame()
                except socket.timeout:
                    frame=(0,b"")
                if frame is None: break
                opcode,data=frame
                if opcode==8: break
                if opcode==0:
                    msg={}
                elif opcode!=1:
                    continue
                else:
                    try: msg=json.loads(data)
                    except Exception: msg={} 
                if msg.get("type")=="subscribe":
                    cid=int(msg.get("channel_id",0)); c=connection(); head=c.execute("SELECT COALESCE(MAX(event_id),0) AS head FROM channel_events WHERE channel_id=?",(cid,)).fetchone()["head"]; c.close()
                    send_text({"type":"subscribed","channel_id":cid,"head_event_id":head})
                    self._ws_channel=cid; self._ws_event=head
                elif msg.get("type")=="resume":
                    cid=int(msg.get("channel_id",0)); since=int(msg.get("since_event_id",0)); c=connection(); rows=c.execute("SELECT * FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,since)).fetchall(); head=c.execute("SELECT COALESCE(MAX(event_id),0) head FROM channel_events WHERE channel_id=?",(cid,)).fetchone()["head"]; earliest=c.execute("SELECT MIN(event_id) n FROM channel_events WHERE channel_id=?",(cid,)).fetchone()["n"] or 0; c.close()
                    if since and earliest and since < earliest-1:
                        send_text({"type":"resume.gap","channel_id":cid,"earliest_event_id":earliest})
                    for e in rows:
                        send_text({"type":e["kind"],"event_id":e["event_id"],"channel_id":cid,**json.loads(e["payload"])})
                    send_text({"type":"resumed","channel_id":cid,"head_event_id":head}); self._ws_channel=cid; self._ws_event=head
                c=connection(); grows=c.execute("SELECT * FROM global_events WHERE id>? ORDER BY id",(self._global_event,)).fetchall(); c.close()
                for e in grows:
                    send_text({"type":e["kind"],**json.loads(e["payload"])}); self._global_event=e["id"]
                if getattr(self,"_ws_channel",None):
                    c=connection(); rows=c.execute("SELECT * FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(self._ws_channel,getattr(self,"_ws_event",0))).fetchall()
                    grows=c.execute("SELECT * FROM global_events WHERE id>? ORDER BY id", (self._global_event,)).fetchall(); c.close()
                    for e in rows:
                        send_text({"type":e["kind"],"event_id":e["event_id"],"channel_id":self._ws_channel,**json.loads(e["payload"])}); self._ws_event=e["event_id"]
                    for e in grows:
                        send_text({"type":e["kind"],**json.loads(e["payload"])}); self._global_event=e["id"]
        except Exception:
            pass

    def do_OPTIONS(self):
        self.send_response(204); self.send_header("Access-Control-Allow-Origin","*"); self.send_header("Access-Control-Allow-Headers","Authorization, Content-Type"); self.send_header("Access-Control-Allow-Methods","GET,POST,PATCH,DELETE,OPTIONS"); self.end_headers()
    def do_DELETE(self):
        path=urlparse(self.path).path; u=self.auth_user()
        rm=re.fullmatch(r"/api/messages/(\d+)/reactions/(.+)",path)
        if rm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            import urllib.parse
            emoji=urllib.parse.unquote(rm.group(2)); c=connection(); rrmsg=c.execute("SELECT channel_id FROM messages WHERE id=?",(int(rm.group(1)),)).fetchone(); c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(int(rm.group(1)),u["id"],emoji)); emit_event(c,rrmsg["channel_id"],"reaction.removed",{"message_id":int(rm.group(1)),"emoji":emoji}); c.commit()
            rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(int(rm.group(1)),)).fetchall(); c.close()
            return self.send_json(200,{"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in x["ids"].split(",")]} for x in rr]})
        pm=re.fullmatch(r"/api/messages/(\d+)/pin",path)
        if pm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); c.execute("DELETE FROM pins WHERE message_id=?",(int(pm.group(1)),)); c.commit(); c.close(); return self.send_json(200,{"unpinned":True})
        gm=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",path)
        if gm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(gm.group(1),)).fetchone(); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],gm.group(2))).fetchone() if w else None
            if g and u["id"] not in (g["creator_id"],w["owner_id"]): c.close(); return self.send_json(403,{"error":"forbidden"})
            if g: c.execute("DELETE FROM groups WHERE id=?",(g["id"],)); c.commit()
            c.close(); return self.send_json(200,{"deleted":True})
        im=re.fullmatch(r"/api/workspaces/([^/]+)/invitations/([^/]+)",path)
        if im:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(im.group(1),)).fetchone(); role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not role or role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?",(im.group(2),w["id"])); c.commit(); c.close(); return self.send_json(200,{"deleted":True})
        m=re.fullmatch(r"/api/messages/(\d+)",path)
        if m:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            c=connection(); r=c.execute("SELECT * FROM messages WHERE id=?",(int(m.group(1)),)).fetchone()
            if not r: c.close(); return self.send_json(200,{"deleted":True})
            owner=c.execute("SELECT 1 FROM workspaces w JOIN channels ch ON ch.workspace_id=w.id WHERE ch.id=? AND w.owner_id=?",(r["channel_id"],u["id"])).fetchone()
            if r["author_id"]!=u["id"] and not owner: c.close(); return self.send_json(403,{"error":"forbidden"})
            c.execute("UPDATE messages SET deleted=1 WHERE id=?",(r["id"],)); emit_event(c,r["channel_id"],"message.deleted",{"message_id":r["id"]}); c.commit(); c.close(); return self.send_json(200,{"deleted":True})
        self.send_json(404,{"error":"not_found"})

if __name__=="__main__":
    c=connection(); c.close()
    ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()
