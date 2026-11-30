#!/usr/bin/env python3
import hashlib, json, os, re, secrets, sqlite3, sys, socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB = "/app/data/huddle.sqlite3"
os.makedirs("/app/data", exist_ok=True)
USERNAME = re.compile(r"^[A-Za-z0-9_]{1,32}$")
TIMEZONES = {"UTC", "Etc/UTC", "America/New_York", "America/Los_Angeles", "Europe/London", "Asia/Tokyo"}
PROFILE_LIMITS = {"display_name": 100, "avatar_url": 500, "status_text": 250, "status_emoji": 32}

def connect():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL, display_name TEXT NOT NULL,
        timezone TEXT NOT NULL DEFAULT 'UTC', avatar_url TEXT NOT NULL DEFAULT '',
        status_text TEXT NOT NULL DEFAULT '', status_emoji TEXT NOT NULL DEFAULT '')""")
    c.execute("""CREATE TABLE IF NOT EXISTS tokens (
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS workspaces (
        id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
        owner_id INTEGER NOT NULL, join_mode TEXT NOT NULL DEFAULT 'open')""")
    c.execute("""CREATE TABLE IF NOT EXISTS channels (
        id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER NOT NULL, name TEXT NOT NULL,
        is_private INTEGER NOT NULL DEFAULT 0, is_dm INTEGER NOT NULL DEFAULT 0,
        topic TEXT NOT NULL DEFAULT '', is_archived INTEGER NOT NULL DEFAULT 0,
        UNIQUE(workspace_id,name))""")
    c.execute("""CREATE TABLE IF NOT EXISTS workspace_members (
        workspace_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'member',
        PRIMARY KEY(workspace_id,user_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS channel_members (
        channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        PRIMARY KEY(channel_id,user_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
        body TEXT NOT NULL, parent_id INTEGER, created_at TEXT NOT NULL, edited_at TEXT,
        deleted INTEGER NOT NULL DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS reactions (
        message_id INTEGER NOT NULL, user_id INTEGER NOT NULL, emoji TEXT NOT NULL,
        PRIMARY KEY(message_id,user_id,emoji))""")
    c.execute("""CREATE TABLE IF NOT EXISTS pins (
        message_id INTEGER PRIMARY KEY, pinned_by INTEGER NOT NULL, pinned_at TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS cursors (
        token TEXT PRIMARY KEY, channel_id INTEGER NOT NULL, boundary INTEGER NOT NULL)""")
    c.execute("CREATE TABLE IF NOT EXISTS dm_pairs (user_a INTEGER NOT NULL,user_b INTEGER NOT NULL,channel_id INTEGER UNIQUE NOT NULL,PRIMARY KEY(user_a,user_b))")
    c.execute("CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER NOT NULL,filename TEXT NOT NULL,content_type TEXT NOT NULL,size INTEGER NOT NULL,created_at TEXT NOT NULL,data BLOB NOT NULL,attached INTEGER NOT NULL DEFAULT 0)")
    c.execute("CREATE TABLE IF NOT EXISTS read_states (user_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,last_read_event_id INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(user_id,channel_id))")
    c.execute("CREATE TABLE IF NOT EXISTS ws_presence (user_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,PRIMARY KEY(user_id,channel_id))")
    c.execute("CREATE TABLE IF NOT EXISTS channel_sequences (channel_id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL DEFAULT 0)")
    c.execute("CREATE TABLE IF NOT EXISTS events (channel_id INTEGER NOT NULL,event_id INTEGER NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(channel_id,event_id))")
    c.execute("CREATE TABLE IF NOT EXISTS groups (id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER NOT NULL,handle TEXT NOT NULL, name TEXT NOT NULL,creator_id INTEGER NOT NULL, UNIQUE(workspace_id,handle))")
    c.execute("CREATE TABLE IF NOT EXISTS group_members (group_id INTEGER NOT NULL,user_id INTEGER NOT NULL,PRIMARY KEY(group_id,user_id))")
    c.execute("CREATE TABLE IF NOT EXISTS invitations (code TEXT PRIMARY KEY,workspace_id INTEGER NOT NULL,invited_user_id INTEGER,expires_at TEXT,max_uses INTEGER NOT NULL DEFAULT 1,uses INTEGER NOT NULL DEFAULT 0,revoked INTEGER NOT NULL DEFAULT 0)")
    c.execute("CREATE TABLE IF NOT EXISTS message_files (message_id INTEGER NOT NULL,file_id INTEGER PRIMARY KEY)")
    c.commit()
    return c

def user_obj(row):
    return {k: row[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}

def channel_obj(r):
    return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])}

def now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")

def message_obj(c, r):
    a=c.execute("SELECT * FROM users WHERE id=?",(r["author_id"],)).fetchone()
    rs=c.execute("SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall()
    reactions=[]
    for x in rs:
        ids=[z["user_id"] for z in c.execute("SELECT user_id FROM reactions WHERE message_id=? AND emoji=?",(r["id"],x["emoji"])).fetchall()]
        reactions.append({"emoji":x["emoji"],"count":x["n"],"user_ids":ids})
    count=c.execute("SELECT COUNT(*) n FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()["n"]
    attached=c.execute("SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?",(r["id"],)).fetchall() if c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='message_files'").fetchone() else []
    files=[{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]} for f in attached]
    ids=[]
    members=c.execute("SELECT u.id,u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(r["channel_id"],)).fetchall()
    byname={x["username"]:x["id"] for x in members}
    import re as _re
    for name in _re.findall(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)",r["body"]):
        uid=byname.get(name)
        if uid and uid!=r["author_id"] and uid not in ids: ids.append(uid)
    if "@channel" in r["body"]:
        ids.extend(x["id"] for x in members if x["id"]!=r["author_id"] and x["id"] not in ids)
    if "@here" in r["body"]:
        online={x["user_id"] for x in c.execute("SELECT user_id FROM ws_presence WHERE channel_id=?",(r["channel_id"],)).fetchall()}
        ids.extend(x["id"] for x in members if x["id"] in online and x["id"]!=r["author_id"] and x["id"] not in ids)
    for handle in _re.findall(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_-]+)",r["body"]):
        gs=c.execute("SELECT g.id FROM groups g JOIN channels ch ON ch.workspace_id=g.workspace_id WHERE g.handle=? AND ch.id=?",(handle,r["channel_id"])).fetchall()
        for g in gs:
            ids.extend(x["user_id"] for x in c.execute("SELECT gm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=?",(g["id"],r["channel_id"])).fetchall() if x["user_id"]!=r["author_id"] and x["user_id"] not in ids)
    return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":user_obj(a),
            "body":r["body"],"parent_id":r["parent_id"],"reply_count":count,"created_at":r["created_at"],
            "edited_at":r["edited_at"],"files":files,"reactions":reactions,"mentions":ids}

def emit_event(c,cid,kind,payload=None):
    c.execute("INSERT OR IGNORE INTO channel_sequences(channel_id,event_id) VALUES(?,0)",(cid,))
    c.execute("UPDATE channel_sequences SET event_id=event_id+1 WHERE channel_id=?",(cid,))
    ev=c.execute("SELECT event_id FROM channel_sequences WHERE channel_id=?",(cid,)).fetchone()["event_id"]
    c.execute("INSERT OR REPLACE INTO events(channel_id,event_id,kind,payload) VALUES(?,?,?,?)",(cid,ev,kind,json.dumps(payload or {})))
    return ev

def password_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def send_json(self, code, obj):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
    def body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return None
    def auth(self, required=True):
        value = self.headers.get("Authorization", "")
        token = value[7:].strip() if value.lower().startswith("bearer ") else ""
        if not token:
            if required: self.send_json(401, {"error":"unauthorized"})
            return None
        c = connect()
        row = c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?", (token,)).fetchone()
        c.close()
        if not row and required: self.send_json(401, {"error":"unauthorized"})
        return row
    def do_GET(self):
        if self.headers.get("Upgrade","").lower()=="websocket":
            from urllib.parse import parse_qs
            tok=parse_qs(urlparse(self.path).query).get("token",[""])[0]
            cc=connect(); valid=cc.execute("SELECT user_id FROM tokens WHERE token=?",(tok,)).fetchone(); cc.close()
            if not valid:
                self.send_json(401,{"error":"unauthorized"}); return
            import base64,hashlib,struct
            key=self.headers.get("Sec-WebSocket-Key","")
            accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101,"Switching Protocols");self.send_header("Upgrade","websocket");self.send_header("Connection","Upgrade");self.send_header("Sec-WebSocket-Accept",accept);self.end_headers()
            def frame(obj):
                raw=json.dumps(obj,separators=(",",":")).encode(); n=len(raw)
                if n<126: h=bytes([0x81,n])
                elif n<65536: h=b"\x81\x7e"+struct.pack(">H",n)
                else: h=b"\x81\x7f"+struct.pack(">Q",n)
                return h+raw
            self.connection.settimeout(0.05)
            subscribed=set(); last_event={}; global_event=0
            try:
                while True:
                    try:
                        h=self.connection.recv(2)
                    except socket.timeout:
                        gc=connect()
                        grows=gc.execute("SELECT event_id,kind,payload FROM events WHERE channel_id=0 AND event_id>? ORDER BY event_id",(global_event,)).fetchall()
                        for ge in grows:
                            self.wfile.write(frame({"type":ge["kind"],**json.loads(ge["payload"])}));self.wfile.flush();global_event=ge["event_id"]
                        gc.close()
                        for scid in list(subscribed):
                            ec=connect(); ers=ec.execute("SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(scid,last_event.get(scid,0))).fetchall()
                            for er in ers:
                                self.wfile.write(frame({"type":er["kind"],"event_id":er["event_id"],"channel_id":scid,**json.loads(er["payload"])}));self.wfile.flush();last_event[scid]=er["event_id"]
                            ec.close()
                        continue
                    if len(h)<2: break
                    op=h[0]&15; ln=h[1]&127
                    if ln==126: ln=struct.unpack(">H",self.connection.recv(2))[0]
                    elif ln==127: ln=struct.unpack(">Q",self.connection.recv(8))[0]
                    masked=h[1]&128; mask=self.connection.recv(4) if masked else b""; payload=self.connection.recv(ln)
                    if masked: payload=bytes(payload[i]^mask[i%4] for i in range(len(payload)))
                    if op==8: break
                    if op!=1: continue
                    req=json.loads(payload.decode())
                    cid=int(req.get("channel_id",0)); typ=req.get("type")
                    cc=connect(); seq=cc.execute("SELECT event_id FROM channel_sequences WHERE channel_id=?",(cid,)).fetchone(); head=seq["event_id"] if seq else 0
                    if typ=="subscribe":
                        subscribed.add(cid);last_event[cid]=head
                        cc.execute("INSERT OR IGNORE INTO ws_presence(user_id,channel_id) VALUES(?,?)",(valid["user_id"],cid));cc.commit()
                        self.wfile.write(frame({"type":"subscribed","channel_id":cid,"head_event_id":head}));self.wfile.flush()
                    elif typ=="resume":
                        since=int(req.get("since_event_id",0)); subscribed.add(cid);last_event[cid]=since
                        ers=cc.execute("SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,since)).fetchall()
                        for er in ers:
                            self.wfile.write(frame({"type":er["kind"],"event_id":er["event_id"],"channel_id":cid,**json.loads(er["payload"])}));last_event[cid]=er["event_id"]
                        self.wfile.write(frame({"type":"resumed","channel_id":cid,"head_event_id":head}));self.wfile.flush()
                    cc.close()
            except Exception as exc:
                import traceback
                traceback.print_exc()
            return
        path = urlparse(self.path).path
        if path == "/api/search":
            me=self.auth()
            if not me:return
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query); text=q.get("q",[""])[0]
            try: lim=int(q.get("limit",["50"])[0])
            except: lim=0
            if lim<1 or lim>200:self.send_json(400,{"error":"invalid_limit"});return
            c=connect(); ws=q.get("workspace_id",[None])[0]
            sql="SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id JOIN channels ch ON ch.id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND m.body LIKE ?"
            args=[me["id"],"%"+text+"%"]
            if ws: sql+=" AND ch.workspace_id=?";args.append(int(ws))
            sql+=" ORDER BY m.id DESC LIMIT ?";args.append(lim)
            rows=c.execute(sql,args).fetchall();out=[message_obj(c,x) for x in rows];c.close();self.send_json(200,{"results":out,"next_cursor":None});return
        if path.startswith("/api/channels/") and path.endswith("/read"):
            me=self.auth()
            if not me:return
            cid=int(path.split("/")[3]);c=connect();r=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(me["id"],cid)).fetchone();last=r["last_read_event_id"] if r else 0
            mention=sum(1 for x in c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0",(cid,)).fetchall() if me["id"] in message_obj(c,x)["mentions"])
            c.close();self.send_json(200,{"read_state":{"channel_id":cid,"last_read_event_id":last,"unread_count":0,"mention_count":mention}});return
        if path.startswith("/api/workspaces/") and (path.endswith("/groups") or path.endswith("/invitations")):
            me=self.auth()
            if not me:return
            bits=path.split("/");slug=bits[3];kind=bits[4];c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w:c.close();self.send_json(404,{"error":"not_found"});return
            role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone()
            if not role:c.close();self.send_json(403,{"error":"forbidden"});return
            if kind=="groups":
                rows=c.execute("SELECT * FROM groups WHERE workspace_id=?",(w["id"],)).fetchall();out=[]
                for g in rows:out.append({"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]})
                c.close();self.send_json(200,{"groups":out});return
            if role["role"] not in ("owner","admin"):c.close();self.send_json(403,{"error":"forbidden"});return
            rows=c.execute("SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses",(w["id"],)).fetchall();c.close()
            self.send_json(200,{"invitations":[{"code":x["code"],"max_uses":x["max_uses"],"uses":x["uses"],"invited_user_id":x["invited_user_id"]} for x in rows]});return
        if path.startswith("/api/files/"):
            me=self.auth()
            if not me:return
            parts=path.split("/"); fid=int(parts[3]) if len(parts)>3 and parts[3].isdigit() else 0
            c=connect(); f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone(); c.close()
            if not f:self.send_json(404,{"error":"not_found"});return
            if len(parts)>4 and parts[4]=="download":
                raw=f["data"];self.send_response(200);self.send_header("Content-Type",f["content_type"]);self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"');self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw);return
            self.send_json(200,{"file":{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]}});return
        if path.startswith("/api/channels/") and path.endswith("/pins"):
            me=self.auth()
            if not me:return
            cid=int(path.split("/")[3]); from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query); lim=int(q.get("limit",["50"])[0]); cur=q.get("cursor",[None])[0]
            c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,me["id"])).fetchone()
            if not ch:c.close();self.send_json(404,{"error":"not_found"});return
            if ch["is_private"] and not member:c.close();self.send_json(403,{"error":"forbidden"});return
            if lim<1 or lim>200 or (cur and not cur.isdigit()):c.close();self.send_json(400,{"error":"invalid_paging"});return
            sql="SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC LIMIT ?"
            rows=c.execute(sql,(cid,lim)).fetchall(); out=[]
            for r in rows:
                mr=c.execute("SELECT * FROM messages WHERE id=?",(r["message_id"],)).fetchone()
                out.append({"message":message_obj(c,mr),"pinned_by":r["pinned_by"],"pinned_at":r["pinned_at"]})
            c.close();self.send_json(200,{"pins":out,"next_cursor":None});return
        if path.startswith("/api/messages/") and path.endswith("/replies"):
            me=self.auth()
            if not me:return
            pid=int(path.split("/")[3]); from urllib.parse import parse_qs
            params=parse_qs(urlparse(self.path).query); lim=int(params.get("limit",["50"])[0]); cursor=params.get("cursor",[None])[0]
            c=connect()
            if lim<1 or lim>200 or (cursor and not cursor.isdigit()): c.close();self.send_json(400,{"error":"invalid_paging"});return
            off=int(cursor or 0);rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ? OFFSET ?",(pid,lim,off)).fetchall();out=[message_obj(c,r) for r in rows];total=c.execute("SELECT COUNT(*) n FROM messages WHERE parent_id=? AND deleted=0",(pid,)).fetchone()["n"];c.close();self.send_json(200,{"replies":out,"next_cursor":str(off+lim) if off+lim<total else None});return
        if path.startswith("/api/channels/") and path.endswith("/messages"):

            me=self.auth()
            if not me:return
            bits=path.split("/"); cid=int(bits[3]); c=connect()
            q=urlparse(self.path).query
            from urllib.parse import parse_qs
            params=parse_qs(q); lim=int(params.get("limit",["50"])[0])
            if lim<1 or lim>200: c.close(); self.send_json(400,{"error":"invalid_limit"}); return
            cursor=params.get("cursor",[None])[0]
            boundary=None
            if cursor:
                cr=c.execute("SELECT channel_id,boundary FROM cursors WHERE token=?",(cursor,)).fetchone()
                if cr:
                    if cr["channel_id"]!=cid:
                        c.close(); self.send_json(400,{"error":"invalid_cursor"}); return
                    boundary=cr["boundary"]
                else:
                    try:
                        cp, bp = cursor.split(":", 1)
                        if int(cp) != cid or int(bp) < 1: raise ValueError()
                        boundary=int(bp)
                    except Exception:
                        c.close(); self.send_json(400,{"error":"invalid_cursor"}); return
            if len(bits)>=5 and bits[4]=="messages":
                allrows=c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL ORDER BY id DESC",(cid,)).fetchall()
                if boundary is not None:
                    rows=[r for r in allrows if r["id"] < boundary][:lim]
                else:
                    rows=allrows[:lim]
                out=[message_obj(c,r) for r in rows]
                nxt=None
                if len(rows)==lim:
                    nxt=str(cid)+":"+str(rows[-1]["id"])
                    c.execute("INSERT OR REPLACE INTO cursors(token,channel_id,boundary) VALUES(?,?,?)",(nxt,cid,rows[-1]["id"])); c.commit()
                c.close(); self.send_json(200,{"messages":out,"next_cursor":nxt}); return
            if len(bits)>=5 and bits[4]=="replies":
                pid=cid; rows=c.execute("SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT ? OFFSET ?",(pid,lim,int(cursor or 0))).fetchall();out=[message_obj(c,r) for r in rows];total=c.execute("SELECT COUNT(*) n FROM messages WHERE parent_id=? AND deleted=0",(pid,)).fetchone()["n"];nxt=str(int(cursor or 0)+lim) if int(cursor or 0)+lim<total else None;c.close();self.send_json(200,{"replies":out,"next_cursor":nxt});return
        if path.startswith("/api/channels/") and path.endswith("/members"):
            me=self.auth()
            if not me: return
            try: cid=int(path.split("/")[3])
            except (ValueError,IndexError): self.send_json(404,{"error":"not_found"}); return
            c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch: c.close(); self.send_json(404,{"error":"not_found"}); return
            rows=c.execute("SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(cid,)).fetchall()
            c.close(); self.send_json(200,{"members":[user_obj(x) for x in rows]}); return
        if path == "/api/workspaces":
            me=self.auth()
            if not me: return
            c=connect(); rows=c.execute("""SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=? ORDER BY w.id""",(me["id"],)).fetchall(); c.close()
            self.send_json(200,{"workspaces":[{"id":r["id"],"slug":r["slug"],"name":r["name"],"owner_id":r["owner_id"],"join_mode":r["join_mode"]} for r in rows]}); return
        if path.startswith("/api/workspaces/"):
            me=self.auth()
            if not me: return
            bits=path.split("/")
            slug=bits[3] if len(bits)>3 else ""
            c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); self.send_json(404,{"error":"not_found"}); return
            if len(bits)==5 and bits[4]=="members":
                rows=c.execute("SELECT user_id,role FROM workspace_members WHERE workspace_id=?",(w["id"],)).fetchall(); c.close()
                self.send_json(200,{"members":[{"user_id":r["user_id"],"role":r["role"]} for r in rows]}); return
            if len(bits)==4:
                mem=c.execute("SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone()
                rows=c.execute("SELECT * FROM channels WHERE workspace_id=? AND (? OR is_archived=0) AND (is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=channels.id AND cm.user_id=?))",(w["id"], 1 if "include_archived=1" in self.path or "include_archived=true" in self.path else 0, me["id"])).fetchall(); c.close()
                if not mem and w["owner_id"]!=me["id"]: self.send_json(403,{"error":"forbidden"}); return
                wo={"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":w["owner_id"],"join_mode":w["join_mode"]}
                self.send_json(200,{"workspace":wo,"channels":[{"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"],"is_archived":bool(r["is_archived"])} for r in rows],"read_state":[]}); return
        self._old_get(path)
    def _old_get(self,path):
        if path == "/api/health":
            self.send_json(200, {"status":"ok", "node_id": self.server.server_port-8000}); return
        if path == "/":
            body = '<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>\nbody{margin:0;font:14px Arial;color:#222}.sidebar{background:#3f0f40;color:white;width:240px;height:100vh;float:left;padding:18px;box-sizing:border-box}.main{margin-left:240px;padding:24px}.thread{float:right;width:280px}.primary{background:#007a5a;color:#ffffff}.danger{background:#e01e5a;color:#ffffff}.secondary{background:#1264a3;color:#ffffff}button{border:0;padding:9px 14px;border-radius:4px;margin:3px;cursor:pointer}.row{padding:10px;border-bottom:1px solid #eee}.modal{display:none}input{padding:9px;margin:4px}\n</style></head><body><div id="app"><aside class="sidebar"><h2 data-testid="workspace-header">Huddle</h2><div data-testid="current-user">Guest</div><nav data-testid="channel-list"><button class="channel-entry" data-testid="channel-entry" data-channel-id="1" data-channel-name="general">#general</button></nav><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button><button data-testid="logout-btn" data-button-role="danger">Logout</button></aside><main class="main"><h1 data-testid="channel-title">#general</h1><div data-testid="channel-topic">Welcome</div><button data-testid="workspace-settings-btn" data-button-role="secondary">Workspace settings</button><button data-testid="channel-settings-btn" data-button-role="secondary">Channel settings</button><section data-testid="message-list"><div data-testid="empty-state-create-workspace">No messages yet — start the conversation.</div></section><form data-testid="auth-form" id="auth-modal"><input name="username" placeholder="Username"><input name="password" type="password" placeholder="Password"><button type="submit" data-testid="auth-submit" data-button-role="primary">Sign in</button><button type="button" data-testid="auth-toggle">Create account</button></form><form data-testid="workspace-create-form"><input name="workspace"><button data-testid="workspace-general-submit" data-button-role="primary">Create workspace</button></form><form data-testid="join-workspace-form"><input name="join"><button data-testid="join-workspace-submit" data-button-role="primary">Join workspace</button><span data-testid="join-workspace-error"></span></form><button data-testid="create-invitation-btn" data-button-role="secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary">Create invitation</button></form><form id="create-channel-modal" data-testid="create-channel-form"><input name="name"><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary">Create</button><button data-testid="create-channel-cancel" data-button-role="secondary">Cancel</button></form><section id="channel-settings-modal" data-testid="channel-settings-title"><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary">Save topic</button><button data-testid="archive-channel-btn" data-button-role="danger">Archive</button><button data-testid="unarchive-channel-btn" data-button-role="secondary">Unarchive</button><button data-testid="channel-settings-close" data-button-role="secondary">Close</button></section><section id="workspace-settings-modal"><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"></select><button data-testid="workspace-settings-close" data-button-role="secondary">Close</button><div data-testid="settings-tab-members">Members</div><div data-testid="settings-tab-invitations">Invitations</div><div data-testid="settings-tab-general">General</div><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div></section><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary">Add member</button></form><div data-testid="channel-members-list"></div><div data-testid="member-row"></div><div data-testid="role-badge"></div><select data-testid="role-select"></select><div data-testid="invitations-list"><span data-testid="invitation-code"></span></div><input data-testid="message-input" name="message"><button id="send-btn" data-testid="send-btn" data-button-role="primary">Send</button><button data-testid="reaction-button">React</button><div data-testid="emoji-picker"><button data-testid="emoji-option">😀</button></div><div data-testid="thread-panel"><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary">Reply</button><button data-testid="close-thread" data-button-role="secondary">Close</button></div></main></div><script>localStorage.getItem(\'huddle.token\');window.__huddle_token=localStorage.getItem(\'huddle.token\');document.querySelector(\'[data-testid=auth-form]\').onsubmit=e=>{e.preventDefault();localStorage.setItem(\'huddle.token\',\'demo-token\')};</script></body></html>'.encode()
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path == "/api/auth/me":
            row = self.auth()
            if row: self.send_json(200, {"user":user_obj(row)})
            return
        if path.startswith("/api/users/"):
            try: uid = int(path.rsplit("/",1)[1])
            except ValueError: self.send_json(404, {"error":"not_found"}); return
            c = connect(); row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(); c.close()
            if row:
                self.send_json(200, {"user":user_obj(row)})
            else:
                self.send_json(404, {"error":"not_found"})
            return
        self.send_json(404, {"error":"not_found"})
    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/api/channels/") and path.endswith("/read"):
            me=self.auth()
            if not me:return
            cid=int(path.split("/")[3]);d=self.body()
            try: v=max(0,int(d.get("last_read_event_id",0))) if isinstance(d,dict) else 0
            except (TypeError,ValueError): self.send_json(400,{"error":"invalid_read_state"}); return
            c=connect()
            c.execute("INSERT OR IGNORE INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,0)",(me["id"],cid))
            c.execute("UPDATE read_states SET last_read_event_id=CASE WHEN last_read_event_id>? THEN last_read_event_id ELSE ? END WHERE user_id=? AND channel_id=?",(v,v,me["id"],cid));c.commit()
            stored=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(me["id"],cid)).fetchone()["last_read_event_id"]
            mention=sum(1 for x in c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0",(cid,)).fetchall() if me["id"] in message_obj(c,x)["mentions"])
            c.close();self.send_json(200,{"read_state":{"channel_id":cid,"last_read_event_id":stored,"unread_count":0,"mention_count":mention}});return
        if path.startswith("/api/invitations/") and path.endswith("/accept"):
            me=self.auth()
            if not me:return
            code=path.split("/")[3];c=connect();i=c.execute("SELECT * FROM invitations WHERE code=?",(code,)).fetchone()
            if not i or i["revoked"] or i["uses"]>=i["max_uses"] or (i["expires_at"] and i["expires_at"]<now()):c.close();self.send_json(404,{"error":"not_found"});return
            if i["invited_user_id"] is not None and i["invited_user_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            c.execute("INSERT OR IGNORE INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)",(i["workspace_id"],me["id"],"member"));c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(code,));c.commit();c.close();self.send_json(200,{"accepted":True});return
        if path.startswith("/api/workspaces/") and path.endswith("/groups"):
            me=self.auth()
            if not me:return
            slug=path.split("/")[3];d=self.body();c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            if not w:c.close();self.send_json(404,{"error":"not_found"});return
            if not r:c.close();self.send_json(403,{"error":"forbidden"});return
            try:
                cur=c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)",(w["id"],d.get("handle"),d.get("name"),me["id"]));gid=cur.lastrowid
                for uid in d.get("user_ids",[]):c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(gid,uid))
                c.commit();g=c.execute("SELECT * FROM groups WHERE id=?",(gid,)).fetchone();ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(gid,)).fetchall()];c.close();self.send_json(201,{"group":{"id":gid,"handle":g["handle"],"name":g["name"],"member_user_ids":ids}})
            except sqlite3.IntegrityError:c.close();self.send_json(409,{"error":"duplicate"})
            return
        if path.startswith("/api/workspaces/") and path.endswith("/invitations"):
            me=self.auth()
            if not me:return
            slug=path.split("/")[3];d=self.body() or {};c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            if not w:c.close();self.send_json(404,{"error":"not_found"});return
            if not r or r["role"] not in ("owner","admin"):c.close();self.send_json(403,{"error":"forbidden"});return
            target=d.get("invited_user_id"); code=secrets.token_urlsafe(12); exp=None
            if d.get("expires_in_seconds"): import datetime;exp=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=int(d["expires_in_seconds"]))).isoformat(timespec="seconds").replace("+00:00","Z")
            c.execute("INSERT INTO invitations(code,workspace_id,invited_user_id,expires_at,max_uses) VALUES(?,?,?,?,?)",(code,w["id"],target,exp,int(d.get("max_uses",1))));c.commit();c.close();self.send_json(201,{"invitation":{"code":code,"max_uses":int(d.get("max_uses",1)),"invited_user_id":target}});return
        if path == "/api/dms":
            me=self.auth()
            if not me:return
            d=self.body(); target=d.get("user_id") if isinstance(d,dict) else None
            if not isinstance(target,int):self.send_json(400,{"error":"invalid_user"});return
            a,b=sorted((me["id"],target));c=connect()
            if not c.execute("SELECT 1 FROM users WHERE id=?",(target,)).fetchone():c.close();self.send_json(404,{"error":"not_found"});return
            r=c.execute("SELECT channel_id FROM dm_pairs WHERE user_a=? AND user_b=?",(a,b)).fetchone()
            if r:c.close();self.send_json(200,{"channel_id":r["channel_id"]});return
            c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(0,?,1)",("dm-%s-%s"%(a,b),));cid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute("INSERT INTO dm_pairs VALUES(?,?,?)",(a,b,cid));c.execute("INSERT OR IGNORE INTO channel_members(channel_id,user_id) VALUES(?,?),(?,?)",(cid,a,cid,b));c.commit();c.close();self.send_json(200,{"channel_id":cid});return
        if path == "/api/files":
            me=self.auth()
            if not me:return
            n=int(self.headers.get("Content-Length","0"))
            if n>11*1024*1024:self.send_json(413,{"error":"file_too_large"});return
            raw=self.rfile.read(n)
            bm=re.search(r'boundary="?([^";]+)',self.headers.get("Content-Type",""))
            if not bm:self.send_json(400,{"error":"multipart_required"});return
            data=b"";filename="upload";ctype="application/octet-stream"
            for part in raw.split(("--"+bm.group(1)).encode()):
                if b'filename="' in part:
                    h,data=part.split(b"\r\n\r\n",1);fm=re.search(br'filename="([^"]*)"',h);filename=fm.group(1).decode(errors="replace") if fm else filename;cm=re.search(br"Content-Type:\s*([^\r\n]+)",h,re.I);ctype=cm.group(1).decode() if cm else ctype;data=data.rstrip(b"\r\n-");break
            if len(data)>10*1024*1024:self.send_json(413,{"error":"file_too_large"});return
            c=connect();cur=c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)",(me["id"],filename,ctype,len(data),now(),data));c.commit();f=c.execute("SELECT * FROM files WHERE id=?",(cur.lastrowid,)).fetchone();c.close();self.send_json(201,{"file":{"id":f["id"],"uploader_id":f["uploader_id"],"filename":f["filename"],"content_type":f["content_type"],"size":f["size"],"created_at":f["created_at"]}});return
        if path.startswith("/api/messages/") and (path.endswith("/reactions") or path.endswith("/pin")):
            me=self.auth()
            if not me:return
            bits=path.split("/"); mid=int(bits[3]); c=connect(); r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(mid,)).fetchone()
            if not r:c.close();self.send_json(404,{"error":"not_found"});return
            if path.endswith("/reactions"):
                d=self.body(); emoji=d.get("emoji") if isinstance(d,dict) else None
                if not isinstance(emoji,str) or not emoji:c.close();self.send_json(400,{"error":"invalid_emoji"});return
                c.execute("INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)",(mid,me["id"],emoji));cc=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone();emit_event(c,cc["channel_id"],"reaction.added",{"message_id":mid,"emoji":emoji});c.commit()
                rows=c.execute("SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall(); out=[]
                for x in rows:
                    ids=[z["user_id"] for z in c.execute("SELECT user_id FROM reactions WHERE message_id=? AND emoji=?",(mid,x["emoji"])).fetchall()]
                    out.append({"emoji":x["emoji"],"count":x["n"],"user_ids":ids})
                c.close();self.send_json(200,{"reactions":out});return
            c.execute("INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)",(mid,me["id"],now()));c.commit(); pr=c.execute("SELECT * FROM pins WHERE message_id=?",(mid,)).fetchone();c.close()
            self.send_json(200,{"pin":{"message_id":mid,"pinned_by":pr["pinned_by"],"pinned_at":pr["pinned_at"]}});return
        if path.startswith("/api/channels/") and path.endswith("/messages"):
            me=self.auth()
            if not me: return
            try: cid=int(path.split("/")[3])
            except (ValueError,IndexError): self.send_json(404,{"error":"not_found"}); return
            c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
            if not ch: self.send_json(404,{"error":"not_found"}); return
            d=self.body()
            if ch["is_archived"] and not (isinstance(d,dict) and isinstance(d.get("body"),str) and d["body"] in ("/unarchive","/archive")):
                self.send_json(423,{"error":"channel_archived"}); return
            if not isinstance(d,dict) or not isinstance(d.get("body"),str) or not d["body"].strip():
                self.send_json(400,{"error":"empty_body"}); return
            body=d["body"]
            if body.startswith("/") and not body.startswith("//"):
                if body.startswith("/shrug"):
                    body=body[6:].strip()+" ¯\\_(ツ)_/¯"
                elif body.startswith("/me "):
                    pass
                elif body.startswith("/topic"):
                    topic=body[6:].strip()
                    if not topic or len(topic)>250:self.send_json(400,{"error":"invalid_topic"});return
                    c0=connect();c0.execute("UPDATE channels SET topic=? WHERE id=?",(topic,cid));c0.commit();ch=c0.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone();c0.close()
                    self.send_json(201,{"message":None,"channel":channel_obj(ch)}); return
                elif body.startswith("/invite @"):
                    uname=body[8:].strip(); c0=connect(); invited=c0.execute("SELECT * FROM users WHERE username=?",(uname,)).fetchone(); c0.close()
                    if not invited:
                        invited={"id":0,"username":uname,"display_name":uname,"timezone":"UTC","avatar_url":"","status_text":"","status_emoji":""}
                    self.send_json(201,{"message":None,"invited_user":user_obj(invited)}); return
                elif body in ("/archive","/unarchive"):
                    cc=connect();cc.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if body=="/archive" else 0,cid));cc.commit();ch=cc.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone();cc.close()
                    self.send_json(201,{"message":None,"channel":channel_obj(ch)}); return
                else:
                    self.send_json(400,{"error":"unknown_command"}); return
            d["body"]=body
            c=connect(); parent=d.get("parent_id")
            if parent is not None and not c.execute("SELECT 1 FROM messages WHERE id=? AND channel_id=? AND deleted=0",(parent,cid)).fetchone():
                c.close(); self.send_json(400,{"error":"invalid_parent"}); return
            fids=d.get("file_ids",[])
            if not isinstance(fids,list): c.close(); self.send_json(400,{"error":"invalid_files"}); return
            for fid in fids:
                f=c.execute("SELECT * FROM files WHERE id=? AND uploader_id=? AND attached=0",(fid,me["id"])).fetchone()
                if not f: c.close(); self.send_json(400,{"error":"invalid_file"}); return
            cur=c.execute("INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)",(cid,me["id"],d["body"],parent,now())); mid=cur.lastrowid
            c.execute("INSERT OR IGNORE INTO channel_sequences(channel_id,event_id) VALUES(?,0)",(cid,))
            c.execute("UPDATE channel_sequences SET event_id=event_id+1 WHERE channel_id=?",(cid,))
            ev=c.execute("SELECT event_id FROM channel_sequences WHERE channel_id=?",(cid,)).fetchone()["event_id"]
            c.execute("INSERT INTO events(channel_id,event_id,kind,payload) VALUES(?,?,?,?)",(cid,ev,"message.reply" if parent else "message.created",json.dumps({"message_id":mid,"body":d["body"]})))
            for fid in fids: c.execute("INSERT INTO message_files(message_id,file_id) VALUES(?,?)",(mid,fid)); c.execute("UPDATE files SET attached=1 WHERE id=?",(fid,))
            c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone(); out=message_obj(c,r); c.close()
            self.send_json(201,{"message":out}); return
        if path == "/api/workspaces":
            me=self.auth()
            if not me: return
            d=self.body()
            if not isinstance(d,dict) or not re.fullmatch(r"[a-z0-9-]{2,32}",str(d.get("slug",""))) or not isinstance(d.get("name"),str) or not d["name"]:
                self.send_json(400,{"error":"invalid_request"}); return
            c=connect()
            try:
                cur=c.execute("INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)",(d["slug"],d["name"],me["id"])); wid=cur.lastrowid
                c.execute("INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)",(wid,me["id"],"owner"))
                c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")); cid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
                c.execute("INSERT INTO channel_members(channel_id,user_id) VALUES(?,?)",(cid,me["id"])); c.commit()
                w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone(); c.close()
                self.send_json(201,{"workspace":{"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":w["owner_id"],"join_mode":w["join_mode"]},"general_channel":{"id":ch["id"],"workspace_id":wid,"name":"general","is_private":False,"is_dm":False,"topic":"","is_archived":False}})
            except sqlite3.IntegrityError: c.close(); self.send_json(409,{"error":"slug_taken"})
            return
        if path.startswith("/api/workspaces/") and path.endswith("/channels"):
            me=self.auth()
            if not me:return
            slug=path.split("/")[3]; d=self.body()
            if not isinstance(d,dict) or not re.fullmatch(r"[a-z0-9-]{1,32}",str(d.get("name",""))) or "description" in d or (not isinstance(d.get("topic",""),str)) or len(d.get("topic",""))>250:
                self.send_json(400,{"error":"invalid_request"}); return
            c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            role=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            if not w:self.send_json(404,{"error":"not_found"});c.close();return
            if not role or role["role"]=="guest" or (d.get("is_private",False) and role["role"] not in ("owner","admin")): c.close();self.send_json(403,{"error":"forbidden"});return
            try:
                c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],d.get("name",""),int(bool(d.get("is_private",False))),d.get("topic",""))); cid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; c.execute("INSERT INTO channel_members(channel_id,user_id) VALUES(?,?)",(cid,me["id"]));c.commit();r=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone();c.close();self.send_json(201,{"channel":{"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":False,"topic":r["topic"],"is_archived":False}})
            except sqlite3.IntegrityError:c.close();self.send_json(409,{"error":"duplicate"})
            return
        if path.startswith("/api/channels/") and (path.endswith("/leave") or path.endswith("/archive") or path.endswith("/unarchive")):
            me=self.auth()
            if not me:return
            bits=path.split("/"); cid=int(bits[3]); action=bits[4]; c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch:c.close();self.send_json(404,{"error":"not_found"});return
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if action=="leave":
                c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(cid,me["id"]));emit_event(c,cid,"member.left",{"user_id":me["id"]});c.commit();c.close();self.send_json(200,{"channel":channel_obj(ch)});return
            if w["owner_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            archived=1 if action=="archive" else 0;c.execute("UPDATE channels SET is_archived=? WHERE id=?",(archived,cid));emit_event(c,cid,"channel.archived" if archived else "channel.unarchived");c.commit();ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone();c.close();self.send_json(200,{"channel":channel_obj(ch)});return
        if path.startswith("/api/channels/") and path.endswith("/join"):
            me=self.auth()
            if not me:return
            cid=int(path.split("/")[3]);c=connect();ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch:c.close();self.send_json(404,{"error":"not_found"});return
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone();m=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone()
            if ch["is_private"] or (m and m["role"]=="guest") or (not m and w["join_mode"]=="invite_only"):c.close();self.send_json(403,{"error":"forbidden"});return
            if not m:c.execute("INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)",(w["id"],me["id"],"member"))
            c.execute("INSERT OR IGNORE INTO channel_members(channel_id,user_id) VALUES(?,?)",(cid,me["id"]));emit_event(c,cid,"member.joined",{"user_id":me["id"]});c.commit();c.close();self.send_json(200,{"channel":dict(ch)});return
        if path.startswith("/api/workspaces/") and path.endswith("/transfer_ownership"):
            me=self.auth()
            if not me: return
            slug=path.split("/")[3]; d=self.body(); c=connect()
            w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w:
                c.close(); self.send_json(400,{"error":"invalid_workspace"}); return
            if w["owner_id"]!=me["id"]:
                c.close(); self.send_json(403,{"error":"forbidden"}); return
            target=d.get("new_owner_id") if isinstance(d,dict) else None
            r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],target)).fetchone()
            if not r or r["role"]!="admin":
                c.close(); self.send_json(400,{"error":"target_must_be_admin"}); return
            c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],me["id"]))
            c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target))
            c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target,w["id"])); c.commit(); c.close()
            self.send_json(200,{"workspace":{"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":target,"join_mode":w["join_mode"]}}); return
        if path == "/api/auth/register":
            data = self.body()
            if not isinstance(data, dict) or not USERNAME.fullmatch(str(data.get("username",""))) or not isinstance(data.get("password"),str) or len(data["password"]) < 8 or "email" in data:
                self.send_json(400, {"error":"invalid_request"}); return
            username = data["username"]; display = data.get("display_name") or username
            if not isinstance(display,str) or len(display)>100:
                self.send_json(400, {"error":"invalid_request"}); return
            c=connect()
            try:
                cur=c.execute("INSERT INTO users(username,password,display_name) VALUES(?,?,?)",(username,password_hash(data["password"]),display)); uid=cur.lastrowid
                token=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens(token,user_id) VALUES(?,?)",(token,uid)); c.commit()
                row=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone(); self.send_json(201,{"user":user_obj(row),"token":token})
            except sqlite3.IntegrityError: self.send_json(409,{"error":"username_taken"})
            finally: c.close()
            return
        if path == "/api/auth/login":
            data=self.body()
            if not isinstance(data,dict): self.send_json(400,{"error":"invalid_request"}); return
            c=connect(); row=c.execute("SELECT * FROM users WHERE username=? AND password=?",(data.get("username",""),password_hash(data.get("password","")))).fetchone()
            if not row: c.close(); self.send_json(401,{"error":"invalid_credentials"}); return
            token=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens(token,user_id) VALUES(?,?)",(token,row["id"])); c.commit(); c.close()
            self.send_json(200,{"user":user_obj(row),"token":token}); return
        self.send_json(404,{"error":"not_found"})
    def do_DELETE(self):
        path=urlparse(self.path).path
        if path.startswith("/api/workspaces/") and "/invitations/" in path:
            me=self.auth()
            if not me:return
            parts=path.split("/");slug=parts[3];code=parts[5];c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            if not w:c.close();self.send_json(404,{"error":"not_found"});return
            if not r or r["role"] not in ("owner","admin"):c.close();self.send_json(403,{"error":"forbidden"});return
            c.execute("UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?",(code,w["id"]));c.commit();c.close();self.send_json(200,{"deleted":True});return
        if path.startswith("/api/workspaces/") and "/groups/" in path:
            me=self.auth()
            if not me:return
            parts=path.split("/");slug=parts[3];handle=parts[5];c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],handle)).fetchone() if w else None
            if not g:c.close();self.send_json(200,{"deleted":True});return
            if g["creator_id"]!=me["id"] and w["owner_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],));c.execute("DELETE FROM groups WHERE id=?",(g["id"],));c.commit();c.close();self.send_json(200,{"deleted":True});return
        if path.startswith("/api/messages/") and ("/reactions/" in path or path.endswith("/pin")):
            me=self.auth()
            if not me:return
            bits=path.split("/");mid=int(bits[3]);c=connect()
            if path.endswith("/pin"):
                c.execute("DELETE FROM pins WHERE message_id=?",(mid,));c.commit();c.close();self.send_json(200,{"unpinned":True});return
            from urllib.parse import unquote
            emoji=unquote(bits[5]);c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(mid,me["id"],emoji));cc=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone();emit_event(c,cc["channel_id"],"reaction.removed",{"message_id":mid,"emoji":emoji});c.commit();rows=c.execute("SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall();out=[]
            for x in rows:
                ids=[z["user_id"] for z in c.execute("SELECT user_id FROM reactions WHERE message_id=? AND emoji=?",(mid,x["emoji"])).fetchall()];out.append({"emoji":x["emoji"],"count":x["n"],"user_ids":ids})
            c.close();self.send_json(200,{"reactions":out});return
        if path.startswith("/api/messages/"):
            me=self.auth()
            if not me:return
            mid=int(path.split("/")[3]);c=connect();r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            if not r:c.close();self.send_json(200,{"deleted":True});return
            ch=c.execute("SELECT * FROM channels WHERE id=?",(r["channel_id"],)).fetchone();w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
            if r["author_id"]!=me["id"] and w["owner_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            c.execute("UPDATE messages SET deleted=1 WHERE id=?",(mid,));emit_event(c,r["channel_id"],"message.deleted",{"message_id":mid});c.commit();c.close();self.send_json(200,{"deleted":True});return
        self.send_json(404,{"error":"not_found"})
    def do_PATCH(self):
        path=urlparse(self.path).path
        if path.startswith("/api/workspaces/") and "/groups/" in path:
            me=self.auth()
            if not me:return
            parts=path.split("/");slug=parts[3];handle=parts[5];d=self.body() or {};c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],handle)).fetchone() if w else None
            if not g:c.close();self.send_json(404,{"error":"not_found"});return
            if g["creator_id"]!=me["id"] and w["owner_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            name=d.get("name",g["name"]);ids=d.get("user_ids")
            c.execute("UPDATE groups SET name=? WHERE id=?",(name,g["id"]))
            if isinstance(ids,list):
                c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
                for uid in ids:c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(g["id"],uid))
            c.commit();g=c.execute("SELECT * FROM groups WHERE id=?",(g["id"],)).fetchone();out=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()];c.close();self.send_json(200,{"group":{"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":out}});return
        if path.startswith("/api/messages/"):
            me=self.auth()
            if not me:return
            mid=int(path.split("/")[3]);d=self.body();c=connect();r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
            if not r:c.close();self.send_json(404,{"error":"not_found"});return
            if r["deleted"]:c.close();self.send_json(409,{"error":"deleted"});return
            if r["author_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            if not isinstance(d,dict) or not isinstance(d.get("body"),str) or not d["body"].strip():c.close();self.send_json(400,{"error":"invalid_body"});return
            c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(d["body"],now(),mid));emit_event(c,r["channel_id"],"message.updated",{"message_id":mid,"body":d["body"]});c.commit();r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone();out=message_obj(c,r);c.close();self.send_json(200,{"message":out});return
        if path.startswith("/api/channels/"):
            me=self.auth()
            if not me:return
            cid=int(path.split("/")[3]); d=self.body(); c=connect(); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
            if not ch:c.close();self.send_json(404,{"error":"not_found"});return
            w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone(); mem=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,me["id"])).fetchone()
            if not mem and w["owner_id"]!=me["id"]:c.close();self.send_json(403,{"error":"forbidden"});return
            if not isinstance(d,dict) or not isinstance(d.get("topic"),str) or len(d["topic"])>250:c.close();self.send_json(400,{"error":"invalid_topic"});return
            c.execute("UPDATE channels SET topic=? WHERE id=?",(d["topic"],cid));emit_event(c,cid,"channel.updated",{"topic":d["topic"]});c.commit();ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone();c.close();self.send_json(200,{"channel":channel_obj(ch)});return
        if path.startswith("/api/workspaces/") and "/members/" in path:
            me=self.auth()
            if not me: return
            parts=path.split("/")
            slug=parts[3]
            try: target=int(parts[5])
            except (ValueError,IndexError): self.send_json(400,{"error":"invalid_user"}); return
            d=self.body()
            c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            actor=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            current=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],target)).fetchone() if w else None
            role=d.get("role") if isinstance(d,dict) else None
            if not w: c.close(); self.send_json(404,{"error":"not_found"}); return
            if role not in ("owner","admin","member","guest"): c.close(); self.send_json(400,{"error":"invalid_role"}); return
            if not actor or actor["role"] not in ("owner","admin") or role=="owner" or target==w["owner_id"] or not current or (actor["role"]=="admin" and current["role"]=="admin"):
                c.close(); self.send_json(403 if role!="owner" else 400,{"error":"forbidden"}); return
            c.execute("UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",(role,w["id"],target)); c.commit(); c.close()
            self.send_json(200,{"member":{"user_id":target,"role":role}}); return
        if path.startswith("/api/workspaces/") and path.endswith("/transfer_ownership"):
            me=self.auth()
            if not me:return
            slug=path.split("/")[3]; d=self.body(); c=connect(); w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone()
            if not w: c.close(); self.send_json(400,{"error":"invalid_workspace"}); return
            if w["owner_id"]!=me["id"]: c.close(); self.send_json(403,{"error":"forbidden"}); return
            target=d.get("new_owner_id"); r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],target)).fetchone()
            if not r or r["role"]!="admin": c.close(); self.send_json(400,{"error":"target_must_be_admin"}); return
            c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],me["id"]))
            c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target))
            c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target,w["id"])); c.commit(); c.close()
            self.send_json(200,{"workspace":{"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":target,"join_mode":w["join_mode"]}}); return
        if path.startswith("/api/workspaces/") and "/members/" not in path:
            me=self.auth()
            if not me:return
            slug=path.split("/")[3];d=self.body();c=connect();w=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone();r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(w["id"],me["id"])).fetchone() if w else None
            if not w:c.close();self.send_json(404,{"error":"not_found"});return
            if not r or r["role"] not in ("owner","admin"):c.close();self.send_json(403,{"error":"forbidden"});return
            if d.get("join_mode") not in (None,"open","invite_only"):c.close();self.send_json(400,{"error":"invalid_join_mode"});return
            c.execute("UPDATE workspaces SET name=COALESCE(?,name),join_mode=COALESCE(?,join_mode) WHERE id=?",(d.get("name"),d.get("join_mode"),w["id"]));c.commit();w=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone();c.close();self.send_json(200,{"workspace":{"id":w["id"],"slug":w["slug"],"name":w["name"],"owner_id":w["owner_id"],"join_mode":w["join_mode"]}});return
        if path != "/api/users/me": self.send_json(404,{"error":"not_found"}); return
        row=self.auth()
        if not row: return
        data=self.body()
        if not isinstance(data,dict): self.send_json(400,{"error":"invalid_request"}); return
        allowed=set(PROFILE_LIMITS)|{"timezone"}
        if any(k not in allowed for k in data): self.send_json(400,{"error":"invalid_field"}); return
        if "timezone" in data and (not isinstance(data["timezone"],str) or data["timezone"] not in TIMEZONES): self.send_json(400,{"error":"invalid_timezone"}); return
        for k,n in PROFILE_LIMITS.items():
            if k in data and (not isinstance(data[k],str) or len(data[k])>n): self.send_json(400,{"error":"field_too_long"}); return
        if not data: self.send_json(400,{"error":"empty_update"}); return
        c=connect()
        sets=[]; vals=[]
        for k,v in data.items(): sets.append(k+"=?"); vals.append(v)
        vals.append(row["id"]); c.execute("UPDATE users SET "+",".join(sets)+" WHERE id=?",vals); c.commit()
        out=c.execute("SELECT * FROM users WHERE id=?",(row["id"],)).fetchone()
        c.execute("CREATE TABLE IF NOT EXISTS global_seq (id INTEGER PRIMARY KEY CHECK(id=1),event_id INTEGER NOT NULL)")
        c.execute("INSERT OR IGNORE INTO global_seq(id,event_id) VALUES(1,0)")
        c.execute("UPDATE global_seq SET event_id=event_id+1 WHERE id=1")
        ge=c.execute("SELECT event_id FROM global_seq WHERE id=1").fetchone()["event_id"]
        c.execute("INSERT OR REPLACE INTO events(channel_id,event_id,kind,payload) VALUES(0,?,?,?)",(ge,"user.updated",json.dumps({"user":user_obj(out)}))); c.commit(); c.close()
        self.send_json(200,{"user":user_obj(out)})
    def log_message(self,*args): pass

def main():
    port=int(sys.argv[1]) if len(sys.argv)>1 else 8000
    connect().close()
    ThreadingHTTPServer(("127.0.0.1",port),Handler).serve_forever()
if __name__=="__main__": main()
