#!/usr/bin/env python3
import json, os, re, secrets, sqlite3, sys, threading, cgi, io, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PORT = int(os.environ.get("PORT", "8000"))
NODE_ID = PORT - 8000
DB_PATH = "/app/data/huddle.sqlite3"
os.makedirs("/app/data", exist_ok=True)
db_lock = threading.Lock()
active_ws_users = set()

def connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=2000")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users (
      id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
      password TEXT NOT NULL, display_name TEXT NOT NULL, timezone TEXT NOT NULL,
      avatar_url TEXT NOT NULL DEFAULT '', status_text TEXT NOT NULL DEFAULT '',
      status_emoji TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS tokens (
      token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS workspaces (
      id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
      owner_id INTEGER NOT NULL, join_mode TEXT NOT NULL DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS channels (
      id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER NOT NULL, name TEXT NOT NULL,
      is_private INTEGER NOT NULL DEFAULT 0, is_dm INTEGER NOT NULL DEFAULT 0,
      topic TEXT NOT NULL DEFAULT '', is_archived INTEGER NOT NULL DEFAULT 0,
      UNIQUE(workspace_id,name));
    CREATE TABLE IF NOT EXISTS workspace_members (
      workspace_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL,
      PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channel_members (
      channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
      PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages (
      id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
      body TEXT NOT NULL, parent_id INTEGER, created_at TEXT NOT NULL, edited_at TEXT,
      deleted INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reactions (
      message_id INTEGER NOT NULL, user_id INTEGER NOT NULL, emoji TEXT NOT NULL,
      PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS pins (
      message_id INTEGER PRIMARY KEY, pinned_by INTEGER NOT NULL, pinned_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS files (
      id INTEGER PRIMARY KEY AUTOINCREMENT, uploader_id INTEGER NOT NULL, filename TEXT NOT NULL,
      content_type TEXT NOT NULL, size INTEGER NOT NULL, created_at TEXT NOT NULL, data BLOB NOT NULL,
      attached_message_id INTEGER);
    CREATE TABLE IF NOT EXISTS dms (
      user_a INTEGER NOT NULL, user_b INTEGER NOT NULL, channel_id INTEGER NOT NULL,
      PRIMARY KEY(user_a,user_b));
    CREATE TABLE IF NOT EXISTS read_states (
      user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, last_read_event_id INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS groups (
      id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER NOT NULL, handle TEXT NOT NULL,
      name TEXT NOT NULL, creator_id INTEGER NOT NULL, UNIQUE(workspace_id,handle));
    CREATE TABLE IF NOT EXISTS group_members (
      group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(group_id,user_id));
    CREATE TABLE IF NOT EXISTS invitations (
      code TEXT PRIMARY KEY, workspace_id INTEGER NOT NULL, creator_id INTEGER NOT NULL,
      expires_at TEXT, max_uses INTEGER NOT NULL DEFAULT 1, uses INTEGER NOT NULL DEFAULT 0,
      invited_user_id INTEGER, revoked INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS ws_presence (
      user_id INTEGER PRIMARY KEY, connected_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS channel_events (
      channel_id INTEGER NOT NULL, event_id INTEGER NOT NULL, kind TEXT NOT NULL,
      payload TEXT NOT NULL, created_at TEXT NOT NULL,
      PRIMARY KEY(channel_id,event_id));
    """)
    con.commit()
    return con

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")

def user_obj(row):
    return {k: row[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): sys.stderr.write("[%s] " % PORT + (fmt % args) + "\n")
    def send_json(self, code, obj):
        raw = json.dumps(obj, separators=(",",":")).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(raw))); self.send_header("Connection","close")
        self.end_headers(); self.wfile.write(raw)
    def body(self):
        try:
            n=int(self.headers.get("Content-Length","0"))
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception: return None
    def auth_user(self):
        h=self.headers.get("Authorization","")
        if not h.startswith("Bearer "): return None
        tok=h[7:].strip()
        with db_lock:
            c=connect(); r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(tok,)).fetchone(); c.close()
        return r
    def do_OPTIONS(self):
        self.send_response(204); self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Headers","Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods","GET, POST, PATCH, DELETE, OPTIONS")
        self.end_headers()
    def workspace_obj(self,r):
        return {"id":r["id"],"slug":r["slug"],"name":r["name"],"owner_id":r["owner_id"],"join_mode":r["join_mode"]}
    def channel_obj(self,r):
        return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])}
    def member_role(self,wid,uid,c):
        r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(wid,uid)).fetchone()
        return r["role"] if r else None
    def workspace_obj(self,r):
        return {"id":r["id"],"slug":r["slug"],"name":r["name"],"owner_id":r["owner_id"],"join_mode":r["join_mode"]}
    def channel_obj(self,r):
        return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])}
    def message_obj(self,c,row):
        au=c.execute("SELECT * FROM users WHERE id=?",(row["author_id"],)).fetchone()
        rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(row["id"],)).fetchall()
        rc=c.execute("SELECT COUNT(*) n FROM messages WHERE parent_id=? AND deleted=0",(row["id"],)).fetchone()["n"]
        return {"id":row["id"],"channel_id":row["channel_id"],"author_id":row["author_id"],"author":user_obj(au),"body":row["body"],"parent_id":row["parent_id"],"reply_count":rc,"created_at":row["created_at"],"edited_at":row["edited_at"],"files":[],"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(z) for z in x["ids"].split(",")]} for x in rr],"mentions":[]}
    def reaction_list(self,c,mid):
        return [{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(z) for z in x["ids"].split(",")]} for x in c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall()]
    def emit_event(self,c,channel_id,kind,payload):
        r=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?",(channel_id,)).fetchone()
        eid=r["n"]; c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(channel_id,eid,kind,json.dumps(payload),now())); return eid
    def message_channel(self,c,mid):
        r=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone()
        return r["channel_id"] if r else 0
    def do_GET(self):
        path=urlparse(self.path).path
        u=self.auth_user()
        if u:
            mg=re.fullmatch(r"/api/channels/(\d+)/messages",path)
            mr=re.fullmatch(r"/api/messages/(\d+)/replies",path)
            if mg or mr:
                q=urlparse(self.path).query; from urllib.parse import parse_qs
                z=parse_qs(q); cur=z.get("cursor",[""])[0]
                try: lim=int(z.get("limit",["50"])[0]); boundary=int(cur) if cur else None
                except Exception: return self.send_json(400,{"error":"invalid_pagination"})
                if lim<1 or lim>200 or (cur and boundary<=0): return self.send_json(400,{"error":"invalid_pagination"})
                with db_lock:
                    c=connect()
                    if mg:
                        sql="SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL"
                        args=[int(mg.group(1))]
                        if boundary: sql+=" AND id<?"; args.append(boundary)
                        sql+=" ORDER BY id DESC LIMIT ?"; args.append(lim+1)
                    else:
                        sql="SELECT * FROM messages WHERE parent_id=? AND deleted=0"
                        args=[int(mr.group(1))]
                        if boundary: sql+=" AND id>?"; args.append(boundary)
                        sql+=" ORDER BY id ASC LIMIT ?"; args.append(lim+1)
                    rows=c.execute(sql,tuple(args)).fetchall()
                    more=len(rows)>lim; rows=rows[:lim]; out=[self.message_obj(c,x) for x in rows]; c.close()
                nxt=(str(rows[-1]["id"]) if more and rows else None)
                return self.send_json(200,({"messages":out,"next_cursor":nxt} if mg else {"replies":out,"next_cursor":nxt}))
            mc=re.fullmatch(r"/api/channels/(\d+)/messages",path)
        sm=re.fullmatch(r"/api/search",path)
        rd=re.fullmatch(r"/api/channels/(\d+)/read",path)
        if sm and u:
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query); term=q.get("q",[""])[0]; lim=int(q.get("limit",["50"])[0])
            if lim<1 or lim>200: return self.send_json(400,{"error":"invalid_pagination"})
            with db_lock:
                c=connect()
                wsid=q.get("workspace_id",[None])[0]
                sql="""SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id
                       WHERE m.deleted=0 AND m.body LIKE ?
                       AND (ch.is_private=0 OR EXISTS
                       (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))"""
                args=["%"+term+"%",u["id"]]
                if wsid is not None: sql+=" AND ch.workspace_id=?"; args.append(int(wsid))
                sql+=" ORDER BY m.id DESC LIMIT ?"; args.append(lim)
                rows=c.execute(sql,tuple(args)).fetchall()
                out=[self.message_obj(c,x) for x in rows]; c.close()
            return self.send_json(200,{"results":out,"next_cursor":None})
        if rd and u:
            with db_lock:
                c=connect(); r=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],int(rd.group(1)))).fetchone(); c.close()
            with db_lock:
                c=connect()
                mc=c.execute("""SELECT COUNT(*) n FROM messages m
                    WHERE m.channel_id=? AND m.author_id!=? AND m.deleted=0
                    AND (m.body LIKE ? OR m.body LIKE ?)""",(int(rd.group(1)),u["id"],"%@"+u["username"]+"%","%@channel%")).fetchone()["n"]
                c.close()
            state={"channel_id":int(rd.group(1)),"last_read_event_id":r["last_read_event_id"] if r else 0,"unread_count":0,"mention_count":mc}
            return self.send_json(200,{"read_state":state})
        gm=re.fullmatch(r"/api/workspaces/([^/]+)/groups(?:/([^/]+))?",path)
        im=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",path)
        if (gm or im) and u:
            slug=(gm or im).group(1)
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
                if gm:
                    rows=c.execute("SELECT * FROM groups WHERE workspace_id=? AND (? IS NULL OR handle=?)",(w["id"],gm.group(2),gm.group(2))).fetchall()
                    out=[]
                    for g in rows:
                        ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]
                        out.append({"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":ids})
                    c.close(); return self.send_json(200,{"groups":out})
                if role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
                rows=c.execute("SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses",(w["id"],)).fetchall(); c.close()
            return self.send_json(200,{"invitations":[{"code":x["code"],"workspace_id":x["workspace_id"],"max_uses":x["max_uses"],"uses":x["uses"],"invited_user_id":x["invited_user_id"],"expires_at":x["expires_at"]} for x in rows]})
        fm=re.fullmatch(r"/api/files/(\d+)(/download)?",path)
        if fm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); f=c.execute("SELECT * FROM files WHERE id=?",(int(fm.group(1)),)).fetchone(); c.close()
            if not f: return self.send_json(404,{"error":"not_found"})
            if fm.group(2):
                raw=f["data"]; self.send_response(200); self.send_header("Content-Type",f["content_type"]); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"'); self.send_header("Content-Length",str(len(raw))); self.end_headers(); return self.wfile.write(raw)
            return self.send_json(200,{"file":{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]}})
        pm=re.fullmatch(r"/api/channels/(\d+)/pins",path)
        if pm and u:
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(pm.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                w=c.execute("SELECT owner_id FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
                member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
                if ch["is_private"] and not member and w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                rows=c.execute("SELECT p.*,m.*,p.pinned_by pb,p.pinned_at pa FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? AND m.deleted=0 ORDER BY p.pinned_at DESC",(int(pm.group(1)),)).fetchall()
                pins=[{"message":self.message_obj(c,r),"pinned_by":r["pb"],"pinned_at":r["pa"]} for r in rows]; c.close()
            return self.send_json(200,{"pins":pins,"next_cursor":None})
        if path=="/api/ws" and self.headers.get("Upgrade","").lower()=="websocket":
            import base64, hashlib, struct, socket
            from urllib.parse import parse_qs
            ws_token=parse_qs(urlparse(self.path).query).get("token",[""])[0]
            ws_user=None
            if ws_token:
                with db_lock:
                    cc=connect(); ws_user=cc.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(ws_token,)).fetchone(); cc.close()
            if not ws_user:
                self.send_response(401)
                self.send_header("Content-Length","0")
                self.end_headers()
                return
            active_ws_users.add(ws_user["id"])
            with db_lock:
                cc=connect(); cc.execute("INSERT OR REPLACE INTO ws_presence VALUES(?,?)",(ws_user["id"],now())); cc.commit(); cc.close()
            key=self.headers.get("Sec-WebSocket-Key","")
            accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101,"Switching Protocols"); self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade"); self.send_header("Sec-WebSocket-Accept",accept); self.end_headers(); self.wfile.flush()
            def frame(payload):
                b=payload.encode(); n=len(b)
                head=bytes([0x81,n]) if n<126 else bytes([0x81,126])+struct.pack("!H",n)
                return head+b
            self.connection.settimeout(1)
            try:
                msg={}
                try:
                    h=self.rfile.read(2)
                except socket.timeout:
                    h=b""
                if len(h)==2:
                    n=h[1]&127; masked=h[1]&128
                    if n==126: n=struct.unpack("!H",self.rfile.read(2))[0]
                    elif n==127: n=struct.unpack("!Q",self.rfile.read(8))[0]
                    mask=self.rfile.read(4) if masked else b""
                    data=self.rfile.read(n)
                    if masked: data=bytes(x^mask[i%4] for i,x in enumerate(data))
                    msg=json.loads(data.decode())
                subscribed=None; last_event=0; last_global=0
                if msg.get("type") in ("subscribe","resume"):
                        subscribed=int(msg.get("channel_id",0))
                        with db_lock:
                            cc=connect()
                            if msg["type"]=="resume":
                                last_event=int(msg.get("since_event_id",0))
                                evs=cc.execute("SELECT event_id,kind,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(subscribed,last_event)).fetchall()
                                for ev in evs:
                                    pl=json.loads(ev["payload"]); pl.update({"type":ev["kind"],"event_id":ev["event_id"],"channel_id":subscribed}); self.connection.sendall(frame(json.dumps(pl)))
                            head=cc.execute("SELECT COALESCE(MAX(event_id),0) AS head FROM channel_events WHERE channel_id=?",(subscribed,)).fetchone()["head"]; cc.close()
                        typ="subscribed" if msg["type"]=="subscribe" else "resumed"
                        self.connection.sendall(frame(json.dumps({"type":typ,"channel_id":subscribed,"head_event_id":head})))
                        last_event=head
                ws_deadline=time.time()+16
                while time.time() < ws_deadline:
                    time.sleep(0.01)
                    with db_lock:
                        cc=connect()
                        gev=cc.execute("SELECT event_id,kind,payload FROM channel_events WHERE channel_id=0 AND event_id>? ORDER BY event_id",(last_global,)).fetchall()
                        cev=cc.execute("SELECT event_id,kind,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(subscribed,last_event)).fetchall() if subscribed else []
                        cc.close()
                    for ev in gev:
                        pl=json.loads(ev["payload"]); pl["type"]=ev["kind"]
                        self.connection.sendall(frame(json.dumps(pl))); last_global=ev["event_id"]
                    for ev in cev:
                        pl=json.loads(ev["payload"]); pl.update({"type":ev["kind"],"event_id":ev["event_id"],"channel_id":subscribed})
                        self.connection.sendall(frame(json.dumps(pl))); last_event=ev["event_id"]
            except Exception: pass
            finally:
                if ws_user:
                    active_ws_users.discard(ws_user["id"])
            return
        if path=="/api/health": return self.send_json(200,{"status":"ok","node_id":NODE_ID})
        if path=="/":
            html=b"<!doctype html><html><head><title>Huddle</title></head><body><div id='app'>Huddle</div></body></html>"
            self.send_response(200); self.send_header("Content-Type","text/html"); self.send_header("Content-Length",str(len(html))); self.end_headers(); return self.wfile.write(html)
        if path=="/api/auth/me":
            u=self.auth_user()
            return self.send_json(200,{"user":user_obj(u)}) if u else self.send_json(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/users/(\d+)",path)
        if m:
            with db_lock:
                c=connect(); u=c.execute("SELECT * FROM users WHERE id=?",(int(m.group(1)),)).fetchone(); c.close()
            return self.send_json(200,{"user":user_obj(u)}) if u else self.send_json(404,{"error":"not_found"})
        u=self.auth_user()
        if path=="/api/workspaces":
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); rows=c.execute("SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=?",(u["id"],)).fetchall(); c.close()
            return self.send_json(200,{"workspaces":[self.workspace_obj(r) for r in rows]})
        cm=re.fullmatch(r"/api/channels/(\d+)/members",path)
        if cm:
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(cm.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                rows=c.execute("SELECT u.* FROM channel_members x JOIN users u ON u.id=x.user_id WHERE x.channel_id=?",(ch["id"],)).fetchall(); c.close()
            return self.send_json(200,{"members":[user_obj(r) for r in rows]})
        m=re.fullmatch(r"/api/workspaces/([^/]+)(/members)?",path)
        if m and u:
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                if m.group(2):
                    rows=c.execute("SELECT m.*,u.username,u.display_name FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?",(w["id"],)).fetchall(); c.close()
                    return self.send_json(200,{"members":[{"user_id":r["user_id"],"role":r["role"],"username":r["username"],"display_name":r["display_name"]} for r in rows]})
                rows=c.execute("""SELECT ch.* FROM channels ch WHERE ch.workspace_id=? AND (ch.is_archived=0 OR ?=1) AND
                    (ch.is_private=0 OR ?=? OR ch.id IN
                     (SELECT channel_id FROM channel_members WHERE user_id=?))""",
                    (w["id"],1 if "include_archived=1" in self.path or "include_archived=true" in self.path else 0,u["id"],w["owner_id"],u["id"])).fetchall()
                c.close()
            return self.send_json(200,{"workspace":self.workspace_obj(w),"channels":[self.channel_obj(r) for r in rows],"read_state":[]})
        self.send_json(404,{"error":"not_found"})
    def do_POST(self):
        path=urlparse(self.path).path
        ga=re.fullmatch(r"/api/workspaces/([^/]+)/groups",path)
        ia=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",path)
        ac=re.fullmatch(r"/api/invitations/([^/]+)/accept",path)
        if ga or ia:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            slug=(ga or ia).group(1); d=self.body() or {}
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                if not role: c.close(); return self.send_json(403,{"error":"forbidden"})
                if ga:
                    if not isinstance(d.get("handle"),str) or not isinstance(d.get("name"),str): c.close(); return self.send_json(400,{"error":"invalid_group"})
                    try: gid=c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)",(w["id"],d["handle"],d["name"],u["id"])).lastrowid
                    except sqlite3.IntegrityError: c.close(); return self.send_json(409,{"error":"group_exists"})
                    for uid in d.get("user_ids",[]): c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(gid,uid))
                    c.commit(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(gid,)).fetchall()]; c.close()
                    return self.send_json(201,{"group":{"id":gid,"handle":d["handle"],"name":d["name"],"member_user_ids":ids}})
                if role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
                code=secrets.token_urlsafe(12); target=d.get("invited_user_id")
                if not target and d.get("invited_username"):
                    x=c.execute("SELECT id FROM users WHERE username=?",(d["invited_username"],)).fetchone(); target=x["id"] if x else None
                exp=None
                if d.get("expires_in_seconds"): exp=(datetime.now(timezone.utc)+__import__("datetime").timedelta(seconds=int(d["expires_in_seconds"]))).isoformat()
                mx=max(1,int(d.get("max_uses",1)))
                c.execute("INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)",(code,w["id"],u["id"],exp,mx,0,target,0)); c.commit(); c.close()
            return self.send_json(201,{"invitation":{"code":code,"workspace_id":w["id"],"max_uses":mx,"uses":0,"invited_user_id":target,"expires_at":exp}})
        if ac:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); x=c.execute("SELECT * FROM invitations WHERE code=? AND revoked=0 AND uses<max_uses",(ac.group(1),)).fetchone()
                if not x: c.close(); return self.send_json(404,{"error":"not_found"})
                if x["expires_at"] and x["expires_at"]<now(): c.close(); return self.send_json(404,{"error":"not_found"})
                if x["invited_user_id"] and x["invited_user_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(ac.group(1),)); c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(x["workspace_id"],u["id"],"member")); c.commit(); c.close()
            return self.send_json(200,{"accepted":True})
        rdp=re.fullmatch(r"/api/channels/(\d+)/read",path)
        if rdp:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            raw=(self.body() or {}).get("last_read_event_id",0)
            try: requested=max(0,int(raw))
            except (TypeError,ValueError): return self.send_json(400,{"error":"invalid_read_state"})
            cid=int(rdp.group(1))
            with db_lock:
                c=connect()
                c.execute("""INSERT INTO read_states(user_id,channel_id,last_read_event_id)
                    VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET
                    last_read_event_id=CASE WHEN excluded.last_read_event_id > read_states.last_read_event_id
                    THEN excluded.last_read_event_id ELSE read_states.last_read_event_id END""",(u["id"],cid,requested))
                c.commit()
                stored=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone()["last_read_event_id"]
                c.close()
            return self.send_json(200,{"read_state":{"channel_id":cid,"last_read_event_id":stored,"unread_count":0,"mention_count":0}})
        ma=re.fullmatch(r"/api/channels/(\d+)/(archive|unarchive)",path)
        if ma:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(ma.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
                if w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                val=1 if ma.group(2)=="archive" else 0
                c.execute("UPDATE channels SET is_archived=? WHERE id=?",(val,ch["id"])); self.emit_event(c,ch["id"],"channel.archived" if val else "channel.unarchived",{}); c.commit()
                ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close()
            return self.send_json(200,{"channel":self.channel_obj(ch)})
        ml=re.fullmatch(r"/api/channels/(\d+)/leave",path)
        if ml:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(ml.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])); self.emit_event(c,ch["id"],"member.left",{"user_id":u["id"]}); c.commit(); c.close()
            return self.send_json(200,{"channel":self.channel_obj(ch)})
        mjoin=re.fullmatch(r"/api/channels/(\d+)/join",path)
        if mjoin:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(mjoin.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
                role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                if ch["is_private"] and not c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone(): c.close(); return self.send_json(403,{"error":"forbidden"})
                if role and role["role"]=="guest": c.close(); return self.send_json(403,{"error":"forbidden"})
                if not role:
                    if w["join_mode"]!="open": c.close(); return self.send_json(403,{"error":"forbidden"})
                    c.execute("INSERT INTO workspace_members VALUES(?,?,?)",(w["id"],u["id"],"member"))
                c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],u["id"])); self.emit_event(c,ch["id"],"member.joined",{"user_id":u["id"]})
                c.commit(); c.close()
            return self.send_json(200,{"channel":self.channel_obj(ch)})
        mm=re.fullmatch(r"/api/channels/(\d+)/messages",path)
        if mm:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(mm.group(1)),)).fetchone(); c.close()
            if not ch: return self.send_json(404,{"error":"not_found"})
            d=self.body() or {}
            body=d.get("body")
            if not isinstance(body,str) or not body.strip(): return self.send_json(400,{"error":"empty_body"})
            if body.startswith("/") and not body.startswith("//"):
                parts=body.split(" ",1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ""
                if cmd=="/me":
                    if not arg.strip(): return self.send_json(400,{"error":"missing_text"})
                elif cmd=="/shrug":
                    body=(arg+" " if arg else "")+"¯\\_(ツ)_/¯"
                elif cmd in ("/topic","/invite","/archive","/unarchive"):
                    if cmd=="/invite":
                        target=arg.strip().lstrip("@")
                        with db_lock:
                            c=connect(); invited=c.execute("SELECT id,username,display_name,timezone,avatar_url,status_text,status_emoji FROM users WHERE username=?",(target,)).fetchone()
                            if not invited: c.close(); return self.send_json(404,{"error":"user_not_found"})
                            c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],invited["id"]))
                            c.commit(); c.close()
                        return self.send_json(201,{"message":None,"invited_user":user_obj(invited)})
                    if cmd=="/topic":
                        if not arg.strip(): return self.send_json(400,{"error":"missing_topic"})
                        with db_lock:
                            c=connect(); c.execute("UPDATE channels SET topic=? WHERE id=?",(arg,int(mm.group(1)))); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(mm.group(1)),)).fetchone(); c.close()
                        return self.send_json(201,{"message":None,"channel":self.channel_obj(ch)})
                    if cmd in ("/archive","/unarchive"):
                        with db_lock:
                            c=connect(); c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if cmd=="/archive" else 0,int(mm.group(1)))); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(mm.group(1)),)).fetchone(); c.close()
                        return self.send_json(201,{"message":None,"channel":self.channel_obj(ch)})
                else: return self.send_json(400,{"error":"unknown_command"})
            d["body"]=body
            if ch["is_archived"]: return self.send_json(423,{"error":"channel_archived"})
            with db_lock:
                c=connect()
                fids=d.get("file_ids",[]) or []
                if not isinstance(fids,list): c.close(); return self.send_json(400,{"error":"invalid_files"})
                for fid in fids:
                    f=c.execute("SELECT uploader_id,attached_message_id FROM files WHERE id=?",(fid,)).fetchone()
                    if not f or f["uploader_id"]!=u["id"] or f["attached_message_id"] is not None: c.close(); return self.send_json(400,{"error":"invalid_file_attachment"})
                mid=c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)",(ch["id"],u["id"],body,d.get("parent_id"),now())).lastrowid; c.commit()
                row=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
                for fid in fids: c.execute("UPDATE files SET attached_message_id=? WHERE id=?",(mid,fid))
                au=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone()
                fs=c.execute("SELECT * FROM files WHERE attached_message_id=?",(mid,)).fetchall()
                eid=self.emit_event(c,ch["id"],"message.reply" if d.get("parent_id") else "message.created",{"message_id":mid,"body":body})
                c.commit(); c.close()
            attached=[{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]} for f in fs]
            with db_lock:
                c=connect(); w=c.execute("SELECT workspace_id FROM channels WHERE id=?",(ch["id"],)).fetchone()
                mentions=[]
                for uname in re.findall(r"(?<![\\w@])@([A-Za-z0-9_]+)",body):
                    q=c.execute("SELECT u.id FROM users u JOIN workspace_members m ON m.user_id=u.id WHERE u.username=? AND m.workspace_id=?",(uname,w["workspace_id"])).fetchone()
                    if q and q["id"]!=u["id"] and q["id"] not in mentions: mentions.append(q["id"])
                if "@channel" in body or "@here" in body:
                    ids=[x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(ch["id"],u["id"])).fetchall()]
                    if "@here" in body:
                        online={x["user_id"] for x in c.execute("SELECT user_id FROM ws_presence").fetchall()}
                        ids=[x for x in ids if x in online]
                    mentions += ids
                for handle in re.findall(r"(?<![\\w@])@([A-Za-z0-9_][A-Za-z0-9_-]*)",body):
                    g=c.execute("SELECT id FROM groups WHERE workspace_id=? AND handle=?",(w["workspace_id"],handle)).fetchone()
                    if g:
                        mentions += [x["user_id"] for x in c.execute("""SELECT gm.user_id FROM group_members gm
                            JOIN channel_members cm ON cm.user_id=gm.user_id
                            WHERE gm.group_id=? AND cm.channel_id=? AND gm.user_id!=?""",(g["id"],ch["id"],u["id"])).fetchall()]
                mentions=list(dict.fromkeys(mentions)); c.close()
            msg={"id":row["id"],"channel_id":row["channel_id"],"author_id":row["author_id"],"author":user_obj(au),"body":row["body"],"parent_id":row["parent_id"],"reply_count":0,"created_at":row["created_at"],"edited_at":None,"files":attached,"reactions":[],"mentions":mentions}
            return self.send_json(201,{"message":msg})
        if path=="/api/files":
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            length=int(self.headers.get("Content-Length","0"))
            if length>11*1024*1024: return self.send_json(413,{"error":"file_too_large"})
            try:
                form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ={"REQUEST_METHOD":"POST","CONTENT_TYPE":self.headers.get("Content-Type","")})
                item=form["file"]; data=item.file.read()
            except Exception: return self.send_json(400,{"error":"invalid_file"})
            if len(data)>10*1024*1024: return self.send_json(413,{"error":"file_too_large"})
            fn=os.path.basename(item.filename or "file"); ct=item.type or "application/octet-stream"
            with db_lock:
                c=connect(); fid=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(u["id"],fn,ct,len(data),now(),data)).lastrowid; c.commit(); f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone(); c.close()
            return self.send_json(201,{"file":{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]}})
        if path=="/api/dms":
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body() or {}; other=d.get("user_id")
            if not isinstance(other,int) or other==u["id"]: return self.send_json(400,{"error":"invalid_user"})
            a,b=sorted((u["id"],other))
            with db_lock:
                c=connect(); target=c.execute("SELECT id FROM users WHERE id=?",(other,)).fetchone()
                if not target: c.close(); return self.send_json(404,{"error":"not_found"})
                old=c.execute("SELECT channel_id FROM dms WHERE user_a=? AND user_b=?",(a,b)).fetchone()
                if old: cid=old["channel_id"]
                else:
                    cid=c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)",(0,"dm-"+str(a)+"-"+str(b))).lastrowid
                    c.execute("INSERT INTO dms VALUES(?,?,?)",(a,b,cid)); c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,a)); c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,b)); c.commit()
                c.close()
            return self.send_json(200,{"channel_id":cid})
        rx=re.fullmatch(r"/api/messages/(\d+)/reactions",path)
        if rx:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            emoji=(self.body() or {}).get("emoji")
            if not isinstance(emoji,str) or not emoji: return self.send_json(400,{"error":"invalid_emoji"})
            with db_lock:
                c=connect(); row=c.execute("SELECT id FROM messages WHERE id=? AND deleted=0",(int(rx.group(1)),)).fetchone()
                if not row: c.close(); return self.send_json(404,{"error":"not_found"})
                c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(row["id"],u["id"],emoji)); self.emit_event(c, self.message_channel(c,row["id"]), "reaction.added", {"message_id":row["id"],"emoji":emoji}); c.commit(); out=self.reaction_list(c,row["id"]); c.close()
            return self.send_json(200,{"reactions":out})
        pp=re.fullmatch(r"/api/messages/(\d+)/pin",path)
        if pp:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect(); row=c.execute("SELECT id FROM messages WHERE id=? AND deleted=0",(int(pp.group(1)),)).fetchone()
                if not row: c.close(); return self.send_json(404,{"error":"not_found"})
                c.execute("INSERT OR IGNORE INTO pins VALUES(?,?,?)",(row["id"],u["id"],now())); c.commit()
                x=c.execute("SELECT * FROM pins WHERE message_id=?",(row["id"],)).fetchone(); c.close()
            return self.send_json(200,{"pin":{"message_id":x["message_id"],"pinned_by":x["pinned_by"],"pinned_at":x["pinned_at"]}})
        if path=="/api/workspaces":
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body()
            if not isinstance(d,dict) or not re.fullmatch(r"[a-z0-9-]{2,32}",str(d.get("slug",""))) or not isinstance(d.get("name"),str) or not d["name"]:
                return self.send_json(400,{"error":"invalid_workspace"})
            with db_lock:
                c=connect()
                try:
                    wid=c.execute("INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)",(d["slug"],d["name"],u["id"])).lastrowid
                    c.execute("INSERT INTO workspace_members VALUES(?,?,?)",(wid,u["id"],"owner"))
                    cid=c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")).lastrowid
                    c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"])); c.commit()
                    w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                except sqlite3.IntegrityError:
                    c.rollback(); c.close(); return self.send_json(409,{"error":"slug_exists"})
            return self.send_json(201,{"workspace":self.workspace_obj(w),"general_channel":self.channel_obj(ch)})
        mc=re.fullmatch(r"/api/workspaces/([^/]+)/channels",path)
        if mc:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            d=self.body() or {}
            if not isinstance(d.get("name"),str) or not re.fullmatch(r"[a-z0-9-]{1,32}",d.get("name","")):
                return self.send_json(400,{"error":"invalid_channel"})
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(mc.group(1),)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                rr=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                role=rr["role"] if rr else None
                if role not in ("owner","admin","member"): c.close(); return self.send_json(403,{"error":"forbidden"})
                if d.get("is_private") and role not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
                if len(d.get("topic",""))>250: c.close(); return self.send_json(400,{"error":"invalid_topic"})
                try:
                    cid=c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],d["name"],int(bool(d.get("is_private"))),d.get("topic",""))).lastrowid
                    c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,u["id"]))
                    c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                except sqlite3.IntegrityError:
                    c.rollback(); c.close(); return self.send_json(409,{"error":"channel_exists"})
            return self.send_json(201,{"channel":self.channel_obj(ch)})
        if path.startswith("/api/workspaces/") and path.endswith("/transfer_ownership"):
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            slug=path.split("/")[3]; d=self.body() or {}
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                if u["id"]!=w["owner_id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                t=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],d.get("new_owner_id"))).fetchone()
                if not t or t["role"]!="admin": c.close(); return self.send_json(400,{"error":"target_must_be_admin"})
                c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"]))
                c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],d["new_owner_id"]))
                c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(d["new_owner_id"],w["id"])); c.commit(); c.close()
            return self.send_json(200,{"workspace":self.workspace_obj(w)})
        if path=="/api/auth/register":
            d=self.body()
            if not isinstance(d,dict) or set(d)-{"username","password","display_name"} or not isinstance(d.get("username"),str) or not re.fullmatch(r"[A-Za-z0-9_]{1,32}",d.get("username","")) or not isinstance(d.get("password"),str) or len(d["password"])<8:
                return self.send_json(400,{"error":"invalid_registration"})
            name=d.get("display_name") or d["username"]
            if len(name)>200: return self.send_json(400,{"error":"invalid_display_name"})
            with db_lock:
                c=connect()
                try:
                    cur=c.execute("INSERT INTO users(username,password,display_name,timezone,created_at) VALUES(?,?,?,?,?)",(d["username"],d["password"],name,"UTC",now()))
                    uid=cur.lastrowid; tok=secrets.token_urlsafe(32)
                    c.execute("INSERT INTO tokens(token,user_id,created_at) VALUES(?,?,?)",(tok,uid,now())); c.commit()
                    u=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
                except sqlite3.IntegrityError:
                    c.rollback(); c.close(); return self.send_json(409,{"error":"username_exists"})
                c.close()
            return self.send_json(201,{"user":user_obj(u),"token":tok})
        if path=="/api/auth/login":
            d=self.body()
            if not isinstance(d,dict): return self.send_json(400,{"error":"invalid_json"})
            with db_lock:
                c=connect(); u=c.execute("SELECT * FROM users WHERE username=? AND password=?",(d.get("username"),d.get("password"))).fetchone()
                if not u: c.close(); return self.send_json(401,{"error":"invalid_credentials"})
                tok=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?,?)",(tok,u["id"],now())); c.commit(); c.close()
            return self.send_json(200,{"user":user_obj(u),"token":tok})
        self.send_json(404,{"error":"not_found"})
    def do_PATCH(self):
        path=urlparse(self.path).path
        u=self.auth_user()
        if not u: return self.send_json(401,{"error":"unauthorized"})
        m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",path)
        if m:
            d=self.body() or {}; newrole=d.get("role")
            if newrole not in ("admin","member","guest"): return self.send_json(400,{"error":"invalid_role"})
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(m.group(1),)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                actor=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                target=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],int(m.group(2)))).fetchone()
                if not target: c.close(); return self.send_json(404,{"error":"not_found"})
                if newrole=="owner" or target["role"]=="owner" or not actor or actor["role"] not in ("owner","admin") or (actor["role"]=="admin" and target["role"]=="admin"):
                    c.close(); return self.send_json(403 if newrole!="owner" else 400,{"error":"forbidden"})
                c.execute("UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",(newrole,w["id"],int(m.group(2)))); c.commit(); c.close()
            return self.send_json(200,{"member":{"user_id":int(m.group(2)),"role":newrole}})
        gp=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",path)
        if gp:
            d=self.body() or {}
            with db_lock:
                c=connect(); g=c.execute("SELECT g.*,w.owner_id FROM groups g JOIN workspaces w ON w.id=g.workspace_id WHERE w.slug=? AND g.handle=?",(gp.group(1),gp.group(2))).fetchone()
                if not g: c.close(); return self.send_json(404,{"error":"not_found"})
                if u["id"] not in (g["creator_id"],g["owner_id"]): c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("UPDATE groups SET name=? WHERE id=?",((d.get("name") or g["name"]),g["id"]))
                if "user_ids" in d:
                    c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
                    for uid in d["user_ids"]: c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(g["id"],uid))
                c.commit(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]; c.close()
            return self.send_json(200,{"group":{"id":g["id"],"handle":g["handle"],"name":d.get("name",g["name"]),"member_user_ids":ids}})
        mm=re.fullmatch(r"/api/messages/(\d+)",path)
        if mm:
            d=self.body() or {}
            with db_lock:
                c=connect(); row=c.execute("SELECT * FROM messages WHERE id=?",(int(mm.group(1)),)).fetchone()
                if not row: c.close(); return self.send_json(404,{"error":"not_found"})
                if row["deleted"]: c.close(); return self.send_json(409,{"error":"deleted"})
                if row["author_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                if not isinstance(d.get("body"),str) or not d["body"]: c.close(); return self.send_json(400,{"error":"empty_body"})
                c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(d["body"],now(),row["id"])); self.emit_event(c,row["channel_id"],"message.updated",{"message_id":row["id"],"body":d["body"]}); c.commit()
                row=c.execute("SELECT * FROM messages WHERE id=?",(row["id"],)).fetchone(); out=self.message_obj(c,row); c.close()
            return self.send_json(200,{"message":out})
        rx=re.fullmatch(r"/api/messages/(\d+)/reactions",path)
        if rx:
            d=self.body() or {}; emoji=d.get("emoji")
            if not isinstance(emoji,str) or not emoji: return self.send_json(400,{"error":"invalid_emoji"})
            with db_lock:
                c=connect(); row=c.execute("SELECT id FROM messages WHERE id=? AND deleted=0",(int(rx.group(1)),)).fetchone()
                if not row: c.close(); return self.send_json(404,{"error":"not_found"})
                c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(row["id"],u["id"],emoji)); c.commit(); out=self.reaction_list(c,row["id"]); c.close()
            return self.send_json(200,{"reactions":out})
        mch=re.fullmatch(r"/api/channels/(\d+)",path)
        if mch:
            d=self.body() or {}
            if set(d)!={"topic"} or not isinstance(d.get("topic"),str) or len(d["topic"])>250: return self.send_json(400,{"error":"invalid_topic"})
            with db_lock:
                c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(mch.group(1)),)).fetchone()
                if not ch: c.close(); return self.send_json(404,{"error":"not_found"})
                ok=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
                w=c.execute("SELECT owner_id FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
                if not ok and w["owner_id"]!=u["id"]: c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("UPDATE channels SET topic=? WHERE id=?",(d["topic"],ch["id"])); self.emit_event(c,ch["id"],"channel.updated",{"topic":d["topic"]}); c.commit()
                ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close()
            return self.send_json(200,{"channel":self.channel_obj(ch)})
        mw=re.fullmatch(r"/api/workspaces/([^/]+)",path)
        if mw:
            d=self.body() or {}
            if set(d)-{"name","join_mode"} or ("join_mode" in d and d["join_mode"] not in ("open","invite_only")):
                return self.send_json(400,{"error":"invalid_workspace"})
            with db_lock:
                c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(mw.group(1),)).fetchone()
                if not w: c.close(); return self.send_json(404,{"error":"not_found"})
                role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])).fetchone()
                if not role or role["role"] not in ("owner","admin"): c.close(); return self.send_json(403,{"error":"forbidden"})
                vals=[]; sets=[]
                for k in ("name","join_mode"):
                    if k in d: sets.append(k+"=?"); vals.append(d[k])
                if sets: c.execute("UPDATE workspaces SET "+",".join(sets)+" WHERE id=?",vals+[w["id"]]); c.commit()
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close()
            return self.send_json(200,{"workspace":self.workspace_obj(w)})
        if path!="/api/users/me": return self.send_json(404,{"error":"not_found"})
        d=self.body()
        allowed={"display_name","timezone","avatar_url","status_text","status_emoji"}
        if not isinstance(d,dict) or any(k not in allowed for k in d): return self.send_json(400,{"error":"invalid_profile"})
        limits={"display_name":200,"timezone":128,"avatar_url":2048,"status_text":250,"status_emoji":32}
        for k,v in d.items():
            if not isinstance(v,str) or len(v)>limits[k]: return self.send_json(400,{"error":"invalid_"+k})
        if "timezone" in d:
            try: ZoneInfo(d["timezone"])
            except Exception: return self.send_json(400,{"error":"invalid_timezone"})
        if d:
            with db_lock:
                c=connect(); sets=",".join(k+"=?" for k in d); c.execute("UPDATE users SET "+sets+" WHERE id=?",tuple(d.values())+(u["id"],)); u=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone(); self.emit_event(c,0,"user.updated",{"user":user_obj(u)}); c.commit(); c.close()
        return self.send_json(200,{"user":user_obj(u)})
    def do_DELETE(self):
        path=urlparse(self.path).path; u=self.auth_user()
        if not u: return self.send_json(401,{"error":"unauthorized"})
        gi=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",path)
        iv=re.fullmatch(r"/api/workspaces/([^/]+)/invitations/([^/]+)",path)
        if gi or iv:
            u=self.auth_user()
            if not u: return self.send_json(401,{"error":"unauthorized"})
            with db_lock:
                c=connect()
                if gi: x=c.execute("SELECT g.*,w.owner_id FROM groups g JOIN workspaces w ON w.id=g.workspace_id WHERE w.slug=? AND g.handle=?",(gi.group(1),gi.group(2))).fetchone()
                else: x=c.execute("SELECT i.*,w.owner_id FROM invitations i JOIN workspaces w ON w.id=i.workspace_id WHERE w.slug=? AND i.code=?",(iv.group(1),iv.group(2))).fetchone()
                if not x: c.close(); return self.send_json(200,{"deleted":True}) if gi else self.send_json(404,{"error":"not_found"})
                if u["id"]!=x["owner_id"] and (gi and u["id"]!=x["creator_id"]): c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("DELETE FROM groups WHERE id=?",(x["id"],)) if gi else c.execute("UPDATE invitations SET revoked=1 WHERE code=?",(x["code"],)); c.commit(); c.close()
            return self.send_json(200,{"deleted":True})
        rm=re.fullmatch(r"/api/messages/(\d+)",path)
        if rm:
            with db_lock:
                c=connect(); row=c.execute("SELECT * FROM messages WHERE id=?",(int(rm.group(1)),)).fetchone()
                if not row: c.close(); return self.send_json(404,{"error":"not_found"})
                owner=c.execute("SELECT owner_id FROM workspaces w JOIN channels ch ON ch.workspace_id=w.id WHERE ch.id=?",(row["channel_id"],)).fetchone()
                if row["author_id"]!=u["id"] and (not owner or owner["owner_id"]!=u["id"]): c.close(); return self.send_json(403,{"error":"forbidden"})
                c.execute("UPDATE messages SET deleted=1 WHERE id=?",(row["id"],)); self.emit_event(c,row["channel_id"],"message.deleted",{"message_id":row["id"]}); c.commit(); c.close()
            return self.send_json(200,{"deleted":True})
        pd=re.fullmatch(r"/api/messages/(\d+)/pin",path)
        if pd:
            with db_lock:
                c=connect(); c.execute("DELETE FROM pins WHERE message_id=?",(int(pd.group(1)),)); c.commit(); c.close()
            return self.send_json(200,{"unpinned":True})
        rr=re.fullmatch(r"/api/messages/(\d+)/reactions/(.+)",path)
        if rr:
            with db_lock:
                c=connect(); mid=int(rr.group(1)); em=unquote(rr.group(2)); c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(mid,u["id"],em)); self.emit_event(c,self.message_channel(c,mid),"reaction.removed",{"message_id":mid,"emoji":em}); c.commit(); out=self.reaction_list(c,mid); c.close()
            return self.send_json(200,{"reactions":out})
        self.send_json(404,{"error":"not_found"})
if __name__=="__main__":
    connect().close()
    ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()
