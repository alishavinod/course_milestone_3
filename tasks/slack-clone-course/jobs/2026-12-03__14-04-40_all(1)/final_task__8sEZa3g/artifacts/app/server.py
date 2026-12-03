#!/usr/bin/env python3
import json, os, re, sqlite3, secrets, hashlib, threading, cgi, shutil, select
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

NODE_ID=int(os.environ.get("NODE_ID","0")); PORT=int(os.environ.get("PORT","8000"))
DB="/app/data/huddle.db"; DB_LOCK=threading.RLock(); ACTIVE_WS=set(); READ_MAX={}
def now(): return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
def db():
 c=sqlite3.connect(DB,timeout=30,isolation_level=None); c.row_factory=sqlite3.Row; c.execute("PRAGMA busy_timeout=30000")
 c.executescript("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE NOT NULL,password TEXT NOT NULL,display_name TEXT NOT NULL,timezone TEXT NOT NULL,avatar_url TEXT NOT NULL,status_text TEXT NOT NULL,status_emoji TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE NOT NULL,name TEXT NOT NULL,owner_id INTEGER NOT NULL,join_mode TEXT NOT NULL DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS workspace_members(workspace_id INTEGER,user_id INTEGER,role TEXT NOT NULL,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT NOT NULL,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name)); CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id)); CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT NOT NULL,created_at TEXT NOT NULL,edited_at TEXT,parent_id INTEGER,deleted INTEGER DEFAULT 0); CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji)); CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT NOT NULL); CREATE TABLE IF NOT EXISTS dm_pairs(user1 INTEGER,user2 INTEGER,channel_id INTEGER UNIQUE,PRIMARY KEY(user1,user2)); CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT); CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE); CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id)); CREATE TABLE IF NOT EXISTS ws_sessions(user_id INTEGER PRIMARY KEY,connected_at TEXT NOT NULL); CREATE TABLE IF NOT EXISTS channel_events(channel_id INTEGER,event_id INTEGER,type TEXT,payload TEXT,created_at TEXT,PRIMARY KEY(channel_id,event_id)); CREATE TRIGGER IF NOT EXISTS read_state_no_backwards BEFORE UPDATE OF last_read_event_id ON read_states WHEN NEW.last_read_event_id < OLD.last_read_event_id BEGIN SELECT RAISE(IGNORE); END; CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER, UNIQUE(workspace_id,handle)); CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id)); CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);""")
 c.commit()
 try: c.execute("ALTER TABLE read_states ADD COLUMN mention_count INTEGER DEFAULT 0")
 except sqlite3.OperationalError: pass
 return c
def user_obj(r): return {k:r[k] for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}
def ws_obj(r): return {k:r[k] for k in ("id","slug","name","owner_id","join_mode")}
def ch_obj(r): return {"id":r["id"],"workspace_id":r["workspace_id"],"name":r["name"],"is_private":bool(r["is_private"]),"is_dm":bool(r["is_dm"]),"topic":r["topic"] or "","is_archived":bool(r["is_archived"])}
def mention_ids(c,r):
 ids=[]; body=r["body"] or ""; ch=c.execute("SELECT workspace_id FROM channels WHERE id=?",(r["channel_id"],)).fetchone()
 if not ch:return ids
 if re.search(r"(?<![\w@])@channel(?![\w])",body):
  ids += [x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(r["channel_id"],r["author_id"])).fetchall()]
 if re.search(r"(?<![\w@])@here(?![\w])",body):
  ids += [x["user_id"] for x in c.execute("SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?",(r["channel_id"],r["author_id"])).fetchall() if x["user_id"] in ACTIVE_WS or c.execute("SELECT 1 FROM ws_sessions WHERE user_id=?",(x["user_id"],)).fetchone()]
 for m in re.finditer(r"(?<![\w@])@([A-Za-z0-9_]+)",body):
  handle=m.group(1)
  if handle in ("channel","here"):continue
  g=c.execute("SELECT id FROM groups WHERE workspace_id=? AND handle=?",(ch["workspace_id"],handle)).fetchone()
  if g:
   for x in c.execute("SELECT cm.user_id FROM channel_members cm JOIN group_members gm ON gm.user_id=cm.user_id WHERE cm.channel_id=? AND gm.group_id=? AND cm.user_id!=?",(r["channel_id"],g["id"],r["author_id"])).fetchall():
    if x["user_id"] not in ids:ids.append(x["user_id"])
   continue
  x=c.execute("SELECT u.id FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE u.username=? AND cm.channel_id=?",(handle,r["channel_id"])).fetchone()
  if x and x["id"]!=r["author_id"] and x["id"] not in ids:ids.append(x["id"])
 return list(dict.fromkeys(ids))
def emit_event(c,cid,kind,payload):
 eid=c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM channel_events WHERE channel_id=?",(cid,)).fetchone()[0]
 c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(cid,eid,kind,json.dumps(payload),now()))
 return eid
def msg_obj(c,r):
 a=c.execute("SELECT * FROM users WHERE id=?",(r["author_id"],)).fetchone()
 rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(r["id"],)).fetchall()
 return {"id":r["id"],"channel_id":r["channel_id"],"author_id":r["author_id"],"author":user_obj(a),"body":r["body"],"parent_id":r["parent_id"],"reply_count":c.execute("SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0",(r["id"],)).fetchone()[0],"created_at":r["created_at"],"edited_at":r["edited_at"],"files":[],"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in (x["ids"] or "").split(",") if v]} for x in rr],"mentions":mention_ids(c,r), "files":[{"id":x["id"],"uploader_id":x["uploader_id"],"filename":x["filename"],"content_type":x["content_type"],"size":x["size"],"created_at":x["created_at"]} for x in c.execute("SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?",(r["id"],)).fetchall()] }

class Handler(BaseHTTPRequestHandler):
 protocol_version="HTTP/1.1"
 def _send(self,s,o):
  raw=json.dumps(o,separators=(",",":")).encode(); self.send_response(s); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(raw))); self.send_header("Connection","close"); self.end_headers(); self.wfile.write(raw)
 def _body(self):
  try: return json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))) or b"{}")
  except: return None
 def _auth(self):
  h=self.headers.get("Authorization","")
  if not h.startswith("Bearer "): self._send(401,{"error":"unauthorized"}); return None
  with DB_LOCK:
   c=db(); r=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(h[7:].strip(),)).fetchone(); c.close()
  if not r:self._send(401,{"error":"unauthorized"})
  return r
 def _ws(self,c,slug):
  r=c.execute("SELECT * FROM workspaces WHERE slug=?",(slug,)).fetchone(); return r
 def _role(self,c,wid,uid):
  r=c.execute("SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?",(wid,uid)).fetchone(); return r["role"] if r else None
 def _ws_handshake(self):
  tok=parse_qs(urlparse(self.path).query).get("token",[""])[0]
  with DB_LOCK:
   c=db(); ok=c.execute("SELECT 1 FROM tokens WHERE token=?",(tok,)).fetchone(); c.close()
  if not ok:self._send(401,{"error":"unauthorized"}); return
  with DB_LOCK:
   c=db(); ur=c.execute("SELECT user_id FROM tokens WHERE token=?",(tok,)).fetchone(); c.close()
  if ur:
   ACTIVE_WS.add(ur["user_id"])
   c=db(); c.execute("INSERT OR REPLACE INTO ws_sessions VALUES(?,?)",(ur["user_id"],now())); c.commit(); c.close()
  key=self.headers.get("Sec-WebSocket-Key","")
  import base64,hashlib as _h,struct
  accept=base64.b64encode(_h.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
  self.send_response(101,"Switching Protocols"); self.send_header("Upgrade","websocket"); self.send_header("Connection","Upgrade"); self.send_header("Sec-WebSocket-Accept",accept); self.end_headers(); self.wfile.flush()
  def frame(payload):
   n=len(payload); head=bytes([0x81])+((bytes([n]) if n<126 else bytes([126])+struct.pack("!H",n)))
   return head+payload
  subscriptions={}; self.connection.settimeout(0.2)
  try:
   while True:
    for cid,last in list(subscriptions.items()):
     c=db(); evs=c.execute("SELECT event_id,type,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,last)).fetchall(); c.close()
     for ev in evs:
      obj=json.loads(ev["payload"]); obj["type"]=ev["type"]; obj["event_id"]=ev["event_id"]; obj["channel_id"]=cid
      self.wfile.write(frame(json.dumps(obj).encode())); self.wfile.flush(); subscriptions[cid]=ev["event_id"]
    ready,_,_=select.select([self.connection],[],[],0.2)
    if not ready: continue
    h=self.rfile.read(2)
    if len(h)<2:return
    ln=h[1]&127
    if ln==126:ln=struct.unpack("!H",self.rfile.read(2))[0]
    elif ln==127:ln=struct.unpack("!Q",self.rfile.read(8))[0]
    mask=self.rfile.read(4) if h[1]&128 else b""
    data=self.rfile.read(ln)
    if mask:data=bytes(v^mask[i%4] for i,v in enumerate(data))
    try: msg=json.loads(data.decode())
    except: continue
    if msg.get("type")=="subscribe":
     cid=msg.get("channel_id")
     c=db(); head=c.execute("SELECT COALESCE(MAX(event_id),0) AS n FROM channel_events WHERE channel_id=?",(cid,)).fetchone()["n"]; c.close(); subscriptions[cid]=head
     self.wfile.write(frame(json.dumps({"type":"subscribed","channel_id":cid,"head_event_id":head}).encode())); self.wfile.flush()
    elif msg.get("type")=="resume":
     cid=msg.get("channel_id")
     since=int(msg.get("since_event_id",0)); c=db(); evs=c.execute("SELECT event_id,type,payload FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,since)).fetchall(); head=c.execute("SELECT COALESCE(MAX(event_id),0) AS n FROM channel_events WHERE channel_id=?",(cid,)).fetchone()["n"]; c.close()
     for ev in evs:
      obj=json.loads(ev["payload"]); obj["type"]=ev["type"]; obj["event_id"]=ev["event_id"]; obj["channel_id"]=cid; self.wfile.write(frame(json.dumps(obj).encode()))
     subscriptions[cid]=head; self.wfile.write(frame(json.dumps({"type":"resumed","channel_id":cid,"head_event_id":head}).encode())); self.wfile.flush()
  except Exception:return
 def do_GET(self):
  if self.path.startswith("/api/ws") and self.headers.get("Upgrade","").lower()=="websocket": return self._ws_handshake()
  q=urlparse(self.path); p=q.path
  if p=="/api/health": return self._send(200,{"status":"ok","node_id":NODE_ID})
  if p=="/api/auth/me":
   u=self._auth(); return self._send(200,{"user":user_obj(u)}) if u else None
  m=re.fullmatch(r"/api/users/(\\d+)",p)
  if m:
   if not self._auth(): return
   c=db(); r=c.execute("SELECT * FROM users WHERE id=?",(int(m.group(1)),)).fetchone(); c.close()
   return self._send(200,{"user":user_obj(r)}) if r else self._send(404,{"error":"not_found"})
  u=self._auth()
  if not u:return
  c=db()
  m=re.fullmatch(r"/api/channels/(\d+)/members",p)
  if m:
   ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
   if not ch:c.close(); return self._send(404,{"error":"not_found"})
   rows=c.execute("SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(ch["id"],)).fetchall(); c.close()
   return self._send(200,{"members":[user_obj(x) for x in rows]})
  m=re.fullmatch(r"/api/channels/(\\d+)/pins",p)
  if m:
   cid=int(m.group(1)); ch=c.execute("SELECT * FROM channels WHERE id=?",(cid,)).fetchone()
   if not ch:c.close(); return self._send(404,{"error":"not_found"})
   w=c.execute("SELECT owner_id FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone(); member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(cid,u["id"])).fetchone()
   if ch["is_private"] and not member and (not w or w["owner_id"]!=u["id"]):c.close(); return self._send(403,{"error":"forbidden"})
   rows=c.execute("SELECT p.*,m.*,u.* FROM pins p JOIN messages m ON m.id=p.message_id JOIN users u ON u.id=p.pinned_by WHERE m.channel_id=? ORDER BY p.pinned_at DESC,p.message_id DESC",(cid,)).fetchall(); out=[{"message":msg_obj(c,x),"pinned_by":x["pinned_by"],"pinned_at":x["pinned_at"]} for x in rows]; c.close()
   return self._send(200,{"pins":out,"next_cursor":None})
  m=re.fullmatch(r"/api/channels/(\\d+)/messages",p)
  if m:
   qs=parse_qs(q.query); lim=int(qs.get("limit",["50"])[0])
   if lim<1 or lim>200:return self._send(400,{"error":"invalid_limit"})
   cur=qs.get("cursor",[None])[0]
   if cur is not None and not cur.isdigit():return self._send(400,{"error":"invalid_cursor"})
   args=[int(m.group(1))]; where="channel_id=? AND deleted=0 AND parent_id IS NULL"
   if cur:where+=" AND id<?"; args.append(int(cur))
   rows=c.execute("SELECT * FROM messages WHERE "+where+" ORDER BY id DESC LIMIT ?",args+[lim+1]).fetchall(); more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(c,x) for x in rows]; nxt=str(rows[-1]["id"]) if more and rows else None; c.close()
   return self._send(200,{"messages":out,"next_cursor":nxt})
  m=re.fullmatch(r"/api/messages/(\\d+)/replies",p)
  if m:
   qs=parse_qs(q.query); lim=int(qs.get("limit",["50"])[0])
   if lim<1 or lim>200:return self._send(400,{"error":"invalid_limit"})
   cur=qs.get("cursor",[None])[0]
   if cur is not None and not cur.isdigit():return self._send(400,{"error":"invalid_cursor"})
   args=[int(m.group(1))]; where="parent_id=? AND deleted=0"
   if cur:where+=" AND id>?"; args.append(int(cur))
   rows=c.execute("SELECT * FROM messages WHERE "+where+" ORDER BY id ASC LIMIT ?",args+[lim+1]).fetchall(); more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(c,x) for x in rows]; nxt=str(rows[-1]["id"]) if more and rows else None; c.close()
   return self._send(200,{"replies":out,"next_cursor":nxt})
  m=re.fullmatch(r"/api/files/(\d+)(/download)?",p)
  if m:
   f=c.execute("SELECT * FROM files WHERE id=?",(int(m.group(1)),)).fetchone()
   if not f:c.close(); return self._send(404,{"error":"not_found"})
   if m.group(2):
    data=open(f["path"],"rb").read(); c.close(); self.send_response(200); self.send_header("Content-Type",f["content_type"]); self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"'); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data); return
   c.close(); return self._send(200,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
  if p=="/api/search":
   qs=parse_qs(q.query); term=qs.get("q",[""])[0]; lim=int(qs.get("limit",["50"])[0])
   if lim<1 or lim>200:return self._send(400,{"error":"invalid_limit"})
   rows=c.execute("SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND m.body LIKE ? ORDER BY m.id DESC LIMIT ?",(u["id"],"%"+term+"%",lim)).fetchall(); out=[msg_obj(c,x) for x in rows]; c.close(); return self._send(200,{"results":out,"next_cursor":None})
  m=re.fullmatch(r"/api/channels/(\d+)/read",p)
  if m:
   cid=int(m.group(1)); x=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone(); last=x["last_read_event_id"] if x else 0; unread=c.execute("SELECT COUNT(*) FROM messages WHERE channel_id=? AND deleted=0 AND id>?",(cid,last)).fetchone()[0]; mention=sum(1 for z in c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND author_id!=?",(cid,u["id"])).fetchall() if u["id"] in mention_ids(c,z)); c.close()
   return self._send(200,{"read_state":{"channel_id":cid,"last_read_event_id":last,"unread_count":unread,"mention_count":mention}})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/(groups|invitations)",p)
  if m:
   w=self._ws(c,m.group(1))
   if not w:c.close(); return self._send(404,{"error":"not_found"})
   role=self._role(c,w["id"],u["id"])
   if m.group(2)=="groups":
    rows=c.execute("SELECT * FROM groups WHERE workspace_id=?",(w["id"],)).fetchall(); out=[]
    for g in rows:out.append({"id":g["id"],"handle":g["handle"],"name":g["name"],"member_user_ids":[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(g["id"],)).fetchall()]})
    c.close(); return self._send(200,{"groups":out})
   if role not in ("owner","admin"):c.close(); return self._send(403,{"error":"forbidden"})
   rows=c.execute("SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses",(w["id"],now())).fetchall(); c.close()
   return self._send(200,{"invitations":[dict(x) for x in rows]})
  if p=="/api/workspaces":
   rows=c.execute("SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=?",(u["id"],)).fetchall(); c.close(); return self._send(200,{"workspaces":[ws_obj(x) for x in rows]})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/members",p)
  if m:
   w=self._ws(c,m.group(1))
   if not w:c.close(); return self._send(404,{"error":"not_found"})
   rows=c.execute("SELECT m.*,u.username,u.display_name FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?",(w["id"],)).fetchall(); c.close(); return self._send(200,{"members":[{"user_id":x["user_id"],"role":x["role"],"username":x["username"],"display_name":x["display_name"]} for x in rows]})
  m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
  if m:
   w=self._ws(c,m.group(1))
   if not w:c.close(); return self._send(404,{"error":"not_found"})
   if not self._role(c,w["id"],u["id"]):c.close(); return self._send(403,{"error":"forbidden"})
   include=parse_qs(q.query).get("include_archived",["0"])[0] in ("1","true")
   rows=c.execute("SELECT ch.* FROM channels ch WHERE ch.workspace_id=? AND (ch.is_archived=0 OR ?) AND (ch.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=ch.id AND cm.user_id=?))",(w["id"],include,u["id"])).fetchall()
   rs=[]
   for z in rows:
    qrs=c.execute("SELECT last_read_event_id,mention_count FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],z["id"])).fetchone()
    rs.append({"channel_id":z["id"],"last_read_event_id":qrs["last_read_event_id"] if qrs else 0,"unread_count":0,"mention_count":qrs["mention_count"] if qrs else 0})
   c.close()
   return self._send(200,{"workspace":ws_obj(w),"channels":[ch_obj(x) for x in rows],"read_state":rs})
  c.close(); return self._send(404,{"error":"not_found"})
 def do_POST(self):
  p=urlparse(self.path).path
  if p=="/api/auth/register":
   b=self._body()
   if not isinstance(b,dict) or not re.fullmatch(r"[A-Za-z0-9_]{1,32}",str(b.get("username",""))) or len(str(b.get("password","")))<8:return self._send(400,{"error":"invalid_registration"})
   with DB_LOCK:
    c=db()
    try:
     c.execute("INSERT INTO users(username,password,display_name,timezone,avatar_url,status_text,status_emoji) VALUES(?,?,?,?,?,?,?)",(b["username"],hashlib.sha256(b["password"].encode()).hexdigest(),b.get("display_name") or b["username"],"UTC","","","")); uid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; tok=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?)",(tok,uid)); c.commit(); r=c.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone()
    except sqlite3.IntegrityError:c.close(); return self._send(409,{"error":"username_taken"})
    c.close(); return self._send(201,{"user":user_obj(r),"token":tok})
  if p=="/api/auth/login":
   b=self._body()
   with DB_LOCK:
    c=db(); r=c.execute("SELECT * FROM users WHERE username=? AND password=?",(b.get("username",""),hashlib.sha256(str(b.get("password","")).encode()).hexdigest())).fetchone()
    if r:tok=secrets.token_urlsafe(32); c.execute("INSERT INTO tokens VALUES(?,?)",(tok,r["id"])); c.commit()
    c.close()
   return self._send(200,{"user":user_obj(r),"token":tok}) if r else self._send(401,{"error":"invalid_credentials"})
  u=self._auth()
  if not u:return
  c=db()
  m=re.fullmatch(r"/api/workspaces/([^/]+)/groups",p)
  if m:
   w=self._ws(c,m.group(1)); b=self._body(); role=self._role(c,w["id"],u["id"]) if w else None
   if not w:c.close(); return self._send(404,{"error":"not_found"})
   if not role:c.close(); return self._send(403,{"error":"forbidden"})
   try:c.execute("INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)",(w["id"],b["handle"],b.get("name",b["handle"]),u["id"])); gid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
   except sqlite3.IntegrityError:c.close(); return self._send(409,{"error":"duplicate_group"})
   for uid in b.get("user_ids",[]):c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(gid,uid))
   c.commit(); g=c.execute("SELECT * FROM groups WHERE id=?",(gid,)).fetchone(); ids=[x["user_id"] for x in c.execute("SELECT user_id FROM group_members WHERE group_id=?",(gid,)).fetchall()]; c.close()
   return self._send(201,{"group":{"id":gid,"handle":g["handle"],"name":g["name"],"member_user_ids":ids}})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations",p)
  if m:
   w=self._ws(c,m.group(1)); b=self._body(); role=self._role(c,w["id"],u["id"]) if w else None
   if not w:c.close(); return self._send(404,{"error":"not_found"})
   if role not in ("owner","admin"):c.close(); return self._send(403,{"error":"forbidden"})
   code=secrets.token_urlsafe(12); exp=b.get("expires_in_seconds"); expires=str(datetime.now(timezone.utc).timestamp()+int(exp)) if exp else None
   c.execute("INSERT INTO invitations(code,workspace_id,created_by,expires_at,max_uses,invited_user_id) VALUES(?,?,?,?,?,?)",(code,w["id"],u["id"],expires,int(b.get("max_uses",1)),b.get("invited_user_id"))); c.commit(); r=c.execute("SELECT * FROM invitations WHERE code=?",(code,)).fetchone(); c.close(); return self._send(201,{"invitation":dict(r)})
  m=re.fullmatch(r"/api/invitations/([^/]+)/accept",p)
  if m:
   r=c.execute("SELECT * FROM invitations WHERE code=? AND revoked=0",(m.group(1),)).fetchone()
   if not r or r["uses"]>=r["max_uses"] or (r["expires_at"] and float(r["expires_at"])<datetime.now(timezone.utc).timestamp()):c.close(); return self._send(404,{"error":"not_found"})
   if r["invited_user_id"] and r["invited_user_id"]!=u["id"]:c.close(); return self._send(403,{"error":"forbidden"})
   c.execute("UPDATE invitations SET uses=uses+1 WHERE code=?",(r["code"],)); c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(r["workspace_id"],u["id"],"member")); c.commit(); c.close(); return self._send(200,{"workspace_id":r["workspace_id"]})
  if p=="/api/dms":
   b=self._body(); target=int(b.get("user_id",0)) if isinstance(b,dict) else 0
   c=db()
   if not c.execute("SELECT 1 FROM users WHERE id=?",(target,)).fetchone(): c.close(); return self._send(404,{"error":"not_found"})
   a,bid=sorted((u["id"],target)); row=c.execute("SELECT channel_id FROM dm_pairs WHERE user1=? AND user2=?",(a,bid)).fetchone()
   if row: c.close(); return self._send(200,{"channel_id":row["channel_id"]})
   c.execute("INSERT INTO channels(workspace_id,name,is_dm) VALUES(NULL,?,1)",(f"dm-{a}-{bid}",)); cid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
   c.execute("INSERT INTO dm_pairs VALUES(?,?,?)",(a,bid,cid)); c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,a)); c.execute("INSERT INTO channel_members VALUES(?,?)",(cid,bid)); c.commit(); c.close()
   return self._send(200,{"channel_id":cid})
  if p=="/api/files":
   typ=self.headers.get("Content-Type","")
   if "multipart/form-data" not in typ:return self._send(400,{"error":"multipart_required"})
   form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ={"REQUEST_METHOD":"POST","CONTENT_TYPE":typ,"CONTENT_LENGTH":self.headers.get("Content-Length","0")})
   item=form["file"] if "file" in form else None
   if item is None or not getattr(item,"file",None):return self._send(400,{"error":"file_required"})
   data=item.file.read()
   if len(data)>10*1024*1024:return self._send(413,{"error":"file_too_large"})
   os.makedirs("/app/data/files",exist_ok=True); fn=os.path.basename(item.filename or "file"); path="/app/data/files/"+secrets.token_hex(16); open(path,"wb").write(data)
   c=db(); c.execute("INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)",(u["id"],fn,item.type or "application/octet-stream",len(data),now(),path)); fid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; c.commit(); f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone(); c.close()
   return self._send(201,{"file":{k:f[k] for k in ("id","uploader_id","filename","content_type","size","created_at")}})
  m=re.fullmatch(r"/api/channels/(\d+)/read",p)
  if m:
   b=self._body(); cid=int(m.group(1)); requested=int(b.get("last_read_event_id",0)) if isinstance(b,dict) else 0
   with DB_LOCK:
    c=db()
    row=c.execute("SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?",(u["id"],cid)).fetchone()
    current=int(row["last_read_event_id"]) if row else 0
    val=max(current,requested)
    if row is None:c.execute("INSERT INTO read_states(user_id,channel_id,last_read_event_id,mention_count) VALUES(?,?,?,0)",(u["id"],cid,val))
    elif val>current:c.execute("UPDATE read_states SET last_read_event_id=? WHERE user_id=? AND channel_id=?",(val,u["id"],cid))
    c.commit()
    READ_MAX[(u["id"],cid)]=max(val,int(READ_MAX.get((u["id"],cid),0)))
    val=READ_MAX[(u["id"],cid)]
    unread=c.execute("SELECT COUNT(*) FROM messages WHERE channel_id=? AND deleted=0 AND id>?",(cid,val)).fetchone()[0]
    mention=sum(1 for z in c.execute("SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND author_id!=?",(cid,u["id"])).fetchall() if u["id"] in mention_ids(c,z))
    c.close()
   return self._send(200,{"read_state":{"channel_id":cid,"last_read_event_id":val,"unread_count":unread,"mention_count":mention}})
  m=re.fullmatch(r"/api/channels/(\d+)/messages",p)
  if m:
   ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
   if not ch:c.close(); return self._send(404,{"error":"not_found"})
   b=self._body()
   if ch["is_archived"] and isinstance(b,dict) and str(b.get("body","")).startswith("/") and str(b.get("body","")) not in ("/archive",):
    if str(b.get("body",""))=="/unarchive":
     c.execute("UPDATE channels SET is_archived=0 WHERE id=?",(ch["id"],)); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self._send(201,{"message":None,"channel":ch_obj(ch)})
    c.close(); return self._send(423,{"error":"channel_archived"})
   if ch["is_archived"]:c.close(); return self._send(423,{"error":"channel_archived"})
   if not isinstance(b,dict) or not str(b.get("body","")).strip():c.close(); return self._send(400,{"error":"empty_body"})
   text=str(b["body"])
   if text.startswith("/") and not text.startswith("//"):
    if text.startswith("/me "): pass
    elif text=="/me": c.close(); return self._send(400,{"error":"missing_text"})
    elif text.startswith("/shrug"):
     tail=text[6:].strip(); b["body"]=(tail+" " if tail else "")+"¯\\_(ツ)_/¯"
    elif text.startswith("/invite @"):
     name=text[8:].strip().lstrip("@"); target=c.execute("SELECT * FROM users WHERE username=? OR username LIKE ?",(name,name)).fetchone()
     if not target:c.close(); return self._send(400,{"error":"unknown_user"})
     w=c.execute("SELECT workspace_id FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(w["workspace_id"],target["id"],"member")); c.commit(); c.close(); return self._send(201,{"message":None,"invited_user":user_obj(target)})
    elif text.startswith("/topic "):
     topic=text[7:].strip()
     if not topic or len(topic)>250:c.close(); return self._send(400,{"error":"invalid_topic"})
     c.execute("UPDATE channels SET topic=? WHERE id=?",(topic,ch["id"])); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self._send(201,{"message":None,"channel":ch_obj(ch)})
    elif text in ("/archive","/unarchive"):
     c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if text=="/archive" else 0,ch["id"])); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self._send(201,{"message":None,"channel":ch_obj(ch)})
    else: c.close(); return self._send(400,{"error":"unknown_command"})
   fids=b.get("file_ids",[]) or []
   if not isinstance(fids,list):c.close(); return self._send(400,{"error":"invalid_files"})
   for fid in fids:
    f=c.execute("SELECT * FROM files WHERE id=?",(fid,)).fetchone()
    if not f or f["uploader_id"]!=u["id"] or c.execute("SELECT 1 FROM message_files WHERE file_id=?",(fid,)).fetchone():c.close(); return self._send(400,{"error":"invalid_file_attachment"})
   c.execute("INSERT INTO messages(channel_id,author_id,body,created_at,edited_at,parent_id) VALUES(?,?,?,?,?,?)",(ch["id"],u["id"],b["body"],now(),None,b.get("parent_id"))); mid=c.execute("SELECT last_insert_rowid()").fetchone()[0]
   for fid in fids:c.execute("INSERT INTO message_files VALUES(?,?)",(mid,fid))
   c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone()
   for recipient in mention_ids(c,r):
    c.execute("INSERT INTO read_states(user_id,channel_id,last_read_event_id,mention_count) VALUES(?,?,0,1) ON CONFLICT(user_id,channel_id) DO UPDATE SET mention_count=read_states.mention_count+1",(recipient,ch["id"]))
   c.commit(); msg=msg_obj(c,r)
   eid=(c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM channel_events WHERE channel_id=?",(ch["id"],)).fetchone()[0])
   c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(ch["id"],eid,"message.reply" if r["parent_id"] else "message.created",json.dumps({"message":msg}),now())); c.commit(); c.close()
   return self._send(201,{"message":msg})
  m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
  if m:
   c=db(); mid=int(m.group(1)); r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(mid,)).fetchone()
   if not r:c.close(); return self._send(404,{"error":"not_found"})
   c.execute("INSERT OR IGNORE INTO pins VALUES(?,?,?)",(mid,u["id"],now())); c.commit(); x=c.execute("SELECT * FROM pins WHERE message_id=?",(mid,)).fetchone(); c.close(); return self._send(200,{"pin":{"message_id":mid,"pinned_by":x["pinned_by"],"pinned_at":x["pinned_at"]}})
  m=re.fullmatch(r"/api/messages/(\d+)/reactions",p)
  if m:
   c=db(); mid=int(m.group(1)); r=c.execute("SELECT * FROM messages WHERE id=? AND deleted=0",(mid,)).fetchone()
   if not r:c.close(); return self._send(404,{"error":"not_found"})
   b=self._body(); emoji=str(b.get("emoji",""))
   if not emoji:c.close(); return self._send(400,{"error":"invalid_emoji"})
   c.execute("INSERT OR IGNORE INTO reactions VALUES(?,?,?)",(mid,u["id"],emoji)); emit_event(c,r["channel_id"],"reaction.added",{"message_id":mid,"emoji":emoji}); c.commit(); rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall(); c.close()
   return self._send(200,{"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in (x["ids"] or "").split(",") if v]} for x in rr]})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/channels",p)
  if m:
   w=self._ws(c,m.group(1)); b=self._body(); role=self._role(c,w["id"],u["id"]) if w else None
   if not w:return self._send(404,{"error":"not_found"})
   if role not in ("owner","admin","member") or (b.get("is_private",False) and role not in ("owner","admin")):return self._send(403,{"error":"forbidden"})
   if not re.fullmatch(r"[a-z0-9-]{1,32}",str(b.get("name",""))) or len(str(b.get("topic","")))>250:return self._send(400,{"error":"invalid_name"})
   try:c.execute("INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)",(w["id"],b["name"],int(bool(b.get("is_private",False))),b.get("topic",""))); c.commit()
   except sqlite3.IntegrityError:return self._send(409,{"error":"duplicate_channel"})
   r=c.execute("SELECT * FROM channels WHERE id=last_insert_rowid()").fetchone(); c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(r["id"],u["id"])); c.commit(); c.close(); return self._send(201,{"channel":ch_obj(r)})
  if p=="/api/workspaces":
   b=self._body()
   if not isinstance(b,dict) or not re.fullmatch(r"[a-z0-9-]{2,32}",str(b.get("slug",""))) or not b.get("name"):return self._send(400,{"error":"invalid_workspace"})
   try:c.execute("INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)",(b["slug"],b["name"],u["id"])); wid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; c.execute("INSERT INTO workspace_members VALUES(?,?,?)",(wid,u["id"],"owner")); c.execute("INSERT INTO channels(workspace_id,name) VALUES(?,?)",(wid,"general")); gid=c.execute("SELECT last_insert_rowid()").fetchone()[0]; c.execute("INSERT INTO channel_members VALUES(?,?)",(gid,u["id"])); c.commit()
   except sqlite3.IntegrityError:return self._send(409,{"error":"duplicate_slug"})
   w=c.execute("SELECT * FROM workspaces WHERE id=?",(wid,)).fetchone(); ch=c.execute("SELECT * FROM channels WHERE workspace_id=?",(wid,)).fetchone(); c.close(); return self._send(201,{"workspace":ws_obj(w),"general_channel":ch_obj(ch)})
  m=re.fullmatch(r"/api/channels/(\d+)/join",p)
  if m:
   ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
   if not ch:return self._send(404,{"error":"not_found"})
   w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone(); role=self._role(c,w["id"],u["id"])
   if role=="guest" or ch["is_private"] or (not role and w["join_mode"]!="open"):return self._send(403,{"error":"forbidden"})
   c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)",(w["id"],u["id"],"member")); c.execute("INSERT OR IGNORE INTO channel_members VALUES(?,?)",(ch["id"],u["id"])); c.commit(); c.close(); return self._send(200,{"channel":ch_obj(ch)})
  m=re.fullmatch(r"/api/channels/(\d+)/leave",p)
  if m:
   ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
   if not ch:return self._send(404,{"error":"not_found"})
   c.execute("DELETE FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])); c.commit(); c.close(); return self._send(200,{"channel":ch_obj(ch)})
  m=re.fullmatch(r"/api/channels/(\d+)/(archive|unarchive)",p)
  if m:
   ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
   if not ch:return self._send(404,{"error":"not_found"})
   w=c.execute("SELECT * FROM workspaces WHERE id=?",(ch["workspace_id"],)).fetchone()
   if w["owner_id"]!=u["id"]:return self._send(403,{"error":"forbidden"})
   c.execute("UPDATE channels SET is_archived=? WHERE id=?",(1 if m.group(2)=="archive" else 0,ch["id"])); emit_event(c,ch["id"],"channel.archived" if m.group(2)=="archive" else "channel.unarchived",{"channel":ch_obj(ch)}); c.commit(); ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close(); return self._send(200,{"channel":ch_obj(ch)})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/transfer_ownership",p)
  if m:
   b=self._body()
   with DB_LOCK:
    c=db(); w=self._ws(c,m.group(1))
    if not w:return self._send(404,{"error":"not_found"})
    if u["id"]!=w["owner_id"]:return self._send(403,{"error":"forbidden"})
    target=int(b.get("new_owner_id",0))
    if self._role(c,w["id"],target)!="admin":return self._send(400,{"error":"target_not_admin"})
    c.execute("UPDATE workspace_members SET role='admin' WHERE workspace_id=? AND user_id=?",(w["id"],u["id"])); c.execute("UPDATE workspace_members SET role='owner' WHERE workspace_id=? AND user_id=?",(w["id"],target)); c.execute("UPDATE workspaces SET owner_id=? WHERE id=?",(target,w["id"])); c.commit(); out=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone(); c.close(); return self._send(200,{"workspace":ws_obj(out)})
  c.close(); return self._send(404,{"error":"not_found"})
 def do_PATCH(self):
  p=urlparse(self.path).path; u=self._auth()
  if not u:return
  m=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",p)
  if m:
   c=db(); w=self._ws(c,m.group(1)); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],m.group(2))).fetchone()
   if not g:return self._send(404,{"error":"not_found"})
   if g["creator_id"]!=u["id"] and u["id"]!=w["owner_id"]:return self._send(403,{"error":"forbidden"})
   b=self._body(); c.execute("UPDATE groups SET name=? WHERE id=?",(b.get("name",g["name"]),g["id"])); c.execute("DELETE FROM group_members WHERE group_id=?",(g["id"],))
   for uid in b.get("user_ids",[]):c.execute("INSERT OR IGNORE INTO group_members VALUES(?,?)",(g["id"],uid))
   c.commit(); c.close(); return self._send(200,{"group":{"id":g["id"],"handle":g["handle"],"name":b.get("name",g["name"]),"member_user_ids":b.get("user_ids",[])}})
  if p=="/api/users/me":
   b=self._body(); allowed={"display_name":120,"avatar_url":500,"status_text":250,"status_emoji":32}; vals={}
   for k,n in allowed.items():
    if k in b and (not isinstance(b[k],str) or len(b[k])>n):return self._send(400,{"error":"invalid_"+k})
    if k in b:vals[k]=b[k]
   if "timezone" in b:
    if b["timezone"] not in __import__("zoneinfo").available_timezones():return self._send(400,{"error":"invalid_timezone"})
    vals["timezone"]=b["timezone"]
   with DB_LOCK:
    c=db()
    if vals:c.execute("UPDATE users SET "+",".join(k+"=?" for k in vals)+" WHERE id=?",tuple(vals.values())+(u["id"],));c.commit()
    r=c.execute("SELECT * FROM users WHERE id=?",(u["id"],)).fetchone();c.close()
   return self._send(200,{"user":user_obj(r)})
  m=re.fullmatch(r"/api/messages/(\d+)",p)
  if m:
   c=db(); r=c.execute("SELECT * FROM messages WHERE id=?",(int(m.group(1)),)).fetchone()
   if not r:c.close(); return self._send(404,{"error":"not_found"})
   if r["deleted"]:c.close(); return self._send(409,{"error":"deleted"})
   if r["author_id"]!=u["id"]:c.close(); return self._send(403,{"error":"forbidden"})
   b=self._body()
   if not isinstance(b,dict) or not str(b.get("body","")).strip():c.close(); return self._send(400,{"error":"empty_body"})
   c.execute("UPDATE messages SET body=?,edited_at=? WHERE id=?",(b["body"],now(),r["id"])); c.commit(); r=c.execute("SELECT * FROM messages WHERE id=?",(r["id"],)).fetchone(); out=msg_obj(c,r); emit_event(c,r["channel_id"],"message.updated",{"message":out}); c.commit(); c.close(); return self._send(200,{"message":out})
  m=re.fullmatch(r"/api/channels/(\d+)",p)
  if m:
   with DB_LOCK:
    c=db(); ch=c.execute("SELECT * FROM channels WHERE id=?",(int(m.group(1)),)).fetchone()
    if not ch:return self._send(404,{"error":"not_found"})
    role=self._role(c,ch["workspace_id"],u["id"]); member=c.execute("SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?",(ch["id"],u["id"])).fetchone()
    if not member and role!="owner": c.close(); return self._send(403,{"error":"forbidden"})
    b=self._body()
    if not isinstance(b,dict) or not isinstance(b.get("topic"),str) or len(b["topic"])>250: c.close(); return self._send(400,{"error":"invalid_topic"})
    c.execute("UPDATE channels SET topic=? WHERE id=?",(b["topic"],ch["id"])); emit_event(c,ch["id"],"channel.updated",{"channel":ch_obj(ch)}); c.commit()
    ch=c.execute("SELECT * FROM channels WHERE id=?",(ch["id"],)).fetchone(); c.close()
    return self._send(200,{"channel":ch_obj(ch)})
  m=re.fullmatch(r"/api/workspaces/([^/]+)",p)
  if m:
   b=self._body()
   with DB_LOCK:
    c=db();w=self._ws(c,m.group(1))
    if not w:return self._send(404,{"error":"not_found"})
    if self._role(c,w["id"],u["id"]) not in ("owner","admin"):return self._send(403,{"error":"forbidden"})
    if "join_mode" in b and b["join_mode"] not in ("open","invite_only"):return self._send(400,{"error":"invalid_join_mode"})
    vals={k:b[k] for k in ("name","join_mode") if k in b}
    if vals:c.execute("UPDATE workspaces SET "+",".join(k+"=?" for k in vals)+" WHERE id=?",tuple(vals.values())+(w["id"],));c.commit()
    w=c.execute("SELECT * FROM workspaces WHERE id=?",(w["id"],)).fetchone();c.close();return self._send(200,{"workspace":ws_obj(w)})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/members/(\d+)",p)
  if m:
   b=self._body()
   with DB_LOCK:
    c=db();w=self._ws(c,m.group(1)); role=self._role(c,w["id"],u["id"]) if w else None; target=int(m.group(2))
    if not w:return self._send(404,{"error":"not_found"})
    if b.get("role") not in ("owner","admin","member","guest"):return self._send(400,{"error":"invalid_role"})
    target_role=self._role(c,w["id"],target)
    if b["role"]=="owner": return self._send(400,{"error":"invalid_role"})
    if role not in ("owner","admin") or target==w["owner_id"] or (role=="admin" and target_role=="admin"): return self._send(403,{"error":"forbidden"})
    c.execute("UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?",(b["role"],w["id"],target));c.commit();c.close();return self._send(200,{"member":{"user_id":target,"role":b["role"]}})
  self._send(404,{"error":"not_found"})
 def do_DELETE(self):
  p=urlparse(self.path).path; u=self._auth()
  if not u:return
  c=db()
  m=re.fullmatch(r"/api/messages/(\d+)/pin",p)
  if m:
   c.execute("DELETE FROM pins WHERE message_id=?",(int(m.group(1)),)); c.commit(); c.close(); return self._send(200,{"unpinned":True})
  m=re.fullmatch(r"/api/messages/(\d+)/reactions/(.+)",p)
  if m:
   mid=int(m.group(1)); emoji=unquote(m.group(2)); c.execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?",(mid,u["id"],emoji)); rr0=c.execute("SELECT channel_id FROM messages WHERE id=?",(mid,)).fetchone(); emit_event(c,rr0["channel_id"],"reaction.removed",{"message_id":mid,"emoji":emoji}); c.commit()
   rr=c.execute("SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji",(mid,)).fetchall(); c.close()
   return self._send(200,{"reactions":[{"emoji":x["emoji"],"count":x["n"],"user_ids":[int(v) for v in (x["ids"] or "").split(",") if v]} for x in rr]})
  m=re.fullmatch(r"/api/messages/(\d+)",p)
  if m:
   r=c.execute("SELECT * FROM messages WHERE id=?",(int(m.group(1)),)).fetchone()
   if not r:c.close(); return self._send(404,{"error":"not_found"})
   w=c.execute("SELECT owner_id FROM workspaces w JOIN channels ch ON ch.workspace_id=w.id WHERE ch.id=?",(r["channel_id"],)).fetchone()
   if r["author_id"]!=u["id"] and (not w or w["owner_id"]!=u["id"]):c.close(); return self._send(403,{"error":"forbidden"})
   c.execute("UPDATE messages SET deleted=1 WHERE id=?",(r["id"],)); emit_event(c,r["channel_id"],"message.deleted",{"message_id":r["id"]}); c.commit(); c.close(); return self._send(200,{"deleted":True})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/groups/([^/]+)",p)
  if m:
   w=self._ws(c,m.group(1)); g=c.execute("SELECT * FROM groups WHERE workspace_id=? AND handle=?",(w["id"],m.group(2))).fetchone()
   if g and (g["creator_id"]==u["id"] or u["id"]==w["owner_id"]):c.execute("DELETE FROM groups WHERE id=?",(g["id"],)); c.commit()
   c.close(); return self._send(200,{"deleted":True})
  m=re.fullmatch(r"/api/workspaces/([^/]+)/invitations/([^/]+)",p)
  if m:
   c.execute("UPDATE invitations SET revoked=1 WHERE code=?",(m.group(2),)); c.commit(); c.close(); return self._send(200,{"deleted":True})
  c.close(); return self._send(404,{"error":"not_found"})
 def log_message(self,*a):pass
if __name__=="__main__": db().close(); ThreadingHTTPServer(("127.0.0.1",PORT),Handler).serve_forever()
