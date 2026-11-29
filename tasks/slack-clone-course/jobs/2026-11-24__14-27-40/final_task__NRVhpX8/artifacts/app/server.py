#!/usr/bin/env python3
import os,sys,json,re,sqlite3,hashlib,secrets,base64,struct, socket, threading, time, mimetypes
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
from datetime import datetime,timezone
DB='/app/data/huddle.sqlite'
PORT=int(os.environ.get('PORT','8000')); NODE=PORT-8000
os.makedirs('/app/data',exist_ok=True)
lock=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,timeout=15,check_same_thread=False); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=15000'); c.execute('PRAGMA journal_mode=WAL')
 c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
 CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
 CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
 CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,user_id INTEGER,pinned_at TEXT);
 CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
 CREATE TABLE IF NOT EXISTS seq(channel_id INTEGER PRIMARY KEY,event_id INTEGER);
 '''); return c
def user(r):
 return {k:r[k] for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def ws(r): return {k:r[k] for k in ['id','slug','name','owner_id','join_mode']}
def chan(r): return {k:(bool(r[k]) if k in ('is_private','is_dm','is_archived') else r[k]) for k in ['id','workspace_id','name','is_private','is_dm','topic','is_archived']}
def auth(h):
 t=h.headers.get('Authorization','').replace('Bearer ',''); c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t,)).fetchone(); c.close(); return r
def body(h):
 n=int(h.headers.get('Content-Length','0')); return json.loads(h.rfile.read(n) or b'{}')
def send(h,status,obj,ctype='application/json'):
 b=obj if isinstance(obj,bytes) else json.dumps(obj).encode(); h.send_response(status); h.send_header('Content-Type',ctype); h.send_header('Content-Length',str(len(b))); h.end_headers(); h.wfile.write(b)
def msg(c,r):
 a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
 reacts=[]
 for x in c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)):
  reacts.append({'emoji':x['emoji'],'count':x['n'],'user_ids':[int(z) for z in x['ids'].split(',')]})
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':reacts,'mentions':[],'event_id':r['event_id']}
subs={}; sublock=threading.RLock()
def broadcast(ch,event):
 with sublock:
  for s in list(subs.get(ch,set())):
   try: ws_send(s,event)
   except Exception: subs.get(ch,set()).discard(s)
def ws_frame(o):
 b=json.dumps(o,separators=(',',':')).encode(); n=len(b)
 if n<126: return b'\x81'+bytes([n])+b
 if n<65536: return b'\x81\x7e'+struct.pack('!H',n)+b
 return b'\x81\x7f'+struct.pack('!Q',n)+b
def ws_send(s,o): s.sendall(ws_frame(o))
def ws_handshake(sock,key):
 accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
 sock.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+accept+'\r\n\r\n').encode())
def ws_recv(s):
 h=s.recv(2)
 if not h:return None
 ln=h[1]&127
 if ln==126: ln=struct.unpack('!H',s.recv(2))[0]
 elif ln==127: ln=struct.unpack('!Q',s.recv(8))[0]
 mask=s.recv(4); b=bytearray()
 while len(b)<ln:
  q=s.recv(ln-len(b))
  if not q:return None
  b.extend(q)
 for i in range(ln): b[i]^=mask[i%4]
 return json.loads(b)
def websocket(sock, token):
 c=db(); u=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()
 if not u: sock.sendall(b'HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n'); return
 key=None
 # request headers were parsed by BaseHTTPRequestHandler and passed separately
def serve_ws(h):
 token=parse_qs(urlparse(h.path).query).get('token',[''])[0].replace('Bearer ','')
 c=db(); ur=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()
 if not ur:
  h.send_response(401); h.end_headers(); return
 key=h.headers.get('Sec-WebSocket-Key')
 if not key: return
 ws_handshake(h.connection,key)
 h.connection.settimeout(.25); channels={}; last={}
 try:
  while True:
   try:
    x=ws_recv(h.connection)
    if x:
     typ=x.get('type'); ch=int(x.get('channel_id',0))
     if typ in ('subscribe','resume'):
      channels[ch]=True
      with sublock: subs.setdefault(ch,set()).add(h.connection)
      c=db(); head=c.execute('SELECT COALESCE((SELECT event_id FROM seq WHERE channel_id=?),0)',(ch,)).fetchone()[0]
      since=int(x.get('since_event_id',0)) if typ=='resume' else head; last[ch]=since
      ws_send(h.connection,{'type':'resumed' if typ=='resume' else 'subscribed','channel_id':ch,'head_event_id':head})
   except socket.timeout: pass
   c=db()
   for ch in list(channels):
    n=last.get(ch,0)
    rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND event_id>? ORDER BY event_id',(ch,n)).fetchall()
    for r in rows:
     e={'type':'message.reply' if r['parent_id'] else 'message.created','event_id':r['event_id'],'channel_id':ch,'message':msg(c,r)}
     ws_send(h.connection,e); last[ch]=r['event_id']
 except Exception: pass
 finally:
  with sublock:
   for ch in list(channels): subs.get(ch,set()).discard(h.connection)
  try:h.connection.close()
  except:pass
class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def do_GET(self):
  p=urlparse(self.path); path=p.path
  if path=='/api/ws' and self.headers.get('Upgrade','').lower()=='websocket': return serve_ws(self)
  if path=='/api/health': return send(self,200,{'status':'ok','node_id':NODE})
  if path=='/': return send(self,200,HTML,'text/html')
  u=auth(self)
  if path=='/api/auth/me': return send(self,200,{'user':user(u)} if u else {'error':'unauthorized'}) if u else send(self,401,{'error':'unauthorized'})
  if not u:return send(self,401,{'error':'unauthorized'})
  c=db()
  if path=='/api/dms':
   d=body(self); other=int(d.get('user_id',0))
   if not c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone(): return send(self,404,{})
   a,b=sorted((u['id'],other)); name='dm-'+str(a)+'-'+str(b)
   ch=c.execute('SELECT c.id FROM channels c WHERE c.name=? AND c.is_dm=1',(name,)).fetchone()
   if ch: return send(self,200,{'channel_id':ch['id']})
   c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(name,name,u['id']))
   wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(wid,name))
   cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,b)); c.commit()
   return send(self,200,{'channel_id':cid})
  if path=='/api/workspaces':
   return send(self,200,{'workspaces':[ws(x) for x in c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],))]})
  m=re.match(r'/api/workspaces/([^/]+)$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return send(self,404,{})
   cs=[chan(x) for x in c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],parse_qs(p.query).get('include_archived',['0'])[0] in ('1','true')))]
   return send(self,200,{'workspace':ws(w),'channels':cs,'read_state':[]})
  m=re.match(r'/api/messages/(\d+)/reactions$',path)
  if m:
   d=body(self); emoji=d.get('emoji','')
   if not emoji:return send(self,400,{'error':'emoji'})
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not r:return send(self,404,{})
   c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(r['id'],u['id'],emoji));c.commit()
   return send(self,200,{'reactions':msg(c,r)['reactions']})
  m=re.match(r'/api/channels/(\d+)/messages$',path)
  if m:
   rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL ORDER BY id DESC LIMIT 200',(m.group(1),)); return send(self,200,{'messages':[msg(c,x) for x in rows],'next_cursor':None})
  m=re.match(r'/api/messages/(\d+)/replies$',path)
  if m:
   rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id',(m.group(1),)); return send(self,200,{'replies':[msg(c,x) for x in rows],'next_cursor':None})
  if path.startswith('/api/users/'):
   r=c.execute('SELECT * FROM users WHERE id=?',(path.rsplit('/',1)[1],)).fetchone(); return send(self,200,{'user':user(r)} if r else {},200 if r else 404)
  m=re.match(r'/api/channels/(\d+)/members$',path)
  if m:
   rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(m.group(1),))
   return send(self,200,{'members':[user(x) for x in rows]})
  if path=='/api/search':
   q=parse_qs(p.query).get('q',[''])[0].lower()
   rows=c.execute("SELECT * FROM messages WHERE deleted=0 AND lower(body) LIKE ? ORDER BY id DESC LIMIT 200",('%'+q+'%',))
   return send(self,200,{'results':[msg(c,x) for x in rows],'next_cursor':None})
  c.close(); return send(self,404,{})
 def do_PATCH(self):
  p=urlparse(self.path); u=auth(self)
  if not u:return send(self,401,{'error':'unauthorized'})
  c=db(); d=body(self)
  if p.path=='/api/users/me':
   allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
   vals={k:v for k,v in d.items() if k in allowed}
   if any(not isinstance(v,str) or len(v)>250 for v in vals.values()): return send(self,400,{'error':'invalid profile'})
   if vals:
    sets=','.join(k+'=?' for k in vals)
    c.execute('UPDATE users SET '+sets+' WHERE id=?',tuple(vals.values())+(u['id'],)); c.commit()
   return send(self,200,{'user':user(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
  m=re.match(r'/api/messages/(\d+)$',p.path)
  if m:
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not r:return send(self,404,{})
   if r['author_id']!=u['id']:return send(self,403,{'error':'forbidden'})
   if r['deleted']:return send(self,409,{'error':'deleted'})
   if not d.get('body','').strip():return send(self,400,{'error':'empty'})
   c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(d['body'],now(),r['id'])); c.commit()
   r=c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone()
   return send(self,200,{'message':msg(c,r)})
  m=re.match(r'/api/channels/(\d+)$',p.path)
  if m and 'topic' in d:
   r=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not r:return send(self,404,{})
   if len(d['topic'])>250:return send(self,400,{'error':'topic'})
   c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],r['id']));c.commit()
   return send(self,200,{'channel':chan(c.execute('SELECT * FROM channels WHERE id=?',(r['id'],)).fetchone())})
  return send(self,404,{})
 def do_DELETE(self):
  p=urlparse(self.path);u=auth(self)
  if not u:return send(self,401,{'error':'unauthorized'})
  c=db()
  m=re.match(r'/api/messages/(\d+)$',p.path)
  if m:
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not r:return send(self,200,{'deleted':True})
   if r['author_id']!=u['id']:return send(self,403,{'error':'forbidden'})
   c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],));c.commit();return send(self,200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)/reactions/([^/]+)$',p.path)
  if m:
   c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],m.group(2)));c.commit()
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   return send(self,200,{'reactions':msg(c,r)['reactions']} if r else {'reactions':[]})
  return send(self,404,{})
 def do_POST(self):
  p=urlparse(self.path); path=p.path
  if path=='/api/auth/register':
   d=body(self); un=d.get('username',''); pw=d.get('password','')
   if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return send(self,400,{'error':'invalid'})
   c=db()
   try:
    c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),d.get('display_name') or un)); c.commit()
   except sqlite3.IntegrityError:return send(self,409,{'error':'duplicate'})
   r=c.execute('SELECT * FROM users WHERE username=?',(un,)).fetchone(); t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id'])); c.commit(); return send(self,201,{'user':user(r),'token':t})
  if path=='/api/auth/login':
   d=body(self); c=db(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),hashlib.sha256(d.get('password','').encode()).hexdigest())).fetchone()
   if not r:return send(self,401,{'error':'invalid'})
   t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id'])); c.commit(); return send(self,200,{'user':user(r),'token':t})
  u=auth(self)
  if not u:return send(self,401,{'error':'unauthorized'})
  c=db()
  if path=='/api/dms':
   d=body(self); other=int(d.get('user_id',0))
   if not c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone(): return send(self,404,{})
   a,b=sorted((u['id'],other)); name='dm-'+str(a)+'-'+str(b)
   ch=c.execute('SELECT c.id FROM channels c WHERE c.name=? AND c.is_dm=1',(name,)).fetchone()
   if ch: return send(self,200,{'channel_id':ch['id']})
   c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(name,name,u['id']))
   wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(wid,name))
   cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,b)); c.commit()
   return send(self,200,{'channel_id':cid})
  if path=='/api/workspaces':
   d=body(self); 
   try:c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(d['slug'],d['name'],u['id'])); wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); return send(self,201,{'workspace':ws(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':chan(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except Exception as e:return send(self,400,{'error':str(e)})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); d=body(self)
   if not w:return send(self,404,{})
   try:c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d['name'],int(d.get('is_private',False)),d.get('topic',''))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); return send(self,201,{'channel':chan(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except:return send(self,409,{'error':'duplicate'})
  m=re.match(r'/api/channels/(\d+)/join$',path)
  if m:
   try:c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(m.group(1),u['id'])); c.commit(); return send(self,200,{'joined':True})
   except:return send(self,404,{})
  m=re.match(r'/api/channels/(\d+)/messages$',path)
  if m:
   d=body(self); b=d.get('body','')
   if not b.strip():return send(self,400,{'error':'empty'})
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return send(self,404,{})
   c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],b,d.get('parent_id'),now())); mid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO seq(channel_id,event_id) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET event_id=event_id+1',(ch['id'],)); eid=c.execute('SELECT event_id FROM seq WHERE channel_id=?',(ch['id'],)).fetchone()[0]; c.execute('UPDATE messages SET event_id=? WHERE id=?',(eid,mid)); c.commit(); r=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone(); event={'type':'message.reply' if d.get('parent_id') else 'message.created','event_id':eid,'channel_id':ch['id'],'message':msg(c,r)}; broadcast(ch['id'],event); return send(self,201,{'message':msg(c,r)})
  return send(self,404,{})
HTML=b'<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>body{margin:0;font:14px Arial}button{padding:9px;color:#fff;border:0;border-radius:4px}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.app{display:flex;height:100vh}.side{width:240px;background:#3f0e40;color:#fff;padding:18px}.main{flex:1;padding:22px}.entry{padding:8px}.msg{padding:12px;border-bottom:1px solid #ddd}.modal{display:none}</style></head><body>\n<div id="auth-modal"><form id="auth-form" data-testid="auth-form"><h1>Huddle</h1><div id="auth-error"></div><input name="username" placeholder="Username" required><input name="password" type="password" placeholder="Password" required><button id="auth-submit" data-testid="auth-submit" data-button-role="primary" class="primary">Login / Sign up</button><button type="button" id="auth-toggle" data-testid="auth-toggle">Switch mode</button></form></div>\n<div id="shell" class="app" style="display:none"><aside class="side"><h2 id="workspace-header" data-testid="workspace-header">Huddle</h2><div id="current-user" data-testid="current-user"></div><button id="new-channel-btn" data-testid="new-channel-btn" data-button-role="secondary" class="secondary">New channel</button><div id="channel-list" data-testid="channel-list"></div><div id="dms-list" data-testid="dms-list"></div><button id="logout-btn" data-testid="logout-btn" data-button-role="danger" class="danger">Logout</button></aside><main class="main"><header><h2 id="channel-title" data-testid="channel-title">Select a channel</h2><span id="channel-topic" data-testid="channel-topic"></span><button id="workspace-settings-btn" data-testid="workspace-settings-btn" data-button-role="secondary" class="secondary">Workspace settings</button><button id="channel-settings-btn" data-testid="channel-settings-btn" data-button-role="secondary" class="secondary">Channel settings</button></header><div id="message-list" data-testid="message-list"></div><div id="empty-state">No messages yet. Start the conversation.</div><form id="composer"><input id="message-input" data-testid="message-input" name="body"><button id="send-btn" data-testid="send-btn" data-button-role="primary" class="primary">Send</button></form><section id="thread-panel" data-testid="thread-panel" style="display:none"><button id="close-thread" data-testid="close-thread" data-button-role="secondary" class="secondary">Close</button><div id="thread-messages"></div><form><input id="thread-input" data-testid="thread-input"><button id="thread-send" data-testid="thread-send" data-button-role="primary" class="primary">Reply</button></form></section></main></div>\n<div id="create-channel-modal" class="modal"><form id="create-channel-form" data-testid="create-channel-form"><input name="name"><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary" class="primary">Create</button><button id="create-channel-cancel" data-testid="create-channel-cancel" data-button-role="secondary" class="secondary">Cancel</button></form></div>\n<div id="channel-settings-modal" class="modal"><h3 id="channel-settings-title" data-testid="channel-settings-title">Channel settings</h3><input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary" class="primary">Save</button><button id="channel-settings-close" data-testid="channel-settings-close" data-button-role="secondary" class="secondary">Close</button><div id="channel-members-list" data-testid="channel-members-list"></div><button id="archive-channel-btn" data-testid="archive-channel-btn" data-button-role="danger" class="danger">Archive</button><button id="unarchive-channel-btn" data-testid="unarchive-channel-btn" data-button-role="secondary" class="secondary">Unarchive</button></div>\n<div id="workspace-settings-modal" class="modal"><button id="workspace-settings-close" data-testid="workspace-settings-close" data-button-role="secondary" class="secondary">Close</button><input id="workspace-name-input" data-testid="workspace-name-input"><select id="workspace-join-mode" data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary" class="primary">Save</button><div id="settings-tab-members" data-testid="settings-tab-members">Members</div><div id="settings-tab-invitations" data-testid="settings-tab-invitations">Invitations</div><div id="settings-tab-general" data-testid="settings-tab-general">General</div><div id="settings-pane-members" data-testid="settings-pane-members"></div><div id="settings-pane-invitations" data-testid="settings-pane-invitations"></div><div id="settings-pane-general" data-testid="settings-pane-general"></div><button id="create-invitation-btn" data-testid="create-invitation-btn" data-button-role="secondary" class="secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button id="create-invitation-submit" data-testid="create-invitation-submit" data-button-role="primary" class="primary">Create invitation</button></form><div id="invitations-list" data-testid="invitations-list"></div></div>\n<script>\nconst $=x=>document.getElementById(x),api=async(p,o={})=>{o.headers={...(o.headers||{}),Authorization:\'Bearer \'+localStorage[\'huddle.token\'],\'Content-Type\':\'application/json\'};let r=await fetch(\'/api\'+p,o);return r.json()};let ch,work;\nasync function load(){let me=(await api(\'/auth/me\')).user,z=(await api(\'/workspaces\')).workspaces; if(!z.length)return;work=z[0];$(\'workspace-header\').textContent=work.name;$(\'current-user\').textContent=me.username;let d=await api(\'/workspaces/\'+work.slug);$(\'channel-list\').innerHTML=d.channels.map(x=>\'<div class=entry data-testid=channel-entry data-channel-id=\'+x.id+\' data-channel-name=\'+x.name+\'># \'+x.name+\'</div>\').join(\'\');document.querySelectorAll(\'[data-channel-id]\').forEach(x=>x.onclick=()=>select(x.dataset.channelId,x.dataset.channelName));if(d.channels[0])select(d.channels[0].id,d.channels[0].name);$(\'auth-modal\').style.display=\'none\';$(\'shell\').style.display=\'flex\'}\nasync function select(id,name){ch=id;$(\'channel-title\').textContent=\'# \'+name;let d=await api(\'/channels/\'+id+\'/messages\');$(\'message-list\').innerHTML=d.messages.reverse().map(m=>\'<article class=msg data-testid=message><b>\'+m.author.display_name+\'</b><div data-testid=message-body>\'+m.body+\'</div><button data-testid=open-thread-btn onclick="$(\\\\\'#thread-panel\\\\\').style.display=\\\\\'block\\\\\'">Replies (\'+m.reply_count+\')</button><button data-testid=reaction-button>\xf0\x9f\x98\x80</button></article>\').join(\'\');$(\'empty-state\').style.display=d.messages.length?\'none\':\'block\'}\n$(\'auth-form\').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let r=await fetch(\'/api/auth/login\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify(d)});if(r.status==401)r=await fetch(\'/api/auth/register\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify(d)});let x=await r.json();if(x.token){localStorage[\'huddle.token\']=x.token;load()}else $(\'auth-error\').textContent=x.error||\'Invalid input\'};$(\'logout-btn\').onclick=()=>{localStorage.removeItem(\'huddle.token\');location.reload()};$(\'composer\').onsubmit=async e=>{e.preventDefault();let b=$(\'message-input\').value;if(!b.trim())return;await api(\'/channels/\'+ch+\'/messages\',{method:\'POST\',body:JSON.stringify({body:b})});$(\'message-input\').value=\'\';let x=document.querySelector(\'[data-channel-id="\'+ch+\'"]\');select(ch,x.dataset.channelName)};$(\'close-thread\').onclick=()=>$(\'thread-panel\').style.display=\'none\';if(localStorage[\'huddle.token\'])load();\n</script></body></html>\n'
if __name__=='__main__':
 if PORT==6667: pass
 else: ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
