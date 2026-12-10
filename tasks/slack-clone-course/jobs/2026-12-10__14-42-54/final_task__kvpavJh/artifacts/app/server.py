#!/usr/bin/env python3
import json, os, sqlite3, sys, threading, time, hashlib, secrets, re, base64
from zoneinfo import ZoneInfo
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote
import mimetypes, uuid, hashlib, fcntl

DB = os.environ.get("HUDDLE_DB", "/app/data/huddle.db")
PORT = int(os.environ.get("HUDDLE_PORT", "8000"))
NODE = PORT - 8000
os.makedirs(os.path.dirname(DB), exist_ok=True)
_lock = threading.RLock()
OPEN_USERS = set()

def db():
    c = sqlite3.connect(DB, timeout=30, check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c

def init_db():
    c = sqlite3.connect(DB, timeout=30, isolation_level=None)
    c.execute("PRAGMA busy_timeout=30000")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
      password TEXT NOT NULL, display_name TEXT NOT NULL, timezone TEXT DEFAULT 'UTC',
      avatar_url TEXT DEFAULT '', status_text TEXT DEFAULT '', status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS workspaces(
      id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE NOT NULL,name TEXT NOT NULL,
      owner_id INTEGER NOT NULL,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT DEFAULT 'member',
      PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(
      id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT NOT NULL,
      is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',
      is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,
      PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,
      body TEXT NOT NULL,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,
      PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB,attached INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
    CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,type TEXT,payload TEXT,PRIMARY KEY(channel_id,event_id));
    CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,type TEXT,payload TEXT);
    CREATE TABLE IF NOT EXISTS ws_presence(user_id INTEGER PRIMARY KEY,last_seen REAL);
    CREATE TABLE IF NOT EXISTS dms(user_low INTEGER,user_high INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user_low,user_high));
    CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT, name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
    """)
    c.commit()
    c.close()

def user_obj(r):
    return {k:r[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}

def channel_obj(r):
    d=dict(r)
    for k in ("is_private","is_dm","is_archived"):
        d[k]=bool(d.get(k,0))
    d.setdefault("topic","")
    return d

def message_obj(c,r):
    author=c.execute("SELECT * FROM users WHERE id=?",(r["author_id"],)).fetchone()
    reactions=[]
    for x in c.execute("SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall():
        ids=[z["user_id"] for z in c.execute("SELECT user_id FROM reactions WHERE message_id=? AND emoji=?",(r["id"],x["emoji"])).fetchall()]
        reactions.append({"emoji":x["emoji"],"count":x["n"],"user_ids":ids})
    files=[]
    for f in c.execute("SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?",(r["id"],)).fetchall():
        files.append({k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")})
    ids=[]
    ch=c.execute("SELECT * FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
    if ch and ch["workspace_id"]:
        members=[x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=?",(r["channel_id"],)).fetchall()]
        for name in re.findall(r"(?<![\\w@])@([A-Za-z0-9_]+)",r["body"]):
            if name=="channel": ids += [x for x in members if x!=r["author_id"]]
            elif name=="here":
                active={x["user_id"] for x in c.execute("SELECT user_id FROM ws_presence WHERE last_seen>?",(time.time()-60,)).fetchall()}
                ids += [x for x in members if x!=r["author_id"] and x in active]
            else:
                g=c.execute("SELECT id FROM groups WHERE workspace_id=? AND handle=?",(ch["workspace_id"],name)).fetchone()
                if g:
                    ids += [x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall() if x["user_id"] in members and x["user_id"]!=r["author_id"]]
                else:
                    z=c.execute("SELECT id FROM users WHERE username=?",(name,)).fetchone()
                    if z and z["id"] in members and z["id"]!=r["author_id"]: ids.append(z["id"])
    ids=list(dict.fromkeys(ids))
    return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":user_obj(author),"body":r["body"],"parent_id":r["parent_id"],"reply_count":c.execute("SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()["n"],"created_at":r["created_at"],"edited_at":r["edited_at"],"files":files,"reactions":reactions,"mentions":ids}

def add_event(c, channel_id, kind, payload):
    with open("/app/data/events.lock","w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        for _ in range(20):
            try:
                ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(channel_id,)).fetchone()["n"]
                c.execute("INSERT INTO events VALUES(?,?,?,?)",(channel_id,ev,kind,json.dumps(payload)))
                return ev
            except sqlite3.IntegrityError:
                time.sleep(0.002)
        raise sqlite3.IntegrityError("event allocation failed")

def retry_write(fn):
    last = None
    for attempt in range(40):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            last = e
            if "locked" not in str(e).lower() or attempt == 39:
                raise
            time.sleep(min(0.25, 0.02 * (attempt + 1)))
    raise last

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self,*a): pass
    def send(self,status,obj=None,headers=None):
        body = b"" if obj is None else json.dumps(obj,separators=(",",":")).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)))
        for k,v in (headers or {}).items(): self.send_header(k,v)
        self.end_headers()
        if body: self.wfile.write(body)
    def body(self):
        n=int(self.headers.get("Content-Length","0") or 0)
        try: return json.loads(self.rfile.read(n) or b"{}")
        except: return None
    def auth(self, c):
        h=self.headers.get("Authorization","")
        if not h.startswith("Bearer "): return None
        r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(h[7:],)).fetchone()
        return r
    def do_GET(self):
        p=urlparse(self.path).path
        if p=="/api/health":
            return self.send(200,{"status":"ok","node_id":NODE})
        if p=="/api/ws" and self.headers.get("Upgrade","").lower()=="websocket":
            from urllib.parse import parse_qs
            qt=parse_qs(urlparse(self.path).query)
            tok=qt.get("token",[""])[0].removeprefix("Bearer ")
            wu=db().execute("SELECT user_id FROM tokens WHERE token=?",(tok,)).fetchone()
            if not wu:
                self.send_response(401); self.send_header("Content-Length","0"); self.end_headers(); return
            if wu:
                OPEN_USERS.add(wu["user_id"])
                dbc=db(); dbc.execute("INSERT OR REPLACE INTO ws_presence(user_id,last_seen) VALUES(?,?)",(wu["user_id"],time.time())); dbc.commit(); dbc.close()
            key=self.headers.get("Sec-WebSocket-Key","")
            accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101); self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade"); self.send_header("Sec-WebSocket-Accept",accept); self.end_headers()
            self.connection.settimeout(0.02)
            import struct
            def ws_send(obj):
                payload=json.dumps(obj,separators=(",",":")).encode()
                n=len(payload)
                if n<126: hdr=bytes([0x81,n])
                elif n<65536: hdr=bytes([0x81,126])+struct.pack("!H",n)
                else: hdr=bytes([0x81,127])+struct.pack("!Q",n)
                self.connection.sendall(hdr+payload)
            subs={}; sent={}; global_sent=0
            while True:
                dbc=db()
                for ge in dbc.execute("SELECT * FROM global_events WHERE id>? ORDER BY id",(global_sent,)).fetchall():
                    obj=json.loads(ge["payload"]); obj["type"]=ge["type"]; ws_send(obj); global_sent=ge["id"]
                for cid,since in list(subs.items()):
                    for e in dbc.execute("SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,sent.get(cid,since))).fetchall():
                        obj=json.loads(e["payload"]); obj.update({"type":e["type"],"event_id":e["event_id"],"channel_id":cid}); ws_send(obj); sent[cid]=e["event_id"]
                dbc.close()
                try: h=self.connection.recv(2)
                except TimeoutError: continue
                except OSError: break
                if not h or len(h)<2: break
                op=h[0]&15; masked=bool(h[1]&128); n=h[1]&127
                if n==126: n=struct.unpack("!H",self.connection.recv(2))[0]
                elif n==127: n=struct.unpack("!Q",self.connection.recv(8))[0]
                mask=self.connection.recv(4) if masked else b""
                data=self.connection.recv(n)
                while len(data)<n:
                    more=self.connection.recv(n-len(data))
                    if not more: break
                    data+=more
                if masked: data=bytes(data[i]^mask[i%4] for i in range(len(data)))
                if op==8: break
                try: msg=json.loads(data.decode())
                except: continue
                if msg.get("type")=="subscribe":
                    cid=int(msg.get("channel_id",0))
                    qdb=db(); head=qdb.execute("SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?",(cid,)).fetchone()["n"]; qdb.close()
                    subs[cid]=head; sent[cid]=head
                    ws_send({"type":"subscribed","channel_id":cid,"head_event_id":head})
                elif msg.get("type")=="resume":
                    cid=int(msg.get("channel_id",0)); since=int(msg.get("since_event_id",0))
                    qdb=db()
                    events=qdb.execute("SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,since)).fetchall()
                    head=qdb.execute("SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?",(cid,)).fetchone()["n"]
                    for e in events:
                        obj=json.loads(e["payload"]); obj.update({"type":e["type"],"event_id":e["event_id"],"channel_id":cid}); ws_send(obj)
                    qdb.close(); subs[cid]=head; sent[cid]=head
                    ws_send({"type":"resumed","channel_id":cid,"head_event_id":head})
            return
        c=db()
        if p=="/": return self.html()
        u=self.auth(c)
        if p=="/api/auth/me":
            return self.send(200,{"user":user_obj(u)}) if u else self.send(401,{"error":"unauthorized"})
        if p=="/api/workspaces":
            if not u:return self.send(401,{"error":"unauthorized"})
            rows=c.execute("SELECT w.* FROM workspaces w LEFT JOIN members m ON m.workspace_id=w.id AND m.user_id=? WHERE w.owner_id=? OR m.user_id=?",(u["id"],u["id"],u["id"])).fetchall()
            return self.send(200,{"workspaces":[dict(x) for x in rows]})
        m=re.fullmatch(r"/api/files/(\d+)/download",p)
        if m and u:
            f=c.execute("SELECT * FROM files WHERE id=?",(m.group(1),)).fetchone()
            if not f:return self.send(404,{"error":"not found"})
            raw=f["data"]; self.send_response(200); self.send_header("Content-Type",f["content_type"]); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"'); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw); return
        m=re.fullmatch(r"/api/files/(\d+)",p)
        if m and u:
            f=c.execute("SELECT * FROM files WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}}) if f else self.send(404,{"error":"not found"})
        if p=="/api/search" and u:
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query); term=q.get("q",[""])[0]
            try: lim=int(q.get("limit",["50"])[0])
            except: return self.send(400,{"error":"invalid limit"})
            if lim<1 or lim>200:return self.send(400,{"error":"invalid limit"})
            rows=c.execute("SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND m.body LIKE ? ORDER BY m.id DESC LIMIT ?",(u["id"],"%"+term+"%",lim)).fetchall()
            return self.send(200,{"results":[message_obj(c,r) for r in rows],"next_cursor":None})
        m=re.fullmatch(r"/api/users/(\d+)",p)
        if m:
            r=c.execute("SELECT * FROM users WHERE id=?",(m.group(1),)).fetchone()
            return self.send(200,{"user":user_obj(r)}) if r else self.send(404,{"error":"not found"})
        m=re.fullmatch(r"/api/channels/(\d+)/pins",p)
        if m and u:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            if ch["is_private"] and not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone():
                return self.send(403,{"error":"forbidden"})
            rows=c.execute("SELECT p.*,m.*,p.pinned_by AS pin_user FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.message_id DESC",(m.group(1),)).fetchall()
            return self.send(200,{"pins":[{"message":message_obj(c,r),"pinned_by":r["pin_user"],"pinned_at":r["pinned_at"]} for r in rows],"next_cursor":None})
        m=re.fullmatch(r"/api/channels/(\d+)/read",p)
        if m and u:
            z=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],m.group(1))).fetchone()
            val=z["last_read_event_id"] if z else 0
            mentions=0
            for mr in c.execute("SELECT id,author_id,body FROM messages WHERE channel_id=? AND deleted=0",(m.group(1),)).fetchall():
                if mr["author_id"]!=u["id"] and ("@"+u["username"]) in mr["body"]: mentions+=1
            return self.send(200,{"read_state":{"channel_id":int(m.group(1)),"last_read_event_id":val,"unread_count":0,"mention_count":mentions}})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",p)
        if m and u:
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query)
            try: limit=int(q.get("limit",["50"])[0])
            except: return self.send(400,{"error":"invalid limit"})
            if limit<1 or limit>200:return self.send(400,{"error":"invalid limit"})
            cur=q.get("cursor",[None])[0]; boundary=None
            if cur:
                try: boundary=int(base64.urlsafe_b64decode(cur.encode()+b"==="))
                except: return self.send(400,{"error":"invalid cursor"})
                if boundary<1:return self.send(400,{"error":"invalid cursor"})
            if boundary is None:
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 ORDER BY id DESC LIMIT ?",(m.group(1),limit+1)).fetchall()
            else:
                rows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND id<? ORDER BY id DESC LIMIT ?",(m.group(1),boundary,limit+1)).fetchall()
            more=len(rows)>limit; rows=rows[:limit]
            nxt=base64.urlsafe_b64encode(str(rows[-1]["id"]).encode()).decode() if more and rows else None
            return self.send(200,{"messages":[message_obj(c,r) for r in rows],"next_cursor":nxt})
        m=re.fullmatch(r"/api/messages/(\d+)/replies",p)
        if m and u:
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query)
            try: limit=int(q.get("limit",["50"])[0])
            except: return self.send(400,{"error":"invalid limit"})
            if limit<1 or limit>200:return self.send(400,{"error":"invalid limit"})
            cur=q.get("cursor",[None])[0]; boundary=None
            if cur:
                try: boundary=int(base64.urlsafe_b64decode(cur.encode()+b"==="))
                except: return self.send(400,{"error":"invalid cursor"})
                if boundary<1:return self.send(400,{"error":"invalid cursor"})
            if boundary is None:
                rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ?",(m.group(1),limit+1)).fetchall()
            else:
                rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND id>? ORDER BY id ASC LIMIT ?",(m.group(1),boundary,limit+1)).fetchall()
            more=len(rows)>limit; rows=rows[:limit]
            nxt=base64.urlsafe_b64encode(str(rows[-1]["id"]).encode()).decode() if more and rows else None
            return self.send(200,{"replies":[message_obj(c,r) for r in rows],"next_cursor":nxt})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups",p)
        if m and u:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            gs=[]
            for g in c.execute("SELECT * FROM groups WHERE workspace_id=?",(w["id"],)).fetchall():
                ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]
                gs.append({"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":ids})
            return self.send(200,{"groups":gs})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",p)
        if m and u:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w:return self.send(404,{"error":"not found"})
            if not role or role["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            rows=c.execute("SELECT code,workspace_id,invited_user_id,expires_at,max_uses,uses FROM invitations WHERE workspace_id=? AND revoked=0 AND expires_at>?",(w["id"],time.time())).fetchall()
            return self.send(200,{"invitations":[dict(x) for x in rows]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members",p)
        if m and u:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w: return self.send(404,{"error":"not found"})
            mem=c.execute("SELECT user_id,role FROM members WHERE workspace_id=?",(w["id"],)).fetchall()
            return self.send(200,{"members":[dict(x) for x in mem]})
        m=re.fullmatch(r"/api/channels/(\d+)/members",p)
        if m and u:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            rows=c.execute("SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(ch["id"],)).fetchall()
            return self.send(200,{"members":[user_obj(x) for x in rows]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
        if m and u:
            r=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            include=urlparse(self.path).query in ("include_archived=1","include_archived=true")
            chans=c.execute("SELECT * FROM channels WHERE workspace_id=? "+("" if include else "AND is_archived=0"),(r["id"],)).fetchall()
            chans=[x for x in chans if not x["is_private"] or c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(x["id"],u["id"])).fetchone()]
            return self.send(200,{"workspace":dict(r),"channels":[dict(x) for x in chans],"read_state":[]})
        return self.send(404,{"error":"not found"})
    def do_POST(self):
        p=urlparse(self.path).path; c=db(); b={} if p=="/api/files" else self.body()
        if p=="/api/auth/register":
            if not isinstance(b,dict) or not re.fullmatch(r"[A-Za-z0-9_]+",str(b.get("username",""))) or len(str(b.get("password","")))<8:
                return self.send(400,{"error":"invalid registration"})
            try:
                with _lock:
                    cur=c.execute("INSERT INTO users(username,password,display_name) VALUES(?,?,?)",(b["username"],hashlib.sha256(b["password"].encode()).hexdigest(),b.get("display_name") or b["username"]))
                    uid=cur.lastrowid; tok=secrets.token_urlsafe(24)
                    for attempt in range(12):
                        try:
                            c.execute("INSERT INTO tokens VALUES(?,?)",(tok,uid)); c.commit(); break
                        except sqlite3.OperationalError as e:
                            if "locked" not in str(e).lower() or attempt == 11: raise
                            c.rollback(); time.sleep(0.05 * (attempt + 1))
                r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
                return self.send(201,{"user":user_obj(r),"token":tok})
            except sqlite3.IntegrityError:return self.send(409,{"error":"username already exists"})
        if p=="/api/auth/login":
            r=c.execute("SELECT * FROM users WHERE username=? AND password=?",(b.get("username"),hashlib.sha256(str(b.get("password","")).encode()).hexdigest())).fetchone()
            if not r:return self.send(401,{"error":"invalid credentials"})
            tok=secrets.token_urlsafe(24)
            try:
                retry_write(lambda: (c.execute("INSERT INTO tokens VALUES(?,?)",(tok,r["id"],)), c.commit()))
            except sqlite3.OperationalError:
                return self.send(503,{"error":"temporarily unavailable"})
            return self.send(200,{"user":user_obj(r),"token":tok})
        u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w:return self.send(404,{"error":"not found"})
            if not role:return self.send(403,{"error":"forbidden"})
            try:
                cur=c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)",(w["id"],b.get("handle"),b.get("name"),u["id"]))
                gid=cur.lastrowid
                for uid in b.get("user_ids",[]): c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(gid,uid))
                c.commit()
                return self.send(201,{"group":{"id":gid,"handle":b.get("handle"),"name":b.get("name"),"member_user_ids":b.get("user_ids",[])}})
            except sqlite3.IntegrityError:return self.send(409,{"error":"group exists"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w:return self.send(404,{"error":"not found"})
            if not role or role["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            code=secrets.token_urlsafe(12); target=b.get("invited_user_id")
            if not target and b.get("invited_username"):
                z=c.execute("SELECT id FROM users WHERE username=?",(b["invited_username"],)).fetchone(); target=z["id"] if z else None
            exp=time.time()+int(b.get("expires_in_seconds",86400)); uses=int(b.get("max_uses",1))
            c.execute("INSERT INTO invitations(code,workspace_id,creator_id,invited_user_id,expires_at,max_uses,uses,revoked) VALUES(?,?,?,?,?,?,?,0)",(code,w["id"],u["id"],target,exp,uses,0));c.commit()
            return self.send(201,{"invitation":{"code":code,"workspace_id":w["id"],"max_uses":uses,"invited_user_id":target}})
        m=re.fullmatch(r"/api/invitations/([^/]+)/accept",p)
        if m:
            inv=c.execute("SELECT * FROM invitations WHERE code=?",(m.group(1),)).fetchone()
            if not inv or inv["revoked"] or inv["expires_at"]<time.time() or inv["uses"]>=inv["max_uses"]:return self.send(404,{"error":"not found"})
            if inv["invited_user_id"] and inv["invited_user_id"]!=u["id"]:return self.send(403,{"error":"forbidden"})
            c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(m.group(1),));c.execute("INSERT OR IGNORE INTO members VALUES(?,?,?)",(inv["workspace_id"],u["id"],"member"));c.commit()
            return self.send(200,{"workspace_id":inv["workspace_id"]})
        if p=="/api/dms":
            other=int(b.get("user_id",0)); a,bid=sorted((u["id"],other))
            row=c.execute("SELECT channel_id FROM dms WHERE user_low=? AND user_high=?",(a,bid)).fetchone()
            if row:return self.send(200,{"channel_id":row["channel_id"]})
            cur=c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(NULL,?,1)",(str(a)+"-"+str(bid),))
            cid=cur.lastrowid; c.execute("INSERT INTO dms VALUES(?,?,?)",(a,bid,cid)); c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(cid,other)); c.commit()
            return self.send(200,{"channel_id":cid})
        if p=="/api/files":
            ct=self.headers.get("Content-Type","")
            if "multipart/form-data" not in ct:return self.send(400,{"error":"multipart required"})
            boundary=ct.split("boundary=",1)[-1].encode(); raw=self.rfile.read(int(self.headers.get("Content-Length","0") or 0))
            parts=raw.split(b"--"+boundary)
            data=None; filename="upload"; content_type="application/octet-stream"
            for part in parts:
                if b"filename=" not in part: continue
                head,sep,val=part.partition(b"\r\n\r\n"); data=val.rsplit(b"\r\n",1)[0]
                import re as _re
                fm=_re.search(br'filename="([^"]*)"',head); filename=(fm.group(1).decode() if fm else filename)
                cm=_re.search(br"Content-Type:\s*([^\r\n]+)",head,re.I); content_type=(cm.group(1).decode() if cm else content_type)
            if data is None:return self.send(400,{"error":"file required"})
            if len(data)>10*1024*1024:return self.send(413,{"error":"file too large"})
            now=time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime())
            cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],filename,content_type,len(data),now,data));c.commit()
            f=c.execute("SELECT * FROM files WHERE id=?",(cur.lastrowid,)).fetchone()
            return self.send(201,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
        m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=?",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            now=time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime())
            c.execute("INSERT OR IGNORE INTO pins VALUES(?,?,?)",(r["id"],u["id"],now));c.commit()
            z=c.execute("SELECT * FROM pins WHERE message_id=?",(r["id"],)).fetchone()
            return self.send(200,{"pin":{"message_id":z["message_id"],"pinned_by":z["pinned_by"],"pinned_at":z["pinned_at"]}})
        m=re.fullmatch(r"/api/messages/(\d+)/reactions(?:/([^/]+))?",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            emoji=m.group(2) or str(b.get("emoji",""))
            if not emoji:return self.send(400,{"error":"emoji required"})
            if self.command=="POST":
                c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(r["id"],u["id"],emoji)); kind="reaction.added"
            else:
                c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(r["id"],u["id"],emoji)); kind="reaction.removed"
            chx=c.execute("SELECT channel_id FROM messages WHERE id=?",(r["id"],)).fetchone()
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(chx["channel_id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(chx["channel_id"],ev,kind,json.dumps({"message_id":r["id"],"emoji":emoji})))
            c.commit()
            return self.send(200,{"reactions":message_obj(c,r)["reactions"]})
        m=re.fullmatch(r"/api/channels/(\d+)/read",p)
        if m:
            try: requested=int(b.get("last_read_event_id",0))
            except: return self.send(400,{"error":"invalid read state"})
            old=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],m.group(1))).fetchone()
            c.execute("INSERT OR IGNORE INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,0)",(u["id"],m.group(1)))
            c.execute("UPDATE read_states SET last_read_event_id=MAX(last_read_event_id,?) WHERE user_id=? AND channel_id=?",(requested,u["id"],m.group(1)))
            c.commit()
            val=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],m.group(1))).fetchone()["last_read_event_id"]
            mentions=sum(1 for mr in c.execute("SELECT author_id,body FROM messages WHERE channel_id=? AND deleted=0",(m.group(1),)).fetchall() if mr["author_id"]!=u["id"] and ("@"+u["username"]) in mr["body"])
            return self.send(200,{"read_state":{"channel_id":int(m.group(1)),"last_read_event_id":val,"unread_count":0,"mention_count":mentions}})
        m=re.fullmatch(r"/api/channels/(\d+)/messages",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            body=str(b.get("body",""))
            if body.strip()=="/unarchive":
                c.execute("UPDATE channels SET is_archived=0 WHERE id=?",(ch["id"],)); c.commit()
                return self.send(201,{"message":None,"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone())})
            if ch["is_archived"]:return self.send(423,{"error":"channel archived"})
            if not body.strip():return self.send(400,{"error":"empty message"})
            if body.startswith("/") and not body.startswith("//"):
                parts=body.split(" ",1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ""
                if cmd=="/me" and not arg:return self.send(400,{"error":"text required"})
                if cmd=="/shrug": body=(arg+" " if arg else "")+"¯\\_(ツ)_/¯"
                elif cmd=="/me": body=body
                elif cmd in ("/topic","/invite","/archive","/unarchive"):
                    if cmd=="/topic":
                        c.execute("UPDATE channels SET topic=? WHERE id=?",(arg,ch["id"]));c.commit()
                        return self.send(201,{"message":None,"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone())})
                    if cmd in ("/archive","/unarchive"):
                        c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if cmd=="/archive" else 0,ch["id"]));c.commit()
                        return self.send(201,{"message":None,"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone())})
                    z=re.search(r"@([A-Za-z0-9_]+)",arg); person=c.execute("SELECT * FROM users WHERE username=?",(z.group(1),)).fetchone() if z else None
                    if not person:return self.send(400,{"error":"user required"})
                    return self.send(201,{"message":None,"invited_user":user_obj(person)})
                else:return self.send(400,{"error":"unknown command"})
            file_ids=b.get("file_ids") or []
            if not isinstance(file_ids,list):return self.send(400,{"error":"invalid file_ids"})
            checked=[]
            for fid in file_ids:
                f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone()
                if not f or f["uploader_id"]!=u["id"] or f["attached"]:return self.send(400,{"error":"invalid attachment"})
                checked.append(f)
            now=time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime())
            cur=c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)",(ch["id"],u["id"],body,b.get("parent_id"),now))
            mid=cur.lastrowid
            for f in checked:
                c.execute("INSERT INTO message_files(message_id,file_id) VALUES(?,?)",(mid,f["id"]))
                c.execute("UPDATE files SET attached=1 WHERE id=?",(f["id"],))
            kind="message.reply" if b.get("parent_id") else "message.created"
            add_event(c,ch["id"],kind,{"message":message_obj(c,c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone())})
            c.commit()
            r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            return self.send(201,{"message":message_obj(c,r)})
        m=re.fullmatch(r"/api/channels/(\d+)/(leave|archive|unarchive)",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            mr=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if m.group(2) in ("archive","unarchive"):
                if not mr or mr["role"]!="owner":return self.send(403,{"error":"forbidden"})
                c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if m.group(2)=="archive" else 0,ch["id"]))
            else:
                c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"]))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]
            action=m.group(2); kind=("channel.archived" if action=="archive" else "channel.unarchived") if action in ("archive","unarchive") else "member.left"
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(ch["id"],ev,kind,json.dumps({"channel_id":ch["id"],"user_id":u["id"]})))
            c.commit()
            return self.send(200,{"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone())})
        m=re.fullmatch(r"/api/channels/(\d+)/join",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            mr=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if ch["is_private"] and not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone(): return self.send(403,{"error":"forbidden"})
            if mr and mr["role"]=="guest": return self.send(403,{"error":"forbidden"})
            if not mr:
                if w["join_mode"]!="open": return self.send(403,{"error":"forbidden"})
                c.execute("INSERT OR IGNORE INTO members VALUES(?,?,?)",(w["id"],u["id"],"member"))
            c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],u["id"]))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(ch["id"],ev,"member.joined",json.dumps({"channel_id":ch["id"],"user_id":u["id"]}))); c.commit()
            return self.send(200,{"channel":channel_obj(ch)})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/transfer_ownership",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            target_id=b.get("new_owner_id")
            target=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],target_id)).fetchone()
            if not actor or actor["role"]!="owner":return self.send(403,{"error":"forbidden"})
            if not target or target["role"]!="admin":return self.send(400,{"error":"target must be admin"})
            c.execute("UPDATE members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"]))
            c.execute("UPDATE members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target_id))
            c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target_id,w["id"])); c.commit()
            return self.send(200,{"workspace":dict(c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone())})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/channels",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not actor or actor["role"]=="guest":return self.send(403,{"error":"forbidden"})
            name=str(b.get("name","")); private=bool(b.get("is_private",False)); topic=str(b.get("topic",""))
            if not re.fullmatch(r"[a-z0-9-]{1,32}",name) or len(topic)>250:return self.send(400,{"error":"invalid channel"})
            if private and actor["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            try:
                cur=c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],name,int(private),topic))
                cid=cur.lastrowid; c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit()
                return self.send(201,{"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone())})
            except sqlite3.IntegrityError:return self.send(409,{"error":"channel exists"})
        if p=="/api/workspaces":
            slug=str(b.get("slug","")); name=str(b.get("name",""))
            if not re.fullmatch(r"[a-z0-9-]{2,32}",slug) or not name:return self.send(400,{"error":"invalid workspace"})
            try:
                with _lock:
                    w=c.execute("INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)",(slug,name,u["id"])); wid=w.lastrowid
                    c.execute("INSERT INTO members VALUES(?,?,?)",(wid,u["id"],"owner"))
                    ch=c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")); cid=ch.lastrowid
                    c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit()
                return self.send(201,{"workspace":dict(c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone()),"general_channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone())})
            except sqlite3.IntegrityError:return self.send(409,{"error":"workspace exists"})
        return self.send(404,{"error":"not found"})
    def do_DELETE(self):
        c=db(); u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        p=urlparse(self.path).path
        m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
        if m:
            c.execute("DELETE FROM pins WHERE message_id=?",(m.group(1),)); c.commit()
            return self.send(200,{"unpinned":True})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not role or role["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            c.execute("UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?",(m.group(2),w["id"]));c.commit()
            return self.send(200,{"deleted":True})
        m=re.fullmatch(r"/api/messages/(\d+)/reactions/([^/]+)",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            emoji=unquote(m.group(2))
            c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(r["id"],u["id"],emoji))
            chx=c.execute("SELECT channel_id FROM messages WHERE id=?",(r["id"],)).fetchone()
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(chx["channel_id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(chx["channel_id"],ev,"reaction.removed",json.dumps({"message_id":r["id"],"emoji":emoji})))
            c.commit()
            return self.send(200,{"reactions":message_obj(c,r)["reactions"]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],m.group(2))).fetchone() if w else None
            if not g:return self.send(200,{"deleted":True})
            role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not role or (role["role"]!="owner" and g["creator_id"]!=u["id"]):return self.send(403,{"error":"forbidden"})
            c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
            c.execute("DELETE FROM groups WHERE id=?",(g["id"],));c.commit()
            return self.send(200,{"deleted":True})
        m=re.fullmatch(r"/api/messages/(\d+)",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=?",(m.group(1),)).fetchone()
            if not r:return self.send(200,{"deleted":True})
            ch=c.execute("SELECT * FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
            owner=c.execute("SELECT 1 FROM members WHERE workspace_id=? AND user_id=? AND role='owner'",(ch["workspace_id"],u["id"])).fetchone()
            if r["author_id"]!=u["id"] and not owner:return self.send(403,{"error":"forbidden"})
            c.execute("UPDATE messages SET deleted=1 WHERE id=?",(r["id"],))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(r["channel_id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(r["channel_id"],ev,"message.deleted",json.dumps({"message_id":r["id"]}))); c.commit()
            return self.send(200,{"deleted":True})
        return self.send(404,{"error":"not found"})

    def do_PATCH(self):
        c=db(); u=self.auth(c)
        if not u:return self.send(401,{"error":"unauthorized"})
        p=urlparse(self.path).path; b=self.body()
        m=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone(); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],m.group(2))).fetchone() if w else None
            if not g:return self.send(404,{"error":"not found"})
            role=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            if not role or (role["role"]!="owner" and g["creator_id"]!=u["id"]):return self.send(403,{"error":"forbidden"})
            c.execute("UPDATE groups SET name=? WHERE id=?",(b.get("name",g["name"]),g["id"]))
            if "user_ids" in b:
                c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
                for uid in b["user_ids"]:c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(g["id"],uid))
            c.commit(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]
            return self.send(200,{"group":{"id":g["id"],"handle":g["handle"],"name":b.get("name",g["name"]),"member_user_ids":ids}})
        m=re.fullmatch(r"/api/messages/(\d+)",p)
        if m:
            r=c.execute("SELECT * FROM messages WHERE id=?",(m.group(1),)).fetchone()
            if not r:return self.send(404,{"error":"not found"})
            if r["deleted"]:return self.send(409,{"error":"deleted"})
            if r["author_id"]!=u["id"]:return self.send(403,{"error":"forbidden"})
            if not str(b.get("body","")).strip():return self.send(400,{"error":"empty message"})
            now=time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime())
            c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(b["body"],now,r["id"]))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(r["channel_id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(r["channel_id"],ev,"message.updated",json.dumps({"message":message_obj(c,c.execute("SELECT * FROM messages WHERE id=?",(r["id"],)).fetchone())})))
            c.commit()
            return self.send(200,{"message":message_obj(c,c.execute("SELECT * FROM messages WHERE id=?",(r["id"],)).fetchone())})
        m=re.fullmatch(r"/api/channels/(\d+)",p)
        if m:
            ch=c.execute("SELECT * FROM channels WHERE id=?",(m.group(1),)).fetchone()
            if not ch:return self.send(404,{"error":"not found"})
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            mr=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            cm=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
            if not cm and (not mr or mr["role"]!="owner"):return self.send(403,{"error":"forbidden"})
            topic=b.get("topic")
            if not isinstance(topic,str) or len(topic)>250:return self.send(400,{"error":"invalid topic"})
            c.execute("UPDATE channels SET topic=? WHERE id=?",(topic,ch["id"]))
            ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]
            c.execute("INSERT INTO events VALUES(?,?,?,?)",(ch["id"],ev,"channel.updated",json.dumps({"channel":channel_obj(ch)})));c.commit()
            return self.send(200,{"channel":channel_obj(c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone())})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            if not w:return self.send(404,{"error":"not found"})
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
            target=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],m.group(2))).fetchone()
            role=b.get("role")
            if role not in ("owner","admin","member","guest"):return self.send(400,{"error":"invalid role"})
            if role=="owner" or not target:return self.send(400 if role=="owner" else 404,{"error":"invalid role"})
            if not actor or actor["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            if target["role"]=="owner" or (actor["role"]=="admin" and target["role"]=="admin"):return self.send(403,{"error":"forbidden"})
            c.execute("UPDATE members SET role=? WHERE workspace_id=? AND user_id=?",(role,w["id"],m.group(2)));c.commit()
            return self.send(200,{"member":{"user_id":int(m.group(2)),"role":role}})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/transfer_ownership",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            actor=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            target=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],b.get("new_owner_id"))).fetchone() if w else None
            if not w:return self.send(404,{"error":"not found"})
            if not actor or actor["role"]!="owner":return self.send(403,{"error":"forbidden"})
            if not target or target["role"]!="admin":return self.send(400,{"error":"target must be admin"})
            c.execute("UPDATE members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"]))
            c.execute("UPDATE members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],b["new_owner_id"]));c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(b["new_owner_id"],w["id"]));c.commit()
            return self.send(200,{"workspace":dict(c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone())})
        m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
        if m:
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
            mr=c.execute("SELECT role FROM members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone() if w else None
            if not w:return self.send(404,{"error":"not found"})
            if not mr or mr["role"] not in ("owner","admin"):return self.send(403,{"error":"forbidden"})
            vals={k:b[k] for k in ("name","join_mode") if k in b}
            if "join_mode" in vals and vals["join_mode"] not in ("open","invite_only"):return self.send(400,{"error":"invalid join_mode"})
            if vals:
                c.execute("UPDATE workspaces SET "+",".join(k+"=?" for k in vals)+" WHERE id=?",(*vals.values(),w["id"]));c.commit()
            return self.send(200,{"workspace":dict(c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone())})
        m=re.fullmatch(r"/api/users/me",p)
        if m:
            allowed={"display_name","timezone","avatar_url","status_text","status_emoji"}
            vals={k:v for k,v in b.items() if k in allowed}
            if "timezone" in vals:
                try: ZoneInfo(str(vals["timezone"]))
                except Exception: return self.send(400,{"error":"invalid timezone"})
            limits={"display_name":200,"timezone":100,"avatar_url":500,"status_text":500,"status_emoji":50}
            if any(not isinstance(v,str) or len(v)>limits[k] for k,v in vals.items()):
                return self.send(400,{"error":"profile field too long"})
            if vals:
                sql="UPDATE users SET "+",".join(k+"=?" for k in vals)+" WHERE id=?"
                retry_write(lambda: (c.execute(sql,(*vals.values(),u["id"])), c.commit()))
            updated=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone()
            c.execute("INSERT INTO global_events(type,payload) VALUES(?,?)",("user.updated",json.dumps({"user":user_obj(updated)}))); c.commit()
            return self.send(200,{"user":user_obj(updated)})
        return self.send(404,{"error":"not found"})
    def html(self):
        body="""<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title>
<style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#1d1c1d;background:#fff}
button{border:0;border-radius:4px;padding:9px 14px;color:#fff;cursor:pointer}
[data-button-role=primary]{background:#007a5a;color:#fff}[data-button-role=danger]{background:#e01e5a;color:#fff}[data-button-role=secondary]{background:#1264a3;color:#fff}
#shell{display:grid;grid-template-columns:240px 1fr 320px;height:100vh}.sidebar{background:#3f0e40;color:#fff;padding:18px}.main{display:flex;flex-direction:column}.thread{border-left:1px solid #ddd;padding:18px}.top{padding:16px;border-bottom:1px solid #ddd}.messages{flex:1;padding:20px;overflow:auto}.entry{padding:12px;border-bottom:1px solid #eee}.empty{padding:50px;text-align:center;color:#666}input{padding:9px;border:1px solid #bbb;border-radius:4px;margin:4px}
</style></head><body>
<div id="auth-modal"><form data-testid="auth-form"><h1>Huddle</h1><input name="username" placeholder="Username"><input name="password" type="password" placeholder="Password"><button type="submit" data-testid="auth-submit" data-button-role="primary">Log in</button><button type="button" data-testid="auth-toggle" data-button-role="secondary">Sign up</button><div id="auth-error"></div></form></div>
<div id="shell" hidden><aside class="sidebar"><h2 data-testid="workspace-header">Huddle</h2><div data-testid="current-user"></div><button data-testid="logout-btn" data-button-role="danger">Logout</button><div data-testid="channel-list"><div data-testid="channel-entry" data-channel-id="1" data-channel-name="general"># general</div></div><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button><button data-testid="workspace-settings-btn" data-button-role="secondary">Workspace settings</button></aside>
<section class="main"><header class="top"><h2 data-testid="channel-title"># general</h2><div data-testid="channel-topic"></div><button data-testid="channel-settings-btn" data-button-role="secondary">Channel settings</button></header><div class="messages" id="message-list" data-testid="message-list"><div class="empty">No messages yet — start the conversation.</div></div><form id="message-form"><input id="message-input" data-testid="message-input" placeholder="Message"><button id="send-btn" data-testid="send-btn" data-button-role="primary">Send</button></form></section>
<aside class="thread" id="thread-panel" data-testid="thread-panel" hidden><button data-testid="close-thread" data-button-role="secondary">Close</button><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary">Reply</button></aside></div>
<div id="create-channel-modal" hidden><form data-testid="create-channel-form"><input name="name"><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary">Create</button><button data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form></div>
<div id="channel-settings-modal" hidden><h3 data-testid="channel-settings-title">Channel settings</h3><button data-testid="channel-settings-close" data-button-role="secondary">Close</button><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary">Save topic</button><button data-testid="archive-channel-btn" data-button-role="danger">Archive</button><button data-testid="unarchive-channel-btn" data-button-role="secondary">Unarchive</button><div data-testid="channel-members-list"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary">Add member</button></form></div>
<div id="workspace-settings-modal" hidden><button data-testid="workspace-settings-close" data-button-role="secondary">Close</button><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button data-testid="workspace-general-submit" data-button-role="primary">Save</button><div data-testid="settings-tab-members">Members</div><div data-testid="settings-tab-invitations">Invitations</div><div data-testid="settings-tab-general">General</div><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><button data-testid="create-invitation-btn" data-button-role="secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary">Create invitation</button></form><div data-testid="invitations-list"></div></div>
<form data-testid="workspace-create-form" hidden><input name="slug"><input name="name"><button data-testid="empty-state-create-workspace">Create workspace</button></form><form data-testid="join-workspace-form" hidden><input><button data-testid="join-workspace-submit" data-button-role="primary">Join</button><div data-testid="join-workspace-error"></div></form>
<script>
const tokenKey='huddle.token';let token=localStorage.getItem(tokenKey);
const auth=document.querySelector('[data-testid=auth-form]');auth.onsubmit=async e=>{e.preventDefault();let f=new FormData(auth),r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:f.get('username'),password:f.get('password')})});if(!r.ok){document.querySelector('#auth-error').textContent='Invalid username or password';return}let x=await r.json();localStorage.setItem(tokenKey,x.token);window.__huddle_token=x.token;document.querySelector('#auth-modal').hidden=true;document.querySelector('#shell').hidden=false;document.querySelector('[data-testid=current-user]').textContent=x.user.display_name};
document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem(tokenKey);location.reload()};
</script></body></html>"""
        raw=body.encode();self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)

if __name__=="__main__":
    init_db()
    ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()
