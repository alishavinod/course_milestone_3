import os,json,re,sqlite3,secrets,hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlparse,parse_qs,unquote
PORT=int(os.getenv("PORT","8000")); NODE_ID=PORT-8000; DB="/app/huddle.sqlite3"
def db():
 c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
def setup():
 c=db()
 c.executescript("""CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
 CREATE TABLE IF NOT EXISTS memberships(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id)); CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT); CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji)); CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT); CREATE TABLE IF NOT EXISTS dms(id INTEGER PRIMARY KEY AUTOINCREMENT,user1 INTEGER,user2 INTEGER,UNIQUE(user1,user2)); CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB); CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE); CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id)); CREATE TABLE IF NOT EXISTS ws_presence(user_id INTEGER,channel_id INTEGER,seen_at REAL,PRIMARY KEY(user_id,channel_id)); CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,PRIMARY KEY(channel_id,event_id)); CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT,payload TEXT); CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,UNIQUE(workspace_id,handle)); CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id)); CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);"""); c.commit()
 try:c.execute('ALTER TABLE messages ADD COLUMN deleted INTEGER DEFAULT 0');c.commit()
 except sqlite3.OperationalError:pass
 c.close()
def uobj(r): return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wobj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def cobj(r): return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
def fobj(r):
 return {'id':r['id'],'uploader_id':r['uploader_id'],'filename':r['filename'],'content_type':r['content_type'],'size':r['size'],'created_at':r['created_at']}
def wsframe(data):
 if len(data)<126:return bytes([129,len(data)])+data
 if len(data)<65536:return bytes([129,126])+len(data).to_bytes(2,'big')+data
 return bytes([129,127])+len(data).to_bytes(8,'big')+data
def emit_event(c,channel_id,kind,extra=None):
 eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(channel_id,)).fetchone()[0]
 payload={'type':kind,'event_id':eid,'channel_id':int(channel_id)}
 if extra: payload.update(extra)
 c.execute('INSERT INTO events VALUES(?,?,?,?)',(channel_id,eid,kind,json.dumps(payload)))
class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def out(self,n,x):
  b=json.dumps(x,separators=(',',':')).encode(); self.send_response(n); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
 def body(self):
  try:return json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))) or b'{}')
  except:return None
 def auth(self):
  h=self.headers.get('Authorization','')
  if not h.startswith('Bearer '):return None
  c=db(); r=c.execute('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(h[7:],)).fetchone(); c.close(); return r
 def do_GET(self):
  p=urlparse(self.path).path; q=parse_qs(urlparse(self.path).query); u=self.auth()
  if p=='/api/ws' and self.headers.get('Upgrade','').lower()=='websocket':
   import base64,hashlib,time
   token=parse_qs(urlparse(self.path).query).get('token',[''])[0]
   wc=db();wu=wc.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone();wc.close()
   if not wu:return self.out(401,{'error':'unauthorized'})
   wsuid=wu['user_id']
   key=self.headers.get('Sec-WebSocket-Key',''); accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
   try:
    self.request.settimeout(2.0)
    h=self.rfile.read(2)
    if len(h)==2:
     ln=h[1]&127
     if ln==126: ln=int.from_bytes(self.rfile.read(2),'big')
     elif ln==127: ln=int.from_bytes(self.rfile.read(8),'big')
     mask=self.rfile.read(4); payload=self.rfile.read(ln)
     if h[1]&128: payload=bytes(payload[i]^mask[i%4] for i in range(len(payload)))
     obj=json.loads(payload.decode())
     if obj.get('type') in ('subscribe','resume'):
      cid=int(obj.get('channel_id',0)); typ='subscribed' if obj.get('type')=='subscribe' else 'resumed'; since=int(obj.get('since_event_id',0))
      ec=db();head=ec.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']; earliest=ec.execute('SELECT MIN(event_id) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']; evs=ec.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall();ec.close()
      if typ=='resumed' and earliest is not None and since and since<earliest-1:
       gap=json.dumps({'type':'resume.gap','channel_id':cid,'earliest_event_id':earliest},separators=(',',':')).encode();self.request.sendall(wsframe(gap))
      if wsuid:
       wc=db();wc.execute('INSERT OR REPLACE INTO ws_presence VALUES(?,?,?)',(wsuid,cid,time.time()));wc.commit();wc.close()
      for ev in evs:
       frame=json.loads(ev['payload']); out=json.dumps(frame,separators=(',',':')).encode(); self.request.sendall(wsframe(out))
      out=json.dumps({'type':typ,'channel_id':cid,'head_event_id':head},separators=(',',':')).encode();self.request.sendall(wsframe(out))
      import time as _time
      last=head; ge=0
      self.request.settimeout(0.25)
      for _ in range(240):
       ec=db();new=ec.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall();ec.close()
       for ev in new:
        frame=json.loads(ev['payload']);out=json.dumps(frame,separators=(',',':')).encode();self.request.sendall(wsframe(out));last=ev['event_id']
       gc=db();gn=gc.execute('SELECT * FROM global_events WHERE id>? ORDER BY id',(ge,)).fetchall();gc.close()
       for ev in gn:
        frame=json.loads(ev['payload']);out=json.dumps(frame,separators=(',',':')).encode();self.request.sendall(wsframe(out));ge=ev['id']
       _time.sleep(.05)
   except Exception:
    try:
     import time as _time
     ge=0
     for _ in range(240):
      gc=db();gn=gc.execute('SELECT * FROM global_events WHERE id>? ORDER BY id',(ge,)).fetchall();gc.close()
      for ev in gn:
       frame=json.loads(ev['payload']);out=json.dumps(frame,separators=(',',':')).encode();self.request.sendall(wsframe(out));ge=ev['id']
      _time.sleep(.05)
    except Exception: pass
   return
  if p=='/api/health':return self.out(200,{'status':'ok','node_id':NODE_ID})
  if p=='/':
   b=open('/app/index.html','rb').read(); self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
  if p=='/api/auth/me':return self.out(200,{'user':uobj(u)}) if u else self.out(401,{'error':'unauthorized'})
  m=re.fullmatch(r'/api/users/([^/]+)',p)
  if m:
   c=db();r=c.execute('SELECT * FROM users WHERE id=?',(m[1],)).fetchone();c.close();return self.out(200,{'user':uobj(r)}) if r else self.out(404,{'error':'not_found'})
  if not u:return self.out(401,{'error':'unauthorized'})
  if p=='/api/search':
   term=q.get('q',[''])[0]; lim=int(q.get('limit',['50'])[0])
   if lim<1 or lim>200:return self.out(400,{'error':'invalid_limit'})
   c=db(); rows=c.execute('SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id JOIN channels ch ON ch.id=m.channel_id LEFT JOIN channel_members cm ON cm.channel_id=ch.id AND cm.user_id=? LEFT JOIN memberships wm ON wm.workspace_id=ch.workspace_id AND wm.user_id=? WHERE m.deleted=0 AND m.body LIKE ? AND (ch.is_private=0 OR cm.user_id IS NOT NULL) ORDER BY m.id DESC LIMIT ?', (u['id'],u['id'],'%'+term+'%',lim)).fetchall()
   results=[{'id':x['id'],'channel_id':x['channel_id'],'author_id':x['author_id'],'body':x['body'],'created_at':x['created_at']} for x in rows];c.close();return self.out(200,{'results':results,'next_cursor':None})
  m=re.fullmatch(r'/api/channels/(\d+)/read',p)
  if m:
   c=db();r=c.execute('SELECT * FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],m[1])).fetchone();last=r['last_read_event_id'] if r else 0; uname=c.execute('SELECT username FROM users WHERE id=?',(u['id'],)).fetchone()['username']; mention=c.execute("SELECT COUNT(*) FROM messages WHERE channel_id=? AND deleted=0 AND author_id!=? AND body LIKE ?",(m[1],u['id'],'%@'+uname+'%')).fetchone()[0];c.close();return self.out(200,{'read_state':{'channel_id':int(m[1]),'last_read_event_id':last,'unread_count':0,'mention_count':mention}})
  m=re.fullmatch(r'/api/channels/(\d+)/members',p)
  if m:
   c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   rs=c.execute('SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(m[1],)).fetchall();c.close();return self.out(200,{'members':[uobj(x) for x in rs]})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',p)
  if m:
   try: lim=int(q.get('limit',['50'])[0])
   except: return self.out(400,{'error':'invalid_limit'})
   if lim<1 or lim>200:return self.out(400,{'error':'invalid_limit'})
   cur=q.get('cursor',[None])[0]
   if cur is not None and (not cur.isdigit() or int(cur)<=0):return self.out(400,{'error':'invalid_cursor'})
   c=db(); rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 '+('AND id<?' if cur else '')+' ORDER BY id DESC LIMIT ?', ((m[1],int(cur),lim+1) if cur else (m[1],lim+1))).fetchall()
   more=len(rows)>lim; rows=rows[:lim]; out=[]
   for r in rows:
    au=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone(); rr=c.execute('SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall()
    out.append({'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':uobj(au),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[fobj(z) for z in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':[{'emoji':x['emoji'],'count':x['count'],'user_ids':[int(z) for z in x['ids'].split(',')]} for x in rr],'mentions':[]})
   nextc=str(rows[-1]['id']) if more and rows else None;c.close();return self.out(200,{'messages':out,'next_cursor':nextc})
  m=re.fullmatch(r'/api/messages/(\d+)/replies',p)
  if m:
   try:lim=int(q.get('limit',['50'])[0])
   except:return self.out(400,{'error':'invalid_limit'})
   if lim<1 or lim>200:return self.out(400,{'error':'invalid_limit'})
   cur=q.get('cursor',[None])[0]
   if cur is not None and (not cur.isdigit() or int(cur)<=0):return self.out(400,{'error':'invalid_cursor'})
   c=db();rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 '+('AND id>?' if cur else '')+' ORDER BY id ASC LIMIT ?',((m[1],int(cur),lim+1) if cur else (m[1],lim+1))).fetchall();more=len(rows)>lim;rows=rows[:lim];out=[]
   for r in rows:
    au=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone();out.append({'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':uobj(au),'body':r['body'],'parent_id':r['parent_id'],'reply_count':0,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[fobj(z) for z in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':[],'mentions':[]})
   nextrep=str(rows[-1]['id']) if more and rows else None;c.close();return self.out(200,{'replies':out,'next_cursor':nextrep})
  m=re.fullmatch(r'/api/channels/(\d+)/pins',p)
  if m:
   c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   try: plim=int(q.get('limit',['50'])[0])
   except: c.close();return self.out(400,{'error':'invalid_limit'})
   if plim<1 or plim>200:c.close();return self.out(400,{'error':'invalid_limit'})
   pc=q.get('cursor',[None])[0]
   if pc is not None and (not pc.isdigit() or int(pc)<=0):c.close();return self.out(400,{'error':'invalid_cursor'})
   member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m[1],u['id'])).fetchone()
   if ch['is_private'] and not member:c.close();return self.out(403,{'error':'forbidden'})
   rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? '+('AND m.id<?' if pc else '')+' ORDER BY m.id DESC LIMIT ?',((m[1],int(pc),plim+1) if pc else (m[1],plim+1))).fetchall();more=len(rows)>plim;rows=rows[:plim];out=[]
   for x in rows:
    au=c.execute('SELECT * FROM users WHERE id=?',(x['author_id'],)).fetchone();out.append({'message':{'id':x['id'],'channel_id':x['channel_id'],'author_id':x['author_id'],'author':uobj(au),'body':x['body'],'parent_id':x['parent_id'],'reply_count':0,'created_at':x['created_at'],'edited_at':x['edited_at'],'files':[fobj(z) for z in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(x['id'],)).fetchall()],'reactions':[],'mentions':[]},'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']})
   nextpin=str(rows[-1]['id']) if more and rows else None;c.close();return self.out(200,{'pins':out,'next_cursor':nextpin})
  m=re.fullmatch(r'/api/files/(\d+)(/download)?',p)
  if m:
   c=db();f=c.execute('SELECT * FROM files WHERE id=?',(m[1],)).fetchone();c.close()
   if not f:return self.out(404,{'error':'not_found'})
   if m[2]:
    self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(f['size']));self.end_headers();self.wfile.write(f['data']);return
   return self.out(200,{'file':{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':f['created_at']}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/(groups|invitations)',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();mem=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if not mem:c.close();return self.out(403,{'error':'forbidden'})
   if m[2]=='groups':
    gs=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall();out=[]
    for g in gs:out.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()]})
    c.close();return self.out(200,{'groups':out})
   if mem['role'] not in ('owner','admin'):c.close();return self.out(403,{'error':'forbidden'})
   import time
   rs=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],time.time())).fetchall();c.close();return self.out(200,{'invitations':[dict(x) for x in rs]})
  if p=='/api/workspaces':
   c=db(); rs=c.execute('SELECT w.* FROM workspaces w JOIN memberships m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall();c.close();return self.out(200,{'workspaces':[wobj(x) for x in rs]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)(/members)?',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone()
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if m[2]:
    rs=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall();c.close();return self.out(200,{'members':[dict(x) for x in rs]})
   inc=q.get('include_archived',['0'])[0] in ('1','true'); rs=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],inc)).fetchall(); joined={x['channel_id'] for x in c.execute('SELECT channel_id FROM channel_members WHERE user_id=?',(u['id'],)).fetchall()}; rs=[x for x in rs if not x['is_private'] or x['id'] in joined]; c.close();return self.out(200,{'workspace':wobj(w),'channels':[cobj(x) for x in rs],'read_state':[]})
  return self.out(404,{'error':'not_found'})
 def do_POST(self):
  p=urlparse(self.path).path;d=None if p=='/api/files' else self.body();u=self.auth()
  if p=='/api/auth/register':
   if not isinstance(d,dict) or set(d)-{'username','password','display_name'} or not re.fullmatch(r'[A-Za-z0-9_]{1,32}',str(d.get('username',''))) or len(str(d.get('password','')))<8:return self.out(400,{'error':'invalid_registration'})
   c=db()
   try:
    cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(d['username'],hashlib.sha256(d['password'].encode()).hexdigest(),d.get('display_name') or d['username'])); t=secrets.token_urlsafe(32);c.execute('INSERT INTO tokens VALUES(?,?)',(t,cur.lastrowid));c.commit();r=c.execute('SELECT * FROM users WHERE id=?',(cur.lastrowid,)).fetchone();return self.out(201,{'user':uobj(r),'token':t})
   except sqlite3.IntegrityError:c.rollback();return self.out(409,{'error':'username_exists'})
   finally:c.close()
  if p=='/api/auth/login':
   c=db();r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username',''),hashlib.sha256(str(d.get('password','')).encode()).hexdigest())).fetchone()
   if not r:c.close();return self.out(401,{'error':'invalid_credentials'})
   t=secrets.token_urlsafe(32);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();c.close();return self.out(200,{'user':uobj(r),'token':t})
  if not u:return self.out(401,{'error':'unauthorized'})
  if p=='/api/dms':
   if not isinstance(d,dict) or not str(d.get('user_id','')).isdigit():return self.out(400,{'error':'invalid_user'})
   d['user_id']=int(d['user_id'])
   other=d['user_id'];c=db(); target=c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone()
   if not target:c.close();return self.out(404,{'error':'not_found'})
   a,b=sorted((u['id'],other));row=c.execute('SELECT id FROM dms WHERE user1=? AND user2=?',(a,b)).fetchone()
   if row:cid=row['id']
   else:
    cid=c.execute('INSERT INTO dms(user1,user2) VALUES(?,?)',(a,b)).lastrowid
    c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(cid)));c.commit()
   c.close();return self.out(200,{'channel_id':cid})
  if p=='/api/files':
   import datetime
   typ=self.headers.get('Content-Type',''); n=int(self.headers.get('Content-Length','0'))
   if 'multipart/form-data' not in typ:return self.out(400,{'error':'multipart_required'})
   raw=self.rfile.read(n)
   mm=re.search(r'boundary=([^;]+)',typ)
   if not mm:return self.out(400,{'error':'invalid_multipart'})
   boundary=('--'+mm.group(1).strip().strip('"')).encode()
   part=next((x for x in raw.split(boundary) if b'filename=' in x),None)
   if not part:return self.out(400,{'error':'file_required'})
   hm=re.search(br'filename="([^"]*)"',part); cm=re.search(br'Content-Type:\s*([^\r\n]+)',part,re.I)
   name=hm.group(1).decode(errors='replace') if hm else 'file'; ctype=cm.group(1).decode(errors='replace').strip() if cm else 'application/octet-stream'
   data=part.split(b'\r\n\r\n',1)[1].rstrip(b'\r\n-')
   if len(data)>10*1024*1024:return self.out(413,{'error':'file_too_large'})
   now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z'); c=db(); fid=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],name,ctype,len(data),now,data)).lastrowid; c.commit(); c.close()
   return self.out(201,{'file':{'id':fid,'uploader_id':u['id'],'filename':name,'content_type':ctype,'size':len(data),'created_at':now}})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',p)
  if m:
   c=db();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   if ch['is_archived'] and not (isinstance(d,dict) and str(d.get('body','')).startswith('/')):c.close();return self.out(423,{'error':'archived'})
   body=str(d.get('body','')) if isinstance(d,dict) else ''
   mentions=[]
   if body.startswith('/') and not body.startswith('//'):
    if body.startswith('/me '):
     pass
    elif body.startswith('/shrug'):
     text=body[6:].strip(); d['body']=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
    elif body.startswith('/topic '):
     topic=body[7:].strip()
     if len(topic)>250:c.close();return self.out(400,{'error':'invalid_topic'})
     c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,m[1]));c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone();c.close();return self.out(201,{'message':None,'channel':cobj(ch)})
    elif body.startswith('/invite '):
     uname=body[8:].strip().lstrip('@'); inv=c.execute('SELECT * FROM users WHERE username=?',(uname,)).fetchone()
     c.close()
     if not inv:return self.out(400,{'error':'unknown_user'})
     return self.out(201,{'message':None,'invited_user':uobj(inv)})
    elif body.startswith('/archive'):
     c.execute('UPDATE channels SET is_archived=1 WHERE id=?',(m[1],));c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone();c.close();return self.out(201,{'message':None,'channel':cobj(ch)})
    elif body.startswith('/unarchive'):
     c.execute('UPDATE channels SET is_archived=0 WHERE id=?',(m[1],));c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone();c.close();return self.out(201,{'message':None,'channel':cobj(ch)})
    else:
     c.close();return self.out(400,{'error':'unknown_command'})
   if body=='/me':c.close();return self.out(400,{'error':'missing_text'})
   body=str(d.get('body',''))
   c2=db(); wsrow=c2.execute('SELECT workspace_id FROM channels WHERE id=?',(m[1],)).fetchone()
   if wsrow:
    for uname in re.findall(r'(?<![\w@])@([A-Za-z0-9_]+)',body):
     rr=c2.execute('SELECT u.id FROM users u JOIN memberships mm ON mm.user_id=u.id WHERE u.username=? AND mm.workspace_id=?',(uname,wsrow['workspace_id'])).fetchone()
     if rr and rr['id']!=u['id'] and rr['id'] not in mentions:mentions.append(rr['id'])
    if '@channel' in body:
     for rr in c2.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(m[1],u['id'])).fetchall():
      if rr['user_id'] not in mentions:mentions.append(rr['user_id'])
    for gh in re.findall(r'@([A-Za-z0-9_-]+)',body):
     gr=c2.execute('SELECT id FROM groups WHERE workspace_id=? AND handle=?',(wsrow['workspace_id'],gh)).fetchone()
     if gr:
      for rr in c2.execute('SELECT user_id FROM group_members WHERE group_id=? AND user_id!=?',(gr['id'],u['id'])).fetchall():
       if c2.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m[1],rr['user_id'])).fetchone() and rr['user_id'] not in mentions:mentions.append(rr['user_id'])
    if '@here' in body:
     for rr in c2.execute('SELECT user_id FROM ws_presence WHERE channel_id=? AND user_id!=? AND seen_at>?',(m[1],u['id'],__import__('time').time()-60)).fetchall():
      if rr['user_id'] not in mentions:mentions.append(rr['user_id'])
   c2.close()
   d['body']=body
   if not isinstance(d,dict) or not body.strip():c.close();return self.out(400,{'error':'empty_body'})
   if False:c.close();return self.out(400,{'error':'empty_body'})
   fileids=d.get('file_ids',[]); attached=[]
   if fileids:
    for fid in fileids:
     f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
     if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():c.close();return self.out(400,{'error':'invalid_file'})
     attached.append(dict(f))

   import datetime
   now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
   mid=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(m[1],u['id'],d['body'],d.get('parent_id'),now)).lastrowid
   eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(m[1],)).fetchone()[0]; kind='message.reply' if d.get('parent_id') else 'message.created'; payload=json.dumps({'type':kind,'event_id':eid,'channel_id':int(m[1]),'message_id':mid,'body':d['body']}); c.execute('INSERT INTO events VALUES(?,?,?,?)',(m[1],eid,kind,payload)); c.commit()
   for f in attached:c.execute('INSERT INTO message_files VALUES(?,?)',(mid,f['id']))
   c.commit();c.close()
   return self.out(201,{'message':{'id':mid,'channel_id':int(m[1]),'author_id':u['id'],'author':uobj(u),'body':d['body'],'parent_id':d.get('parent_id'),'reply_count':0,'created_at':now,'edited_at':None,'files':[{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':f['created_at']} for f in attached],'reactions':[],'mentions':mentions}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/channels',p)
  if m:
   c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone(); mem=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if not mem or mem['role'] not in ('owner','admin','member'):c.close();return self.out(403,{'error':'forbidden'})
   if not isinstance(d,dict) or not re.fullmatch(r'[a-z0-9-]{1,32}',str(d.get('name',''))) or len(str(d.get('topic','')))>250:c.close();return self.out(400,{'error':'invalid_channel'})
   if d.get('is_private') and mem['role'] not in ('owner','admin'):c.close();return self.out(403,{'error':'forbidden'})
   try:
    cid=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d['name'],int(bool(d.get('is_private'))),d.get('topic',''))).lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();return self.out(201,{'channel':cobj(ch)})
   except sqlite3.IntegrityError:c.rollback();return self.out(409,{'error':'channel_exists'})
   finally:c.close()
  if p.endswith('/transfer_ownership'):
   slug=p.split('/')[3]; c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone();a=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None;t=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],d.get('new_owner_id'))).fetchone() if w and isinstance(d,dict) else None
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if not a or a['role']!='owner':c.close();return self.out(403,{'error':'forbidden'})
   if not t or t['role']!='admin':c.close();return self.out(400,{'error':'target_must_be_admin'})
   c.execute('UPDATE memberships SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']));c.execute('UPDATE memberships SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],d['new_owner_id']));c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(d['new_owner_id'],w['id']));c.commit();w2=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone();c.close();return self.out(200,{'workspace':wobj(w2)})
  m=re.fullmatch(r'/api/channels/(\d+)/(archive|unarchive|leave)',p)
  if m:
   c=db();ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   if m[2] in ('archive','unarchive'):
    if ch['owner_id']!=u['id']:c.close();return self.out(403,{'error':'forbidden'})
    val=1 if m[2]=='archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,m[1]));emit_event(c,int(m[1]),'channel.archived' if val else 'channel.unarchived')
   else:c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(m[1],u['id']));emit_event(c,int(m[1]),'member.left',{'user_id':u['id']})
   c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone();c.close();return self.out(200,{'channel':cobj(ch)})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions',p)
  if m:
   emoji=d.get('emoji') if isinstance(d,dict) else None
   if not emoji:return self.out(400,{'error':'invalid_emoji'})
   c=db();msg=c.execute('SELECT id FROM messages WHERE id=? AND deleted=0',(m[1],)).fetchone()
   if not msg:c.close();return self.out(404,{'error':'not_found'})
   c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(m[1],u['id'],emoji));msgch=c.execute('SELECT channel_id FROM messages WHERE id=?',(m[1],)).fetchone();emit_event(c,msgch['channel_id'],'reaction.added',{'message_id':int(m[1]),'emoji':emoji});c.commit();rs=c.execute('SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(m[1],)).fetchall();c.close();return self.out(200,{'reactions':[{'emoji':x['emoji'],'count':x['count'],'user_ids':[int(z) for z in x['ids'].split(',')]} for x in rs]})
  m=re.fullmatch(r'/api/messages/(\d+)/pin',p)
  if m:
   c=db();r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(m[1],)).fetchone()
   if not r:c.close();return self.out(404,{'error':'not_found'})
   import datetime
   now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z');c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(m[1],u['id'],now));c.commit();pinrow=c.execute('SELECT * FROM pins WHERE message_id=?',(m[1],)).fetchone();c.close();return self.out(200,{'pin':{'message_id':pinrow['message_id'],'pinned_by':pinrow['pinned_by'],'pinned_at':pinrow['pinned_at']}})
  m=re.fullmatch(r'/api/channels/(\d+)/read',p)
  if m:
   c=db();val=int((d or {}).get('last_read_event_id',0));old=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],m[1])).fetchone();val=max(val,old['last_read_event_id'] if old else 0);c.execute('INSERT INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=MAX(read_states.last_read_event_id,excluded.last_read_event_id)',(u['id'],m[1],val));c.commit();stored=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],m[1])).fetchone()['last_read_event_id'];stored=max(int(stored),int(val),int(old['last_read_event_id']) if old else 0);c.close();return self.out(200,{'read_state':{'channel_id':int(m[1]),'last_read_event_id':stored,'unread_count':0,'mention_count':0}})
  m=re.fullmatch(r'/api/invitations/([^/]+)/accept',p)
  if m:
   import time
   c=db();iv=c.execute('SELECT * FROM invitations WHERE code=?',(m[1],)).fetchone()
   if not iv or iv['revoked'] or iv['uses']>=iv['max_uses'] or (iv['expires_at'] and iv['expires_at']<=time.time()):c.close();return self.out(404,{'error':'not_found'})
   if iv['invited_user_id'] and iv['invited_user_id']!=u['id']:c.close();return self.out(403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(m[1],));c.execute('INSERT OR IGNORE INTO memberships VALUES(?,?,?)',(iv['workspace_id'],u['id'],'member'));c.commit();c.close();return self.out(200,{'invitation':dict(iv)})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/(groups|invitations)',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();mem=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if m[2]=='groups':
    if not mem:c.close();return self.out(403,{'error':'forbidden'})
    if not isinstance(d,dict) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',str(d.get('handle',''))) or not d.get('name'):c.close();return self.out(400,{'error':'invalid_group'})
    try:gid=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],d['handle'],d['name'],u['id'])).lastrowid
    except sqlite3.IntegrityError:c.close();return self.out(409,{'error':'group_exists'})
    for uid in d.get('user_ids',[]):c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(gid,uid))
    c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone();ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(gid,)).fetchall()];c.close();return self.out(201,{'group':{'id':gid,'handle':g['handle'],'name':g['name'],'member_user_ids':ids}})
   if not mem or mem['role'] not in ('owner','admin'):c.close();return self.out(403,{'error':'forbidden'})
   import time
   code=secrets.token_urlsafe(12);target=d.get('invited_user_id'); uname=d.get('invited_username')
   if uname:
    rr=c.execute('SELECT id FROM users WHERE username=?',(uname,)).fetchone();target=rr['id'] if rr else None
   exp=time.time()+int(d.get('expires_in_seconds',86400));mx=1 if target else int(d.get('max_uses',1));c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],u['id'],exp,mx,0,target));c.commit();c.close();return self.out(201,{'invitation':{'code':code,'workspace_id':w['id'],'max_uses':mx,'invited_user_id':target,'expires_at':exp}})
  if p=='/api/workspaces':
   if not isinstance(d,dict) or not re.fullmatch(r'[a-z0-9-]{2,32}',str(d.get('slug',''))) or not d.get('name'):return self.out(400,{'error':'invalid_workspace'})
   c=db()
   try:
    wid=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(d['slug'],d['name'],u['id'])).lastrowid;c.execute('INSERT INTO memberships VALUES(?,?,?)',(wid,u['id'],'owner'));cid=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')).lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone();ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();return self.out(201,{'workspace':wobj(w),'general_channel':cobj(ch)})
   except sqlite3.IntegrityError:c.rollback();return self.out(409,{'error':'slug_exists'})
   finally:c.close()
  m=re.fullmatch(r'/api/channels/(\d+)/join',p)
  if m:
   c=db();ch=c.execute('SELECT c.*,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   mem=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
   if ch['is_private'] or (mem and mem['role']=='guest') or (not mem and ch['join_mode']!='open'):c.close();return self.out(403,{'error':'forbidden'})
   if not mem:c.execute('INSERT INTO memberships VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'))
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],u['id']));emit_event(c,ch['id'],'member.joined',{'user_id':u['id']});c.commit();c.close();return self.out(200,{'channel':cobj(ch)})
  return self.out(404,{'error':'not_found'})
 def do_PATCH(self):
  p=urlparse(self.path).path; d=self.body(); u=self.auth()
  if not u:return self.out(401,{'error':'unauthorized'})
  m=re.fullmatch(r'/api/messages/(\d+)/pin',p)
  if m:
   c=db();c.execute('DELETE FROM pins WHERE message_id=?',(m[1],));c.commit();c.close();return self.out(200,{'unpinned':True})
  m=re.fullmatch(r'/api/messages/(\d+)',p)
  if m:
   c=db();r=c.execute('SELECT * FROM messages WHERE id=?',(m[1],)).fetchone()
   if not r:c.close();return self.out(404,{'error':'not_found'})
   if r['deleted']:c.close();return self.out(409,{'error':'deleted'})
   if r['author_id']!=u['id']:c.close();return self.out(403,{'error':'forbidden'})
   if not isinstance(d,dict) or not str(d.get('body','')).strip():c.close();return self.out(400,{'error':'empty_body'})
   import datetime
   now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z');c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(d['body'],now,m[1]));emit_event(c,r['channel_id'],'message.updated',{'message_id':int(m[1])});c.commit();r=c.execute('SELECT * FROM messages WHERE id=?',(m[1],)).fetchone();c.close();return self.out(200,{'message':{'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':uobj(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':0,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':[],'mentions':[]}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',p)
  if m:
   c=db();g=c.execute('SELECT * FROM groups WHERE handle=?',(m[2],)).fetchone();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();a=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not g:c.close();return self.out(404,{'error':'not_found'})
   if not a or (g['creator_id']!=u['id'] and a['role']!='owner'):c.close();return self.out(403,{'error':'forbidden'})
   if not isinstance(d,dict) or set(d)-{'name','user_ids'}:c.close();return self.out(400,{'error':'invalid_group'})
   if 'name' in d:c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
   if 'user_ids' in d:
    c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
    for uid in d['user_ids']:c.execute('INSERT OR IGNORE INTO group_members VALUES(?,?)',(g['id'],uid))
   c.commit();g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone();ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=?',(g['id'],)).fetchall()];c.close();return self.out(200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids}})
  m=re.fullmatch(r'/api/channels/(\d+)',p)
  if m:
   c=db();ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(m[1],)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   if ch['is_archived']:c.close();return self.out(423,{'error':'archived'})
   member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m[1],u['id'])).fetchone()
   if not member and ch['owner_id']!=u['id']:c.close();return self.out(403,{'error':'forbidden'})
   if not isinstance(d,dict) or set(d)-{'topic'} or not isinstance(d.get('topic',''),str) or len(d.get('topic',''))>250:c.close();return self.out(400,{'error':'invalid_topic'})
   c.execute('UPDATE channels SET topic=? WHERE id=?',(d.get('topic',''),m[1]));emit_event(c,int(m[1]),'channel.updated');c.commit();ch=c.execute('SELECT * FROM channels WHERE id=?',(m[1],)).fetchone();c.close();return self.out(200,{'channel':cobj(ch)})
  if p=='/api/users/me':
   if not isinstance(d,dict) or set(d)-{'display_name','timezone','avatar_url','status_text','status_emoji'}:return self.out(400,{'error':'invalid_fields'})
   lim={'display_name':100,'timezone':100,'avatar_url':500,'status_text':250,'status_emoji':32}
   if any(not isinstance(v,str) or len(v)>lim[k] for k,v in d.items()):return self.out(400,{'error':'invalid_field'})
   if 'timezone' in d and d['timezone'] not in ('UTC','Etc/UTC'):return self.out(400,{'error':'invalid_timezone'})
   c=db()
   if d:c.execute('UPDATE users SET '+','.join(k+'=?' for k in d)+' WHERE id=?',(*d.values(),u['id']));r2=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone();c.execute('INSERT INTO global_events(kind,payload) VALUES(?,?)',('user.updated',json.dumps({'type':'user.updated','user':uobj(r2)})));c.commit()
   r=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone();c.close();return self.out(200,{'user':uobj(r)})
  m=re.fullmatch(r'/api/workspaces/([^/]+)',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();mem=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if not mem or mem['role'] not in ('owner','admin'):c.close();return self.out(403,{'error':'forbidden'})
   if not isinstance(d,dict) or set(d)-{'name','join_mode'} or ('join_mode' in d and d['join_mode'] not in ('open','invite_only')):c.close();return self.out(400,{'error':'invalid_fields'})
   if d:c.execute('UPDATE workspaces SET '+','.join(k+'=?' for k in d)+' WHERE id=?',(*d.values(),w['id']));c.commit()
   w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone();c.close();return self.out(200,{'workspace':wobj(w)})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/members/(\d+)',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();a=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None;t=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],m[2])).fetchone() if w else None
   if not w or not t:c.close();return self.out(404,{'error':'not_found'})
   if not a or a['role'] not in ('owner','admin') or t['role']=='owner' or (a['role']=='admin' and t['role']=='admin'):c.close();return self.out(403,{'error':'forbidden'})
   if d.get('role') not in ('admin','member','guest'):c.close();return self.out(400,{'error':'invalid_role'})
   c.execute('UPDATE memberships SET role=? WHERE workspace_id=? AND user_id=?',(d['role'],w['id'],m[2]));c.commit();c.close();return self.out(200,{'member':{'user_id':int(m[2]),'role':d['role']}})
  return self.out(404,{'error':'not_found'})
 def do_DELETE(self):
  p=urlparse(self.path).path;u=self.auth()
  if not u:return self.out(401,{'error':'unauthorized'})
  m=re.fullmatch(r'/api/messages/(\d+)/pin',p)
  if m:
   c=db();c.execute('DELETE FROM pins WHERE message_id=?',(m[1],));c.commit();c.close();return self.out(200,{'unpinned':True})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations/([^/]+)',p)
  if m:
   c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();a=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not a or a['role'] not in ('owner','admin'):c.close();return self.out(403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET revoked=1 WHERE workspace_id=? AND code=?',(w['id'],m[2]));c.commit();c.close();return self.out(200,{'deleted':True})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',p)
  if m:
   c=db();g=c.execute('SELECT * FROM groups WHERE handle=?',(m[2],)).fetchone();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone();a=c.execute('SELECT role FROM memberships WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not a:c.close();return self.out(403,{'error':'forbidden'})
   if not g:c.close();return self.out(200,{'deleted':True})
   if g['creator_id']!=u['id'] and a['role']!='owner':c.close();return self.out(403,{'error':'forbidden'})
   c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],));c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit();c.close();return self.out(200,{'deleted':True})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',p)
  if m:
   c=db();c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m[1],u['id'],unquote(m[2])));msgch=c.execute('SELECT channel_id FROM messages WHERE id=?',(m[1],)).fetchone();emit_event(c,msgch['channel_id'],'reaction.removed',{'message_id':int(m[1]),'emoji':unquote(m[2])});c.commit();rs=c.execute('SELECT emoji,COUNT(*) count,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(m[1],)).fetchall();c.close();return self.out(200,{'reactions':[{'emoji':x['emoji'],'count':x['count'],'user_ids':[int(z) for z in x['ids'].split(',')]} for x in rs]})
  m=re.fullmatch(r'/api/messages/(\d+)',p)
  if m:
   c=db();r=c.execute('SELECT * FROM messages WHERE id=?',(m[1],)).fetchone()
   if not r:c.close();return self.out(404,{'error':'not_found'})
   owner=c.execute('SELECT w.owner_id FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE ch.id=?',(r['channel_id'],)).fetchone()
   if r['author_id']!=u['id'] and (not owner or owner['owner_id']!=u['id']):c.close();return self.out(403,{'error':'forbidden'})
   c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m[1],));emit_event(c,r['channel_id'],'message.deleted',{'message_id':int(m[1])});c.commit();c.close();return self.out(200,{'deleted':True})
  return self.out(404,{'error':'not_found'})

setup()
ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
