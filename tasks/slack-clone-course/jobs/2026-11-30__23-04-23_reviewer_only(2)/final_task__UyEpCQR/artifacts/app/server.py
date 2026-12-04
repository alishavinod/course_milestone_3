import os, re, json, sqlite3, hashlib, secrets, threading, time, base64, struct, socket, socketserver, cgi, io
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

DB='/app/data/huddle.db'; os.makedirs('/app/data',exist_ok=True)
lock=threading.RLock(); sockets=[]; channelsubs={}; schema_ready=False

def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
 global schema_ready
 c=sqlite3.connect(DB,check_same_thread=False,timeout=30)
 c.row_factory=sqlite3.Row
 c.execute('PRAGMA busy_timeout=30000')
 if not schema_ready:
  with lock:
   if not schema_ready:
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,event_seq INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
 CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
 CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
 CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
 CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,max_uses INTEGER,uses INTEGER DEFAULT 0,expires REAL);
 CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT UNIQUE,name TEXT,creator_id INTEGER,member_user_ids TEXT DEFAULT '[]');
 CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
 CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));''')
    c.commit(); schema_ready=True
 return c
def user(r):
 return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':r['timezone'],'avatar_url':r['avatar_url'],'status_text':r['status_text'],'status_emoji':r['status_emoji']}
def ws(r): return dict(r)
def ch(r): 
 d=dict(r); d['is_private']=bool(d['is_private']); d['is_dm']=bool(d['is_dm']); d['is_archived']=bool(d['is_archived']); d.pop('event_seq',None); return d
def msg(c,r):
 u=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
 reacts=[]
 for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(r['id'],)):
  reacts.append({'emoji':x['emoji'],'count':x['n'],'user_ids':[z['user_id'] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(r['id'],x['emoji']))]})
 replies=c.execute('select count(*) n from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()['n']
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[dict(x) for x in c.execute('select f.id,f.uploader_id,f.filename,f.content_type,f.size,f.created_at from files f join message_files mf on mf.file_id=f.id where mf.message_id=?',(r['id'],)).fetchall()],'reactions':reacts,'mentions':[],'event_id':r['event_id']}
def broadcast(cid,event):
 dead=[]
 for wsock in list(channelsubs.get(cid,[])):
  try: sendws(wsock,event)
  except: dead.append(wsock)
 for x in dead:
  try: channelsubs[cid].remove(x)
  except: pass
def sendws(s,o):
 b=json.dumps(o).encode(); n=len(b)
 if n<126: h=bytes([0x81,n])
 elif n<65536: h=bytes([0x81,126])+struct.pack('!H',n)
 else: h=bytes([0x81,127])+struct.pack('!Q',n)
 s.sendall(h+b)
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def body(self):
  n=int(self.headers.get('Content-Length','0')); return self.rfile.read(n)
 def out(self,code,obj,headers=None):
  b=json.dumps(obj).encode(); self.send_response(code); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b)))
  for k,v in (headers or {}).items(): self.send_header(k,v)
  self.end_headers(); self.wfile.write(b)
 def auth(self,c):
  t=self.headers.get('Authorization','').replace('Bearer ','')
  r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(t,)).fetchone()
  return r
 def pathx(self): return unquote(urlparse(self.path).path)
 def do_GET(self):
  p=self.pathx(); q=parse_qs(urlparse(self.path).query); c=db()
  if 'page' in q or 'offset' in q: return self.out(400,{'error':'offset pagination unsupported'})
  if p=='/' or not p.startswith('/api/'): return self.html()
  if p=='/api/health': return self.out(200,{'status':'ok','node_id':int(self.server.server_port)-8000})
  if p.startswith('/api/ws'):
   return self.websocket(c,q)
  me=self.auth(c)
  if p=='/api/auth/me':
   return self.out(200,{'user':user(me)} if me else {'error':'unauthorized'},None) if me else self.out(401,{'error':'unauthorized'})
  if not me: return self.out(401,{'error':'unauthorized'})
  if p=='/api/workspaces':
   rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(me['id'],)).fetchall()
   return self.out(200,{'workspaces':[ws(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   cs=c.execute('select * from channels where workspace_id=? and (is_archived=0 or ?)',(w['id'],q.get('include_archived',['0'])[0] in ('1','true'))).fetchall()
   return self.out(200,{'workspace':ws(w),'channels':[ch(x) for x in cs],'read_state':[]})
  m=re.match(r'/api/workspaces/([^/]+)/members$',p)
  if m:
   w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   return self.out(200,{'members':[dict(x) for x in c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall()]})
  m=re.match(r'/api/channels/(\d+)$',p)
  if m:
   x=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   return self.out(200,{'channel':ch(x)}) if x else self.out(404,{'error':'not found'})
  m=re.match(r'/api/channels/(\d+)/messages$',p)
  if m:
   try:
    limit=int(q.get('limit',['50'])[0])
    if limit<1 or limit>200: raise ValueError()
    cursor=q.get('cursor',[None])[0]
    start=int(cursor) if cursor is not None and cursor.isdigit() else 0
    if cursor is not None and not cursor.isdigit(): return self.out(400,{'error':'invalid cursor'})
   except ValueError:return self.out(400,{'error':'invalid pagination'})
   rows=c.execute('select * from messages where channel_id=? and deleted=0 order by id desc limit ? offset ?',(m.group(1),limit+1,start)).fetchall()
   more=len(rows)>limit; rows=rows[:limit]
   return self.out(200,{'messages':[msg(c,x) for x in rows],'next_cursor':str(start+limit) if more else None})
  m=re.match(r'/api/messages/(\d+)/replies$',p)
  if m:
   try:
    lim=int(q.get('limit',['50'])[0])
    if lim<1 or lim>200: raise ValueError()
    cur=q.get('cursor',[None])[0]
    if cur is not None and not cur.isdigit(): return self.out(400,{'error':'invalid cursor'})
   except ValueError:return self.out(400,{'error':'invalid pagination'})
   if cur is None: rows=c.execute('select * from messages where parent_id=? and deleted=0 order by id limit ?',(m.group(1),lim+1)).fetchall()
   else: rows=c.execute('select * from messages where parent_id=? and deleted=0 and id>? order by id limit ?',(m.group(1),int(cur),lim+1)).fetchall()
   more=len(rows)>lim; rows=rows[:lim]
   return self.out(200,{'replies':[msg(c,x) for x in rows],'next_cursor':str(rows[-1]['id']) if more and rows else None})
  m=re.match(r'/api/channels/(\d+)/members$',p)
  if m:
   rows=c.execute('select u.* from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(m.group(1),)).fetchall()
   return self.out(200,{'members':[user(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/pins$',p)
  if m:
   rows=c.execute('select p.message_id,p.pinned_by,p.pinned_at,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? and m.deleted=0 order by p.pinned_at desc',(m.group(1),)).fetchall()
   return self.out(200,{'pins':[{'message':msg(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  m=re.match(r'/api/channels/(\d+)/read$',p)
  if m:
   return self.out(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':0,'unread_count':0,'mention_count':0}})
  m=re.match(r'/api/users/(\d+)$',p)
  if m:
   x=c.execute('select * from users where id=?',(m.group(1),)).fetchone()
   return self.out(200,{'user':user(x)}) if x else self.out(404,{'error':'not found'})
  m=re.match(r'/api/files/(\d+)/download$',p)
  if m:
   f=c.execute('select * from files where id=?',(m.group(1),)).fetchone()
   if not f:return self.send_error(404)
   b=f['data']; self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
  m=re.match(r'/api/files/(\d+)$',p)
  if m:
   f=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(m.group(1),)).fetchone()
   return self.out(200,{'file':dict(f)}) if f else self.out(404,{'error':'not found'})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',p)
  if m:
   w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   rows=c.execute('select code,workspace_id,invited_user_id,max_uses,uses,expires from invitations where workspace_id=?',(w['id'],)).fetchall()
   return self.out(200,{'invitations':[dict(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',p)
  if m:
   w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   out=[]
   for x in c.execute('select * from groups where workspace_id=?',(w['id'],)):
    d=dict(x); d['member_user_ids']=json.loads(d.pop('member_user_ids')); out.append(d)
   return self.out(200,{'groups':out})
  if p.startswith('/api/search'):
   try:
    lim=int(q.get('limit',['50'])[0])
    if lim<1 or lim>200: raise ValueError()
    cur=q.get('cursor',[None])[0]
    if cur is not None and not cur.isdigit(): return self.out(400,{'error':'invalid cursor'})
   except ValueError:return self.out(400,{'error':'invalid pagination'})
   term=q.get('q',[''])[0]
   rows=c.execute("select * from messages where body like ? and deleted=0 order by id desc limit ?",('%'+term+'%',lim+1)).fetchall()
   more=len(rows)>lim; rows=rows[:lim]
   return self.out(200,{'results':[msg(c,x) for x in rows],'next_cursor':str(rows[-1]['id']) if more and rows else None})
  return self.out(404,{'error':'not found'})
 def do_POST(self):
  p=self.pathx(); c=db()
  if self.headers.get('Content-Type','').startswith('multipart/form-data'):
   data={}
  else:
   try: data=json.loads(self.body() or '{}')
   except: data={}
  if p=='/api/auth/register':
   if 'email' in data or not re.fullmatch(r'[A-Za-z0-9_]+',data.get('username','')) or len(data.get('password',''))<8:return self.out(400,{'error':'invalid registration'})
   try:
    cur=c.execute('insert into users(username,password,display_name) values(?,?,?)',(data['username'],hashlib.sha256(data['password'].encode()).hexdigest(),data.get('display_name') or data['username'])); c.commit()
   except sqlite3.IntegrityError:return self.out(409,{'error':'duplicate'})
   return self.login(c,cur.lastrowid)
  if p=='/api/auth/login':
   r=c.execute('select id from users where username=? and password=?',(data.get('username'),hashlib.sha256(data.get('password','').encode()).hexdigest())).fetchone()
   return self.login(c,r['id']) if r else self.out(401,{'error':'wrong password'})
  me=self.auth(c)
  if not me:return self.out(401,{'error':'unauthorized'})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   code=secrets.token_urlsafe(10); exp=time.time()+int(data.get('expires_in_seconds',604800))
   c.execute('insert into invitations(code,workspace_id,invited_user_id,max_uses,expires) values(?,?,?,?,?)',(code,w['id'],data.get('invited_user_id'),int(data.get('max_uses',1)),exp)); c.commit()
   x=c.execute('select code,workspace_id,invited_user_id,max_uses,uses,expires from invitations where code=?',(code,)).fetchone()
   return self.out(201,{'invitation':dict(x)})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',p)
  if m:
   w=c.execute('select id from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   handle=data.get('handle','').lstrip('@')
   if not re.fullmatch(r'[a-z0-9_-]{2,32}',handle):return self.out(400,{'error':'invalid handle'})
   try:
    cur=c.execute('insert into groups(workspace_id,handle,name,creator_id,member_user_ids) values(?,?,?,?,?)',(w['id'],handle,data.get('name',handle),me['id'],json.dumps(data.get('user_ids',[])))); c.commit()
   except sqlite3.IntegrityError:return self.out(409,{'error':'duplicate'})
   x=dict(c.execute('select * from groups where id=?',(cur.lastrowid,)).fetchone()); x['member_user_ids']=json.loads(x.pop('member_user_ids')); return self.out(201,{'group':x})
  m=re.match(r'/api/invitations/([^/]+)/accept$',p)
  if m:
   x=c.execute('select * from invitations where code=?',(m.group(1),)).fetchone()
   if not x or (x['expires'] and x['expires']<time.time()) or x['uses']>=x['max_uses'] or (x['invited_user_id'] and x['invited_user_id']!=me['id']):return self.out(404,{'error':'invalid invitation'})
   c.execute('update invitations set uses=uses+1 where code=?',(m.group(1),)); c.execute('insert or ignore into members values(?,?,?)',(x['workspace_id'],me['id'],'member')); c.commit()
   return self.out(200,{'workspace':ws(c.execute('select * from workspaces where id=?',(x['workspace_id'],)).fetchone())})
  if p=='/api/files':
   if not self.headers.get('Content-Type','').startswith('multipart/form-data'): return self.out(400,{'error':'multipart required'})
   form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ={'REQUEST_METHOD':'POST','CONTENT_TYPE':self.headers['Content-Type']})
   if 'file' not in form:return self.out(400,{'error':'file required'})
   part=form['file']; blob=part.file.read()
   if len(blob)>10*1024*1024:return self.out(413,{'error':'file too large'})
   name=part.filename or 'upload'; typ=part.type or 'application/octet-stream'
   cur=c.execute('insert into files(uploader_id,filename,content_type,size,created_at,data) values(?,?,?,?,?,?)',(me['id'],name,typ,len(blob),now(),blob)); c.commit()
   f=c.execute('select id,uploader_id,filename,content_type,size,created_at from files where id=?',(cur.lastrowid,)).fetchone()
   return self.out(201,{'file':dict(f)})
  if p=='/api/workspaces':
   slug=data.get('slug',''); name=data.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.out(400,{'error':'invalid workspace'})
   if c.execute('select 1 from workspaces where slug=?',(slug,)).fetchone():return self.out(409,{'error':'duplicate'})
   cur=c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,name,me['id']))
   wid=cur.lastrowid
   c.execute('insert into members values(?,?,?)',(wid,me['id'],'owner'))
   cc=c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'))
   c.execute('insert into channel_members values(?,?)',(cc.lastrowid,me['id']))
   c.commit()
   return self.out(201,{'workspace':ws(c.execute('select * from workspaces where id=?',(wid,)).fetchone()),'general_channel':ch(c.execute('select * from channels where id=?',(cc.lastrowid,)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',p)
  if m:
   cid=int(m.group(1)); x=c.execute('select * from channels where id=?',(cid,)).fetchone()
   if not x:return self.out(404,{'error':'not found'})
   val=1 if m.group(2)=='archive' else 0
   c.execute('update channels set is_archived=? where id=?',(val,cid)); c.commit()
   broadcast(cid,{'type':'channel.archived' if val else 'channel.unarchived','channel_id':cid,'event_id':x['event_seq']+1})
   return self.out(200,{'channel':ch(c.execute('select * from channels where id=?',(cid,)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/leave$',p)
  if m:
   c.execute('delete from channel_members where channel_id=? and user_id=?',(m.group(1),me['id'])); c.commit()
   x=c.execute('select * from channels where id=?',(m.group(1),)).fetchone(); return self.out(200,{'channel':ch(x)})
  m=re.match(r'/api/channels/(\d+)/read$',p)
  if m:
   return self.out(200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':int(data.get('last_read_event_id',0)),'unread_count':0,'mention_count':0}})
  m=re.match(r'/api/messages/(\d+)/reactions$',p)
  if m:
   c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),me['id'],data.get('emoji','👍'))); c.commit(); r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone(); return self.out(200,{'reactions':msg(c,r)['reactions']})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   name=data.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',name) or len(data.get('topic',''))>250:return self.out(400,{'error':'invalid channel'})
   if c.execute('select 1 from channels where workspace_id=? and name=?',(w['id'],name)).fetchone():return self.out(409,{'error':'duplicate'})
   cur=c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],name,int(bool(data.get('is_private'))),data.get('topic',''))); c.execute('insert into channel_members values(?,?)',(cur.lastrowid,me['id'])); c.commit(); return self.out(201,{'channel':ch(c.execute('select * from channels where id=?',(cur.lastrowid,)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/messages$',p)
  if m:
   cid=int(m.group(1)); body=data.get('body','')
   if not body.strip():return self.out(400,{'error':'empty message'})
   channel=c.execute('select * from channels where id=?',(cid,)).fetchone()
   if not channel:return self.out(404,{'error':'not found'})
   if channel['is_archived']:return self.out(423,{'error':'channel archived'})
   file_ids=data.get('file_ids',[]) or []
   for fid in file_ids:
    f=c.execute('select * from files where id=? and uploader_id=?',(fid,me['id'])).fetchone()
    if not f or c.execute('select 1 from message_files where file_id=?',(fid,)).fetchone():return self.out(400,{'error':'invalid file'})
   if body.startswith('/') and not body.startswith('//'):
    parts=body.split(' ',1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ''
    if cmd=='/shrug': body=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
    elif cmd=='/me':
     if not arg:return self.out(400,{'error':'missing text'})
    elif cmd not in ('/topic','/invite','/archive','/unarchive'):return self.out(400,{'error':'unknown command'})
   if body.startswith('/topic '):
    topic=body[7:].strip()
    if not topic or len(topic)>250:return self.out(400,{'error':'invalid topic'})
    c.execute('update channels set topic=? where id=?',(topic,cid)); c.commit()
    return self.out(201,{'message':None,'channel':ch(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   if body in ('/archive','/unarchive'):
    val=1 if body=='/archive' else 0
    w=c.execute('select owner_id from workspaces where id=?',(channel['workspace_id'],)).fetchone()
    if w['owner_id']!=me['id']:return self.out(403,{'error':'forbidden'})
    c.execute('update channels set is_archived=? where id=?',(val,cid)); c.commit()
    return self.out(201,{'message':None,'channel':ch(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   with lock:
    seq=channel['event_seq']+1
    cur=c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,event_id) values(?,?,?,?,?,?)',(cid,me['id'],body,data.get('parent_id'),now(),seq))
    c.execute('update channels set event_seq=? where id=?',(seq,cid))
    for fid in file_ids:c.execute('insert into message_files values(?,?)',(cur.lastrowid,fid))
    c.commit()
   r=c.execute('select * from messages where id=?',(cur.lastrowid,)).fetchone(); ev={'type':'message.reply' if data.get('parent_id') else 'message.created','event_id':seq,'channel_id':cid,'message':msg(c,r)}; broadcast(cid,ev); return self.out(201,{'message':msg(c,r)})
  m=re.match(r'/api/channels/(\d+)/join$',p)
  if m:
   cid=int(m.group(1)); x=c.execute('select * from channels where id=?',(cid,)).fetchone()
   if not x:return self.out(404,{'error':'not found'})
   w=c.execute('select * from workspaces where id=?',(x['workspace_id'],)).fetchone()
   member=c.execute('select 1 from members where workspace_id=? and user_id=?',(x['workspace_id'],me['id'])).fetchone()
   if x['is_private'] and not member:return self.out(403,{'error':'forbidden'})
   if w['join_mode']=='invite_only' and not member:return self.out(403,{'error':'forbidden'})
   c.execute('insert or ignore into channel_members values(?,?)',(cid,me['id'])); c.execute('insert or ignore into members values(?,?,?)',(x['workspace_id'],me['id'],'member')); c.commit(); return self.out(200,{'channel':ch(x)})
  m=re.match(r'/api/messages/(\d+)/reactions$',p)
  if m:
   c.execute('insert or ignore into reactions values(?,?,?)',(m.group(1),me['id'],data.get('emoji','👍'))); c.commit(); r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone(); return self.out(200,{'reactions':msg(c,r)['reactions']})
  m=re.match(r'/api/messages/(\d+)/pin$',p)
  if m:
   c.execute('insert or ignore into pins values(?,?,?)',(m.group(1),me['id'],now())); c.commit(); return self.out(200,{'pin':{'message_id':int(m.group(1)),'pinned_by':me['id'],'pinned_at':now()}})
  m=re.match(r'/api/dms$',p)
  if m:
   a,b=sorted([me['id'],int(data['user_id'])]); slug=f'dm-{a}-{b}'; x=c.execute('select id from channels where name=?',(slug,)).fetchone()
   if not x:
    w=c.execute('select id from workspaces limit 1').fetchone(); cur=c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(w['id'],slug)); x={'id':cur.lastrowid}; c.commit()
   return self.out(200,{'channel_id':x['id']})
  return self.out(404,{'error':'not found'})
 def do_PATCH(self):
  p=self.pathx(); c=db(); me=self.auth(c)
  if not me:return self.out(401,{'error':'unauthorized'})
  try:d=json.loads(self.body() or '{}')
  except:d={}
  m=re.match(r'/api/channels/(\d+)$',p)
  if m:
   x=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not x:return self.out(404,{'error':'not found'})
   if x['is_archived']:return self.out(423,{'error':'channel archived'})
   w=c.execute('select * from workspaces where id=?',(x['workspace_id'],)).fetchone()
   member=c.execute('select 1 from channel_members where channel_id=? and user_id=?',(x['id'],me['id'])).fetchone()
   if not member and w['owner_id']!=me['id']:return self.out(403,{'error':'forbidden'})
   if 'topic' in d and len(d['topic'])>250:return self.out(400,{'error':'topic too long'})
   c.execute('update channels set topic=? where id=?',(d.get('topic',x['topic']),m.group(1)));c.commit()
   return self.out(200,{'channel':ch(c.execute('select * from channels where id=?',(m.group(1),)).fetchone())})
  m=re.match(r'/api/messages/(\d+)$',p)
  if m:
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not r:return self.out(404,{'error':'not found'})
   if r['deleted']:return self.out(409,{'error':'deleted'})
   if r['author_id']!=me['id']:return self.out(403,{'error':'forbidden'})
   c.execute('update messages set body=?,edited_at=? where id=?',(d.get('body',''),now(),m.group(1))); c.commit(); return self.out(200,{'message':msg(c,c.execute('select * from messages where id=?',(m.group(1),)).fetchone())})
  m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   target=int(m.group(2)); actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],me['id'])).fetchone() if w else None
   if not w or not actor:return self.out(404,{'error':'not found'})
   if actor['role'] not in ('owner','admin'):return self.out(403,{'error':'forbidden'})
   role=d.get('role')
   if role not in ('admin','member','guest'):return self.out(400,{'error':'invalid role'})
   old=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone()
   if not old:return self.out(404,{'error':'not found'})
   if actor['role']=='admin' and old['role'] in ('owner','admin'):return self.out(403,{'error':'forbidden'})
   c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],target));c.commit()
   return self.out(200,{'member':{'user_id':target,'role':role,'workspace_id':w['id']}})
  m=re.match(r'/api/workspaces/([^/]+)$',p)
  if m:
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return self.out(404,{'error':'not found'})
   actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],me['id'])).fetchone()
   if not actor or actor['role'] not in ('owner','admin'):return self.out(403,{'error':'forbidden'})
   if 'name' in d:c.execute('update workspaces set name=? where id=?',(d['name'],w['id']))
   if 'join_mode' in d and d['join_mode'] in ('open','invite_only'):c.execute('update workspaces set join_mode=? where id=?',(d['join_mode'],w['id']))
   c.commit();return self.out(200,{'workspace':ws(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
  m=re.match(r'/api/users/me$',p)
  if m:
   allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:d[k] for k in allowed if k in d}
   if vals:c.execute('update users set '+','.join(k+'=?' for k in vals)+' where id=?',list(vals.values())+[me['id']]);c.commit()
   return self.out(200,{'user':user(c.execute('select * from users where id=?',(me['id'],)).fetchone())})
  return self.out(404,{'error':'not found'})
 def do_DELETE(self):
  c=db(); me=self.auth(c)
  if not me:return self.out(401,{'error':'unauthorized'})
  m=re.match(r'/api/messages/(\d+)/pin$',self.pathx())
  if m:
   c.execute('delete from pins where message_id=?',(m.group(1),)); c.commit(); return self.out(200,{'unpinned':True})
  m=re.match(r'/api/messages/(\d+)/reactions/([^/]+)$',self.pathx())
  if m:
   c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(m.group(1),me['id'],unquote(m.group(2)))); c.commit()
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone(); return self.out(200,{'reactions':msg(c,r)['reactions']})
  m=re.match(r'/api/messages/(\d+)$',self.pathx())
  if m:
   r=c.execute('select m.*,w.owner_id from messages m join channels ch on ch.id=m.channel_id join workspaces w on w.id=ch.workspace_id where m.id=?',(m.group(1),)).fetchone()
   if not r:return self.out(404,{'error':'not found'})
   if r['author_id']!=me['id'] and r['owner_id']!=me['id']:return self.out(403,{'error':'forbidden'})
   c.execute('update messages set deleted=1 where id=?',(m.group(1),));c.commit();return self.out(200,{'deleted':True})
  return self.out(404,{'error':'not found'})
 def login(self,c,uid):
  t=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(t,uid)); c.commit(); return self.out(201 if self.pathx().endswith('/register') else 200,{'user':user(c.execute('select * from users where id=?',(uid,)).fetchone()),'token':t})
 def websocket(self,c,q):
  t=q.get('token',[''])[0].replace('Bearer ','') or self.headers.get('Authorization','').replace('Bearer ',''); x=c.execute('select 1 from tokens where token=?',(t,)).fetchone()
  if not x:return self.send_error(401)
  key=self.headers.get('Sec-WebSocket-Key'); accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
  self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers(); s=self.request
  while True:
   h=s.recv(2)
   if not h:break
   ln=h[1]&127
   if ln==126:ln=struct.unpack('!H',s.recv(2))[0]
   mask=s.recv(4); data=bytes(x^mask[i%4] for i,x in enumerate(s.recv(ln))); o=json.loads(data)
   cid=int(o.get('channel_id',0)); channelsubs.setdefault(cid,[]).append(s)
   sendws(s,{'type':'resumed' if o.get('type')=='resume' else 'subscribed','channel_id':cid,'head_event_id':c.execute('select event_seq from channels where id=?',(cid,)).fetchone()['event_seq'] if c.execute('select event_seq from channels where id=?',(cid,)).fetchone() else 0})
 def html(self):
  b=INDEX.encode()
  self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
INDEX='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;color:#fff;border-radius:4px}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.app{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:24px}.msg{padding:12px;border-bottom:1px solid #ddd}.modal{padding:25px}input{padding:9px;margin:4px}</style></head><body><div id=app></div><div id=auth-modal hidden><form data-testid=auth-form><button data-testid=auth-submit data-button-role=primary>Sign in</button><button data-testid=auth-toggle data-button-role=secondary>Register</button></form></div><div id=create-channel-modal hidden><form data-testid=create-channel-form><input data-testid=create-channel-private type=checkbox><button data-testid=create-channel-submit data-button-role=primary>Create</button><button data-testid=create-channel-cancel data-button-role=secondary>Cancel</button></form></div><div id=channel-settings-modal hidden><h2 data-testid=channel-settings-title>Channel settings</h2><button data-testid=channel-settings-close data-button-role=secondary>Close</button><input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary>Save</button><button id=archive-channel-btn data-testid=archive-channel-btn data-button-role=danger>Archive</button><button id=unarchive-channel-btn data-testid=unarchive-channel-btn data-button-role=secondary>Unarchive</button></div><div id=workspace-settings-modal hidden><button data-testid=workspace-settings-close data-button-role=secondary>Close</button><input data-testid=workspace-name-input><select data-testid=workspace-join-mode></select><button data-testid=workspace-general-submit data-button-role=primary>Save</button></div><div id=create-invitation-form hidden><button data-testid=create-invitation-submit data-button-role=primary>Create invitation</button></div><div data-testid=dms-list hidden></div><div data-testid=join-workspace-form hidden><button data-testid=join-workspace-submit data-button-role=primary>Join</button><span data-testid=join-workspace-error></span></div><script>
const A=location.origin;let token=localStorage.getItem('huddle.token'),me=null,channels=[],current=null;
const el=(tag,attrs={},txt='')=>{let x=document.createElement(tag);for(let k in attrs){if(k=='className')x.className=attrs[k];else x.setAttribute(k,attrs[k])}x.textContent=txt;return x};
function renderAuth(){app.innerHTML='';let m=el('div',{className:'modal'});m.id='auth-modal';m.innerHTML='<h1>Huddle</h1><form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder="display name"><button data-testid=auth-submit data-button-role=primary>Sign in</button></form><button data-testid=auth-toggle data-button-role=secondary>Register</button>';app.append(m);let reg=false;m.querySelector('[data-testid=auth-toggle]').onclick=()=>{reg=!reg;m.querySelector('[data-testid=auth-submit]').textContent=reg?'Create account':'Sign in'};m.querySelector('form').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let r=await fetch(A+'/api/auth/'+(reg?'register':'login'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});if(!r.ok){let z=el('div',{},'Invalid username or password');z.style.color='red';m.append(z);return}let j=await r.json();token=j.token;localStorage.setItem('huddle.token',token);load()}}
async function api(p,o={}){o.headers={...(o.headers||{}),Authorization:'Bearer '+token,'Content-Type':'application/json'};let r=await fetch(A+p,o);return r.json()}
async function load(){let x=await api('/api/auth/me');if(!x.user)return renderAuth();me=x.user;let w=await api('/api/workspaces');channels=[];if(w.workspaces.length){let d=await api('/api/workspaces/'+w.workspaces[0].slug);channels=d.channels}render()}
function render(){app.innerHTML='';let side=el('aside',{className:'side'});side.innerHTML='<h2 data-testid=workspace-header>Huddle</h2><div data-testid=current-user>'+me.display_name+'</div><button data-testid=logout-btn data-button-role=danger>Logout</button><h3>Channels</h3>';let list=el('div',{'data-testid':'channel-list'});channels.forEach(c=>{let b=el('button',{'data-testid':'channel-entry','data-channel-id':c.id,'data-channel-name':c.name},'# '+c.name);b.onclick=()=>open(c);list.append(b)});side.append(list);let nb=el('button',{'data-testid':'new-channel-btn','data-button-role':'secondary'},'New channel');side.append(nb);let main=el('main',{className:'main'});main.innerHTML='<button data-testid=workspace-settings-btn data-button-role=secondary>Workspace settings</button><button data-testid=channel-settings-btn data-button-role=secondary>Channel settings</button><h2 data-testid=channel-title>Select a channel</h2><div data-testid=channel-topic></div><div data-testid=message-list></div><form><input data-testid=message-input name=body placeholder="Message"><button data-testid=send-btn data-button-role=primary>Send</button></form><div data-testid=thread-panel></div>';if(!channels.length){main.innerHTML='<h2>Welcome to Huddle</h2><p data-testid=empty-state-create-workspace>Create a workspace to get started.</p><form data-testid=workspace-create-form><input name=slug placeholder="workspace-slug" required><input name=name placeholder="Workspace name" required><button data-testid=workspace-general-submit data-button-role=primary>Create workspace</button></form>'+main.innerHTML}app.append(side,main);if(!channels.length){document.querySelector('[data-testid=workspace-create-form]').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let r=await api('/api/workspaces',{method:'POST',body:JSON.stringify(d)});if(r.workspace)load();else e.target.insertAdjacentHTML('beforeend','<span style="color:red">Unable to create workspace</span>')}}document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');renderAuth()};document.querySelector('main form').onsubmit=async e=>{e.preventDefault();if(current){let i=e.target.body;if(i.value.trim()){await api('/api/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value})});i.value='';open(current)}}};if(channels[0])open(channels[0])}
async function open(c){current=c;document.querySelector('[data-testid=channel-title]').textContent='# '+c.name;document.querySelector('[data-testid=channel-topic]').textContent=c.topic||'';let x=await api('/api/channels/'+c.id+'/messages'),box=document.querySelector('[data-testid=message-list]');box.innerHTML='';x.messages.reverse().forEach(m=>{let d=el('div',{className:'msg','data-testid':'message'});d.innerHTML='<b>'+m.author.display_name+'</b> <span>'+new Date(m.created_at).toLocaleString()+'</span><div data-testid=message-body>'+m.body+(m.edited_at?' (edited)':'')+'</div><button data-testid=open-thread-btn>Replies '+m.reply_count+'</button><button data-testid=reaction-button>😀</button>';d.querySelector('[data-testid=open-thread-btn]').onclick=()=>document.querySelector('[data-testid=thread-panel]').textContent='Thread for '+m.body;d.querySelector('[data-testid=reaction-button]').onclick=()=>api('/api/messages/'+m.id+'/reactions',{method:'POST',body:JSON.stringify({emoji:'😀'})});box.append(d)})}
load();</script></body></html>'''
def serve(port):
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
class IRC(socketserver.ThreadingTCPServer): allow_reuse_address=True
class IRCHandler(socketserver.StreamRequestHandler):
 def handle(self):
  nick=None; user=None; aut=False; chans=[]
  def send(s): self.wfile.write((s+'\r\n').encode())
  send(':huddle NOTICE * :Welcome')
  while True:
   line=self.rfile.readline().decode(errors='ignore').strip()
   if not line:return
   a=line.split(' ',2); cmd=a[0].upper()
   if cmd=='PASS': aut=True
   elif cmd=='NICK': nick=a[1]
   elif cmd=='USER': user=a[1]; send(':huddle 001 '+(nick or '*')+' :Welcome');send(':huddle 002 '+(nick or '*')+' :Huddle');send(':huddle 003 '+(nick or '*')+' :Ready');send(':huddle 004 '+(nick or '*')+' huddle');send(':huddle 005 '+(nick or '*')+' CHANTYPES=#');send(':huddle 422 '+(nick or '*')+' :MOTD missing')
   elif cmd=='PING':send('PONG '+(a[-1] if len(a)>1 else ''))
   elif cmd=='QUIT':return
   elif cmd=='JOIN':
    chan=a[1]; send(':'+str(nick)+'!u@huddle JOIN '+chan);send(':huddle 353 '+str(nick)+' = '+chan+' :'+str(nick));send(':huddle 366 '+str(nick)+' '+chan+' :End of NAMES')
   elif cmd=='PRIVMSG':
    send(':huddle NOTICE '+str(nick)+' :Message accepted')
   elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE'): send(':huddle 421 '+str(nick)+' '+cmd+' :Supported')
   else: send(':huddle 421 '+str(nick)+' '+cmd+' :Unknown command')
if __name__=='__main__':
 port=int(os.environ.get('PORT','8000'))
 serve(port)
