#!/usr/bin/env python3
import os,sys,socket,json,sqlite3,secrets,hashlib,re,datetime,base64,hashlib,struct,cgi,io,mimetypes,threading,time

from urllib.parse import unquote
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
DB='/app/data/huddle.db'; os.makedirs('/app/data',exist_ok=True)
NODE=int(sys.argv[1]) if len(sys.argv)>1 else 0
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row
 c.execute('PRAGMA busy_timeout=30000'); c.execute('PRAGMA journal_mode=WAL')
 try: c.execute("ALTER TABLE channels ADD COLUMN is_dm INTEGER DEFAULT 0")
 except sqlite3.OperationalError: pass
 c.execute('CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT)')
 c.execute('CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji))')
 c.execute('CREATE TABLE IF NOT EXISTS dms(user1 INTEGER,user2 INTEGER,channel_id INTEGER,PRIMARY KEY(user1,user2))')
 c.execute('CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB)')
 c.execute('CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id))')
 c.execute('CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id))')
 c.execute('CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle))')
 c.execute('CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id))')
 c.execute('CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0)')
 try:
  c.execute("ALTER TABLE users ADD COLUMN timezone TEXT DEFAULT 'UTC'")
 except sqlite3.OperationalError: pass
 for col in ('avatar_url','status_text','status_emoji'):
  try: c.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT DEFAULT ''")
  except sqlite3.OperationalError: pass
 return c
def init():
 c=db()
 c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,created TEXT);
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT);
 CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
 CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created TEXT,edited TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
 CREATE TABLE IF NOT EXISTS seq(channel_id INTEGER PRIMARY KEY,n INTEGER)''')
 c.commit(); c.close()
init()
def message_obj(c,r):
 d=dict(r); d['created_at']=d.pop('created',None); d['edited_at']=d.pop('edited',None)
 d['author']=dict(c.execute('SELECT id,username,display_name FROM users WHERE id=?',(r['author_id'],)).fetchone())
 d['parent_id']=r['parent_id']; d['reply_count']=c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
 d['files']=[dict(x) for x in c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()]; d['reactions']=[]
 for q in c.execute('SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall():
  ids=[x[0] for x in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(r['id'],q['emoji'])).fetchall()]
  d['reactions'].append({'emoji':q['emoji'],'count':q['n'],'user_ids':ids})
 d['mentions']=[]
 text=r['body'] or ''
 ids=[]
 for uname in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',text):
  if uname in ('channel','here'): continue
  z=c.execute('SELECT u.id FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=? AND u.username=?',(r['channel_id'],uname)).fetchone()
  if z and z['id']!=r['author_id'] and z['id'] not in ids: ids.append(z['id'])
 if re.search(r'(?<![A-Za-z0-9_])@channel(?:\b|$)',text) or re.search(r'(?<![A-Za-z0-9_])@here(?:\b|$)',text):
  for z in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(r['channel_id'],r['author_id'])).fetchall():
   if z['user_id'] not in ids: ids.append(z['user_id'])
 d['mentions']=ids
 return d
WS_CLIENTS=[]; WS_LOCK=threading.Lock()
def ws_frame(obj):
 b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
 if n<126:return b'\x81'+bytes([n])+b
 if n<65536:return b'\x81\x7e'+struct.pack('!H',n)+b
 return b'\x81\x7f'+struct.pack('!Q',n)+b
def ws_send(sock,obj):
 try:sock.sendall(ws_frame(obj))
 except Exception: pass
def ws_broadcast(cid,obj):
 with WS_LOCK:
  targets=[x for x in WS_CLIENTS if cid in x[1]]
 for sock,_ in targets: ws_send(sock,obj)
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def send(self,status,obj=None,headers=None):
  b=(json.dumps(obj,separators=(',',':')).encode() if obj is not None else b'')
  self.send_response(status); self.send_header('Content-Type','application/json')
  self.send_header('Content-Length',str(len(b)))
  for k,v in (headers or {}).items(): self.send_header(k,v)
  self.end_headers()
  if b:self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
 def user(self):
  a=self.headers.get('Authorization','')
  if not a.startswith('Bearer '): return None
  c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(a[7:],)).fetchone(); c.close(); return r
 def user_obj(self,r):
  return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':r['timezone'] or 'UTC','avatar_url':r['avatar_url'] or '','status_text':r['status_text'] or '','status_emoji':r['status_emoji'] or ''}
 def do_GET(self):
  p=urlparse(self.path); path=p.path
  if path.startswith('/api/') and any(k in parse_qs(p.query) for k in ('page','offset')):
   return self.send(400,{'error':'offset pagination is unsupported'})
  if path.startswith('/api/') and ('limit' in parse_qs(p.query) or 'cursor' in parse_qs(p.query)):
   qs=parse_qs(p.query); raw=qs.get('limit',['50'])[0]
   try: lim=int(raw)
   except: return self.send(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
   if qs.get('cursor',[''])[0]:return self.send(400,{'error':'invalid cursor'})
  if path=='/api/ws':
   token=parse_qs(p.query).get('token',[''])[0].removeprefix('Bearer ')
   c=db(); ur=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone(); c.close()
   if not ur:return self.send(401,{'error':'unauthorized'})
   key=self.headers.get('Sec-WebSocket-Key')
   if not key:return self.send(400,{'error':'websocket required'})
   import hashlib as _h
   accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
   sock=self.connection; sock.settimeout(0.2); subscribed=set(); sent={}
   with WS_LOCK:WS_CLIENTS.append((sock,subscribed))
   try:
    while True:
     try: h=sock.recv(2)
     except socket.timeout:
      c=db()
      for pcid in list(subscribed):
       rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND event_id>? AND deleted=0 ORDER BY event_id',(pcid,sent.get(pcid,0))).fetchall()
       for rr in rows:
        ws_send(sock,{'type':'message.reply' if rr['parent_id'] else 'message.created','event_id':rr['event_id'],'channel_id':pcid,'message':message_obj(c,rr)}); sent[pcid]=rr['event_id']
      c.close(); continue
     if not h:break
     ln=h[1]&127
     if ln==126:ln=struct.unpack('!H',sock.recv(2))[0]
     elif ln==127:ln=struct.unpack('!Q',sock.recv(8))[0]
     mask=sock.recv(4); data=sock.recv(ln); data=bytes(data[i]^mask[i%4] for i in range(ln)); msg=json.loads(data.decode())
     typ=msg.get('type'); cid=int(msg.get('channel_id',0)); c=db(); head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM messages WHERE channel_id=?',(cid,)).fetchone()['n']
     if typ=='subscribe':
      subscribed.add(cid); sent[cid]=head; ws_send(sock,{'type':'subscribed','channel_id':cid,'head_event_id':head})
     elif typ=='resume':
      since=int(msg.get('since_event_id',0)); subscribed.add(cid); sent[cid]=since; rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND event_id>? AND deleted=0 ORDER BY event_id',(cid,since)).fetchall()
      for r in rows: ws_send(sock,{'type':'message.reply' if r['parent_id'] else 'message.created','event_id':r['event_id'],'channel_id':cid,'message':message_obj(c,r)})
      ws_send(sock,{'type':'resumed','channel_id':cid,'head_event_id':head})
     c.close()
   except Exception:pass
   finally:
    with WS_LOCK:
     WS_CLIENTS[:]=[x for x in WS_CLIENTS if x[0] is not sock]
   return
  if path=='/api/health': return self.send(200,{'status':'ok','node_id':NODE})
  if path=='/':
   try:
    html=open('/app/ui.html','rb').read()
    self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(html)));self.end_headers();self.wfile.write(html)
   except Exception:self.send(500,{'error':'ui unavailable'})
   return
  u=self.user()
  if not u:return self.send(401,{'error':'unauthorized'})
  m=re.match(r'/api/files/(\d+)$',path)
  if m:
   u=self.user()
   if not u:return self.send(401,{'error':'unauthorized'})
   c=db(); f=c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?',(int(m.group(1)),)).fetchone(); c.close()
   return self.send(200,{'file':dict(f)}) if f else self.send(404,{'error':'not found'})
  m=re.match(r'/api/search$',path)
  if m:
   u=self.user()
   if not u:return self.send(401,{'error':'unauthorized'})
   q=parse_qs(p.query).get('q',[''])[0].lower(); c=db()
   rows=c.execute('SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND lower(m.body) LIKE ? ORDER BY m.id DESC LIMIT 200',(u['id'],'%'+q+'%')).fetchall()
   out=[message_obj(c,r) for r in rows];c.close();return self.send(200,{'results':out,'next_cursor':None})
  m=re.match(r'/api/channels/(\d+)/read$',path)
  if m:
   u=self.user()
   if not u:return self.send(401,{'error':'unauthorized'})
   cid=int(m.group(1)); c=db(); r=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone(); last=r['last_read_event_id'] if r else 0
   head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM messages WHERE channel_id=? AND deleted=0',(cid,)).fetchone()['n']; unread=c.execute('SELECT COUNT(*) n FROM messages WHERE channel_id=? AND event_id>? AND deleted=0',(cid,last)).fetchone()['n'];c.close()
   return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':unread,'mention_count':0}})
  u=self.user()
  if path=='/api/auth/me':
   return self.send(200,{'user':self.user_obj(u)}) if u else self.send(401,{'error':'unauthorized'})
  if path.startswith('/api/users/'):
   try: uid=int(path.rsplit('/',1)[1])
   except: return self.send(404,{'error':'not found'})
   c=db(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close()
   return self.send(200,{'user':self.user_obj(r)}) if r else self.send(404,{'error':'not found'})
  if not u:return self.send(401,{'error':'unauthorized'})
  c=db()
  if path=='/api/workspaces':
   rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall()
   c.close(); return self.send(200,{'workspaces':[dict(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/members$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
   rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=? ORDER BY user_id',(w['id'],)).fetchall();c.close()
   return self.send(200,{'members':[dict(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/invitations/([^/]+)$',path)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not mr or mr['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(m.group(2),w['id']));c.commit();c.close();return self.send(200,{'deleted':True})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',path)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2))).fetchone() if w else None
   if not g:c.close();return self.send(200,{'deleted':True})
   mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not mr or (mr['role']!='owner' and g['creator_id']!=u['id']):c.close();return self.send(403,{'error':'forbidden'})
   c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit();c.close();return self.send(200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)$',path)
  if m:
   x=self.body(); c=db(); r=c.execute('SELECT * FROM messages WHERE id=?',(int(m.group(1)),)).fetchone()
   if not r:c.close();return self.send(404,{'error':'not found'})
   if r['deleted']:c.close();return self.send(409,{'error':'deleted'})
   if r['author_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
   if not x.get('body'):c.close();return self.send(400,{'error':'empty message'})
   c.execute('UPDATE messages SET body=?,edited=? WHERE id=?',(x['body'],now(),r['id']));c.commit();r=c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone();out=message_obj(c,r);c.close();return self.send(200,{'message':out})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w or not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
   rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall(); out=[]
   for g in rows: out.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[z[0] for z in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]})
   c.close();return self.send(200,{'groups':out})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not mr or mr['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
   rows=c.execute('SELECT code,workspace_id,created_by,expires_at,max_uses,uses,invited_user_id FROM invitations WHERE workspace_id=? AND revoked=0',(w['id'],)).fetchall();c.close();return self.send(200,{'invitations':[dict(z) for z in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',path)
  if m:
   x=self.body();c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2))).fetchone() if w else None;mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not g:c.close();return self.send(404,{'error':'not found'})
   if not mr or (mr['role']!='owner' and g['creator_id']!=u['id']):c.close();return self.send(403,{'error':'forbidden'})
   c.execute('UPDATE groups SET name=? WHERE id=?',(x.get('name',g['name']),g['id']));c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
   for uid in x.get('user_ids',[]):c.execute('INSERT INTO group_members VALUES(?,?)',(g['id'],uid))
   c.commit();r=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone();out={'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':[z[0] for z in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]};c.close();return self.send(200,{'group':out})
  m=re.match(r'/api/workspaces/([^/]+)$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:c.close();return self.send(404,{'error':'not found'})
   inc=parse_qs(p.query).get('include_archived',['0'])[0] in ('1','true')
   ch=c.execute('SELECT c.* FROM channels c WHERE c.workspace_id=? AND (c.is_archived=0 OR ?)',(w['id'],inc)).fetchall()
   ch=[dict(x) for x in ch if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone()]
   c.close(); return self.send(200,{'workspace':dict(w),'channels':ch,'read_state':{}})
  m=re.match(r'/api/channels/(\d+)/members$',path)
  if m:
   cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.send(404,{'error':'not found'})
   if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
   rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall();c.close()
   return self.send(200,{'members':[self.user_obj(r) for r in rows]})
  m=re.match(r'/api/channels/(\d+)/pins$',path)
  if m:
   cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.send(404,{'error':'not found'})
   if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
   rows=c.execute('SELECT p.message_id,p.pinned_by,p.pinned_at,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall()
   out=[]
   for r in rows:
    pm=message_obj(c,r); pm.pop('message_id',None); pm.pop('pinned_by',None); pm.pop('pinned_at',None); out.append({'message':pm,'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']})
   c.close();return self.send(200,{'pins':out,'next_cursor':None})
  m=re.match(r'/api/messages/(\d+)/replies$',path)
  if m:
   rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC LIMIT 200',(int(m.group(1)),)).fetchall(); out=[message_obj(c,r) for r in rows];c.close();return self.send(200,{'replies':out,'next_cursor':None})
  m=re.match(r'/api/channels/(\d+)/messages',path)
  if m:
   rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 ORDER BY id DESC LIMIT 200',(int(m.group(1)),)).fetchall(); out=[message_obj(c,r) for r in rows];c.close()
   return self.send(200,{'messages':out,'next_cursor':None})
  c.close(); return self.send(404,{'error':'not found'})
 def do_DELETE(self):
  p=urlparse(self.path); path=p.path; u=self.user()
  if not u:return self.send(401,{'error':'unauthorized'})
  m=re.match(r'/api/workspaces/([^/]+)/invitations/([^/]+)$',path)
  if m:
   c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not mr or mr['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(m.group(2),w['id'])); c.commit(); c.close(); return self.send(200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)$',path)
  if m:
   c=db(); r=c.execute('SELECT * FROM messages WHERE id=?',(int(m.group(1)),)).fetchone()
   if not r:c.close();return self.send(404,{'error':'not found'})
   owner=c.execute('SELECT 1 FROM members WHERE workspace_id=(SELECT workspace_id FROM channels WHERE id=?) AND user_id=? AND role=\'owner\'',(r['channel_id'],u['id'])).fetchone()
   if r['author_id']!=u['id'] and not owner:c.close();return self.send(403,{'error':'forbidden'})
   c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],));c.commit();c.close();return self.send(200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)/reactions/([^/]+)$',path)
  if m:
   c=db();c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(int(m.group(1)),u['id'],unquote(m.group(2))));c.commit();rows=c.execute('SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(int(m.group(1)),)).fetchall();out=[{'emoji':q['emoji'],'count':q['n'],'user_ids':[z[0] for z in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(int(m.group(1)),q['emoji'])).fetchall()]} for q in rows];c.close();return self.send(200,{'reactions':out})
  m=re.match(r'/api/messages/(\d+)/pin$',path)
  if m:
   c=db(); c.execute('DELETE FROM pins WHERE message_id=?',(int(m.group(1)),));c.commit();c.close();return self.send(200,{'unpinned':True})
  return self.send(404,{'error':'not found'})
 def do_PATCH(self):
  p=urlparse(self.path); path=p.path; u=self.user()
  if not u:return self.send(401,{'error':'unauthorized'})
  m=re.match(r'/api/messages/(\d+)$',path)
  if m:
   x=self.body(); c=db(); r=c.execute('SELECT * FROM messages WHERE id=?',(int(m.group(1)),)).fetchone()
   if not r:c.close();return self.send(404,{'error':'not found'})
   if r['deleted']:c.close();return self.send(409,{'error':'deleted'})
   if r['author_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
   if not x.get('body'):c.close();return self.send(400,{'error':'empty message'})
   c.execute('UPDATE messages SET body=?,edited=? WHERE id=?',(x['body'],now(),r['id']));c.commit()
   out=message_obj(c,c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone());c.close();return self.send(200,{'message':out})
  m=re.match(r'/api/workspaces/([^/]+)$',path)
  if m:
   x=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])) if w else None
   role=mem.fetchone()['role'] if mem else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if role not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
   if 'join_mode' in x and x['join_mode'] not in ('open','invite_only'):c.close();return self.send(400,{'error':'invalid join_mode'})
   if 'name' in x and (not isinstance(x['name'],str) or not x['name'] or len(x['name'])>100):c.close();return self.send(400,{'error':'invalid name'})
   vals=[]; sets=[]
   for k in ('name','join_mode'):
    if k in x:sets.append(k+'=?');vals.append(x[k])
   if sets:c.execute('UPDATE workspaces SET '+','.join(sets)+' WHERE id=?',vals+[w['id']]);c.commit()
   r=dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone());c.close();return self.send(200,{'workspace':r})
  m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',path)
  if m:
   x=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])) if w else None
   ar=actor.fetchone()['role'] if actor else None; uid=int(m.group(2)); target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone()
   if not w or not target:c.close();return self.send(404,{'error':'not found'})
   nr=x.get('role')
   if nr not in ('owner','admin','member','guest'):c.close();return self.send(400,{'error':'invalid role'})
   if nr=='owner':c.close();return self.send(400,{'error':'use transfer_ownership'})
   if ar not in ('owner','admin') or (ar=='admin' and target['role'] in ('owner','admin')) or uid==w['owner_id']:c.close();return self.send(403,{'error':'forbidden'})
   c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(nr,w['id'],uid));c.commit();c.close();return self.send(200,{'member':{'user_id':uid,'role':nr}})
  m=re.match(r'/api/channels/(\d+)$',path)
  if m:
   cid=int(m.group(1)); x=self.body(); c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.send(404,{'error':'not found'})
   member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
   owner=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=? AND role=\'owner\'',(ch['workspace_id'],u['id'])).fetchone()
   if not member and not owner:c.close();return self.send(403,{'error':'forbidden'})
   if 'topic' not in x or not isinstance(x['topic'],str) or len(x['topic'])>250:c.close();return self.send(400,{'error':'invalid topic'})
   c.execute('UPDATE channels SET topic=? WHERE id=?',(x['topic'],cid));c.commit(); r=dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone());c.close();return self.send(200,{'channel':r})
  if path!='/api/users/me':return self.send(404,{'error':'not found'})
  x=self.body(); allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
  if any(k not in allowed for k in x): return self.send(400,{'error':'invalid field'})
  tz=x.get('timezone')
  if tz is not None and (not isinstance(tz,str) or not re.fullmatch(r'(UTC|[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)',tz)): return self.send(400,{'error':'invalid timezone'})
  limits={'display_name':100,'avatar_url':2048,'status_text':250,'status_emoji':32}
  for k,n in limits.items():
   if k in x and (not isinstance(x[k],str) or len(x[k])>n): return self.send(400,{'error':'field too long'})
  c=db()
  if x:
   sets=', '.join(k+'=?' for k in x); vals=list(x.values())+[u['id']]
   c.execute('UPDATE users SET '+sets+' WHERE id=?',vals); c.commit()
  r=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.close()
  return self.send(200,{'user':self.user_obj(r)})
 def do_POST(self):
  p=urlparse(self.path); path=p.path
  if path=='/api/auth/register':
   try:
    x=self.body(); un=x.get('username',''); pw=x.get('password','')
    if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.send(400,{'error':'invalid credentials'})
    c=db(); cur=c.execute('INSERT INTO users(username,password,display_name,created) VALUES(?,?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),x.get('display_name') or un,now())); uid=cur.lastrowid; t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,uid)); c.commit(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close(); return self.send(201,{'user':self.user_obj(r),'token':t})
   except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate username'})
  if path=='/api/auth/login':
   x=self.body(); c=db(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(x.get('username'),hashlib.sha256(x.get('password','').encode()).hexdigest())).fetchone()
   if not r:c.close();return self.send(401,{'error':'invalid credentials'})
   t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();c.close();return self.send(200,{'user':self.user_obj(r),'token':t})
  u=self.user()
  if not u:return self.send(401,{'error':'unauthorized'})
  x={} if path=='/api/files' else self.body(); c=db()
  m=re.match(r'/api/channels/(\d+)/read$',path)
  if m:
   cid=int(m.group(1)); val=x.get('last_read_event_id',0)
   if not isinstance(val,int) or val<0:c.close();return self.send(400,{'error':'invalid event id'})
   old=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone(); last=max(val,old['last_read_event_id'] if old else 0)
   c.execute('INSERT OR REPLACE INTO read_state VALUES(?,?,?)',(u['id'],cid,last));c.commit();head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM messages WHERE channel_id=?',(cid,)).fetchone()['n'];unread=c.execute('SELECT COUNT(*) n FROM messages WHERE channel_id=? AND event_id>? AND deleted=0',(cid,last)).fetchone()['n'];c.close()
   return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':unread,'mention_count':0}})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not mr:c.close();return self.send(403,{'error':'forbidden'})
   handle=x.get('handle',''); name=x.get('name','')
   if not re.fullmatch(r'[a-z0-9_-]{2,64}',handle) or not name:c.close();return self.send(400,{'error':'invalid group'})
   try:
    cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],handle,name,u['id']));gid=cur.lastrowid
    for uid in x.get('user_ids',[]): c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
    c.commit();out={'id':gid,'handle':handle,'name':name,'member_user_ids':[z[0] for z in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(gid,)).fetchall()]};c.close();return self.send(201,{'group':out})
   except sqlite3.IntegrityError:c.close();return self.send(409,{'error':'duplicate group'})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not mr or mr['role'] not in ('owner','admin'):c.close();return self.send(403,{'error':'forbidden'})
   code=secrets.token_urlsafe(12); sec=int(x.get('expires_in_seconds',86400)); exp=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=sec)).isoformat().replace('+00:00','Z'); maxu=int(x.get('max_uses',1)); target=x.get('invited_user_id')
   c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],u['id'],exp,maxu,0,target));c.commit();r=dict(c.execute('SELECT code,workspace_id,created_by,expires_at,max_uses,uses,invited_user_id FROM invitations WHERE code=?',(code,)).fetchone());c.close();return self.send(201,{'invitation':r})
  m=re.match(r'/api/invitations/([^/]+)/accept$',path)
  if m:
   inv=c.execute('SELECT * FROM invitations WHERE code=? AND revoked=0',(m.group(1),)).fetchone()
   if not inv or inv['uses']>=inv['max_uses'] or inv['expires_at']<now():c.close();return self.send(404,{'error':'not found'})
   if inv['invited_user_id'] and inv['invited_user_id']!=u['id']:c.close();return self.send(403,{'error':'forbidden'})
   c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(m.group(1),));c.commit();c.close();return self.send(200,{'accepted':True,'workspace_id':inv['workspace_id']})
  if path=='/api/dms':
   target=x.get('user_id'); 
   if not isinstance(target,int):c.close();return self.send(400,{'error':'user_id required'})
   if not c.execute('SELECT 1 FROM users WHERE id=?',(target,)).fetchone():c.close();return self.send(404,{'error':'not found'})
   a,b=sorted((u['id'],target)); q=c.execute('SELECT channel_id FROM dms WHERE user1=? AND user2=?',(a,b)).fetchone()
   if q:c.close();return self.send(200,{'channel_id':q['channel_id']})
   cur=c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(NULL,?,1)',(f'dm-{a}-{b}',));cid=cur.lastrowid
   c.execute('INSERT INTO dms VALUES(?,?,?)',(a,b,cid));c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?),(?,?)',(cid,a,cid,b));c.commit();c.close();return self.send(200,{'channel_id':cid})
  if path=='/api/files':
   ct=self.headers.get('Content-Type','')
   if 'multipart/form-data' not in ct:return self.send(400,{'error':'multipart required'})
   u=self.user()
   if not u:return self.send(401,{'error':'unauthorized'})
   n=int(self.headers.get('Content-Length','0'))
   if n>11*1024*1024:return self.send(413,{'error':'file too large'})
   raw=self.rfile.read(n); boundary=ct.split('boundary=',1)[1].encode(); part=raw.split(b'--'+boundary)
   payload=None; filename='upload'; ctype='application/octet-stream'
   for q in part:
    if b'filename=' in q:
     head,body=q.split(b'\r\n\r\n',1); payload=body.rsplit(b'\r\n',1)[0]
     mm=re.search(br'filename="([^"]*)"',head); filename=(mm.group(1).decode(errors='replace') if mm else filename)
     mm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I); ctype=(mm.group(1).decode() if mm else mimetypes.guess_type(filename)[0] or ctype)
     break
   if payload is None:return self.send(400,{'error':'file required'})
   if len(payload)>10*1024*1024:return self.send(413,{'error':'file too large'})
   c=db();cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],filename,ctype,len(payload),now(),payload));c.commit();f=c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?',(cur.lastrowid,)).fetchone();c.close();return self.send(201,{'file':dict(f)})
  # request body and database connection are initialized above
  m=re.match(r'/api/messages/(\d+)/reactions$',path)
  if m:
   mid=int(m.group(1)); emoji=x.get('emoji',''); r=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
   if not r:c.close();return self.send(404,{'error':'not found'})
   if not emoji:c.close();return self.send(400,{'error':'emoji required'})
   c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,u['id'],emoji));c.commit()
   rows=c.execute('SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)).fetchall(); out=[]
   for q in rows: out.append({'emoji':q['emoji'],'count':q['n'],'user_ids':[z[0] for z in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(mid,q['emoji'])).fetchall()]})
   c.close();return self.send(200,{'reactions':out})
  m=re.match(r'/api/channels/(\d+)/(leave|archive|unarchive)$',path)
  if m:
   cid=int(m.group(1)); action=m.group(2); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.send(404,{'error':'not found'})
   if action=='leave':
    c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id']))
   else:
    owner=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=? AND role=\'owner\'',(ch['workspace_id'],u['id'])).fetchone()
    if not owner:c.close();return self.send(403,{'error':'forbidden'})
    c.execute('UPDATE channels SET is_archived=? WHERE id=?',(1 if action=='archive' else 0,cid))
   c.commit();r=dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone());c.close();return self.send(200,{'channel':r})
  m=re.match(r'/api/messages/(\d+)/pin$',path)
  if m:
   mid=int(m.group(1)); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
   if not msg:c.close();return self.send(404,{'error':'not found'})
   if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(msg['channel_id'],u['id'])).fetchone():c.close();return self.send(403,{'error':'forbidden'})
   at=now();c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(mid,u['id'],at));r=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone();c.commit();c.close();return self.send(200,{'pin':dict(r)})
  m=re.match(r'/api/channels/(\d+)/join$',path)
  if m:
   cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.send(404,{'error':'not found'})
   w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if ch['is_private'] or (mem and mem['role']=='guest') or (not mem and w['join_mode']!='open'):c.close();return self.send(403,{'error':'forbidden'})
   if not mem:c.execute('INSERT INTO members VALUES(?,?,?)',(w['id'],u['id'],'member'))
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();r=dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone());c.close();return self.send(200,{'channel':r})
  m=re.match(r'/api/workspaces/([^/]+)/transfer_ownership$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); ar=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.send(404,{'error':'not found'})
   if not ar or ar['role']!='owner':c.close();return self.send(403,{'error':'forbidden'})
   tid=x.get('new_owner_id'); tr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],tid)).fetchone()
   if not tr or tr['role']!='admin':c.close();return self.send(400,{'error':'target must be admin'})
   c.execute('UPDATE members SET role=CASE WHEN user_id=? THEN ? WHEN user_id=? THEN ? ELSE role END WHERE workspace_id=?',(u['id'],'admin',tid,'owner',w['id']));c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(tid,w['id']));c.commit();c.close();return self.send(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
  if path=='/api/workspaces':
   slug=x.get('slug',''); name=x.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.send(400,{'error':'invalid workspace'})
   try:
    cur=c.execute('INSERT INTO workspaces(slug,name,owner_id,join_mode) VALUES(?,?,?,?)',(slug,name,u['id'],'open')); wid=cur.lastrowid;c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));ch=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general'));cid=ch.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return self.send(201,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate workspace'})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return self.send(404,{'error':'not found'})
   mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not mr:return self.send(403,{'error':'forbidden'})
   if mr['role']=='guest' or (x.get('is_private') and mr['role'] not in ('owner','admin')):return self.send(403,{'error':'forbidden'})
   if not re.fullmatch(r'[a-z0-9-]{1,32}',x.get('name','')):return self.send(400,{'error':'invalid channel name'})
   if len(x.get('topic',''))>250:return self.send(400,{'error':'invalid topic'})
   try:
    cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],x.get('name',''),int(bool(x.get('is_private'))),x.get('topic','')));cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return self.send(201,{'channel':dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate channel'})
  m=re.match(r'/api/channels/(\d+)/messages$',path)
  if m:
   cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:return self.send(404,{'error':'not found'})
   body=x.get('body','')
   if body.startswith('/') and not body.startswith('//'):
    if body.startswith('/me '): pass
    elif body=='/me': return self.send(400,{'error':'/me requires text'})
    elif body.startswith('/shrug'):
     text=body[6:].strip(); body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
    elif body.startswith('/topic'):
     topic=body[6:].strip()
     if not topic or len(topic)>250:return self.send(400,{'error':'invalid topic'})
     c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,cid)); c.commit()
     rr=dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()); c.close()
     return self.send(201,{'message':None,'channel':rr})
    elif body in ('/archive','/unarchive'):
     if ch['workspace_id'] is None:return self.send(400,{'error':'workspace channel required'})
     archived=1 if body=='/archive' else 0
     c.execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,cid)); c.commit()
     rr=dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()); c.close()
     return self.send(201,{'message':None,'channel':rr})
    elif body.startswith('/invite '):
     uname=body[8:].strip().lstrip('@'); z=c.execute('SELECT * FROM users WHERE username=?',(uname,)).fetchone()
     if not z:c.close();return self.send(404,{'error':'user not found'})
     c.execute('INSERT OR IGNORE INTO members(workspace_id,user_id,role) SELECT workspace_id,?,\'member\' FROM channels WHERE id=?',(z['id'],cid)); c.commit(); c.close()
     return self.send(201,{'message':None,'invited_user':self.user_obj(z)})
    else:return self.send(400,{'error':'unknown command'})
   if not body:return self.send(400,{'error':'empty message'})
   if ch['is_archived']:return self.send(423,{'error':'archived'})
   if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():c.close();return self.send(403,{'error':'not a member'})
   file_ids=x.get('file_ids') or []
   for fid in file_ids:
    f=c.execute('SELECT uploader_id FROM files WHERE id=?',(fid,)).fetchone()
    if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():c.close();return self.send(400,{'error':'invalid file attachment'})
   n=c.execute('SELECT n FROM seq WHERE channel_id=?',(cid,)).fetchone()
   ev=(n['n']+1 if n else 1)
   c.execute('INSERT OR REPLACE INTO seq VALUES(?,?)',(cid,ev))
   cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created,event_id) VALUES(?,?,?,?,?,?)',(cid,u['id'],body,x.get('parent_id'),now(),ev))
   for fid in file_ids:c.execute('INSERT INTO message_files VALUES(?,?)',(cur.lastrowid,fid))
   c.commit()
   rr=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone()
   ws_broadcast(cid,{'type':'message.reply' if rr['parent_id'] else 'message.created','event_id':rr['event_id'],'channel_id':cid,'message':message_obj(c,rr)})
   r=rr
   out=message_obj(c,r)
   c.close();return self.send(201,{'message':out})
  c.close();return self.send(404,{'error':'not found'})
if __name__=='__main__':
 ThreadingHTTPServer(('127.0.0.1',8000+NODE),H).serve_forever()
