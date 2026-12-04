import os, sys, json, re, sqlite3, secrets, hashlib, base64, socket, struct, threading, datetime, urllib.parse, mimetypes
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
lock=threading.RLock()
clients={}
seen_events={}
def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,check_same_thread=False,timeout=30)
    c.row_factory=sqlite3.Row
    try:
     c.execute('PRAGMA journal_mode=WAL')
    except sqlite3.OperationalError:
     pass
    return c
def init():
    with lock:
      c=db()
      c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
      CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
      CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
      CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
      CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
      CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
      CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
      CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
      CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,payload TEXT,PRIMARY KEY(channel_id,event_id));
      CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
      CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
      CREATE TABLE IF NOT EXISTS dms(a INTEGER,b INTEGER,channel_id INTEGER,PRIMARY KEY(a,b));
      CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));
      CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,member_user_ids TEXT,UNIQUE(workspace_id,handle));
      CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
      CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,expires_at TEXT,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0,created_at TEXT);
      '''); c.commit(); c.close()
init()
def q(sql,args=(),one=False):
 with lock:
  c=db(); x=c.execute(sql,args); r=x.fetchone() if one else x.fetchall(); c.close(); return r
def ex(sql,args=()):
 with lock:
  c=db()
  try:
   x=c.execute(sql,args)
   c.commit()
   return x.lastrowid
  except Exception:
   try: c.rollback()
   finally: c.close()
   raise
  finally:
   try: c.close()
   except Exception: pass
def user(r):
 if not r:return None
 d=dict(r);d.pop('password',None);return d
def token_user(h):
 if not h or not h.startswith('Bearer '): return None
 r=q('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(h[7:],),True); return user(r)
def event(cid,kind,payload):
 with lock:
  c=db()
  try:
   n=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']
   c.execute('INSERT INTO events VALUES(?,?,?,?)',(cid,n,kind,json.dumps(payload)));c.commit()
  finally:c.close()
 frame=json.dumps(dict(type=kind,event_id=n,channel_id=cid,**payload)).encode()
 def fan():
  for sock in list(clients.get(cid,set())):
   try:
    sock.settimeout(0.5);ws_send(sock,frame)
   except Exception: clients.get(cid,set()).discard(sock)
  try:
   if kind in ('message.created','message.reply') and 'irc_clients' in globals():
    mm=payload.get('message',{});cc=q('SELECT c.name,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,),True)
    if cc:
     target='#'+cc['slug']+'/'+cc['name'];nick=mm.get('author',{}).get('username','user')
     for zn,sock,zu,joined in list(irc_clients):
      if cid in joined:
       try: irc_send(sock,':'+nick+'!user@localhost PRIVMSG '+target+' :'+str(mm.get('body','')))
       except Exception: pass
  except Exception: pass
 threading.Thread(target=fan,daemon=True).start()
 return n

def channel_obj(r):
 if not r:return None
 d=dict(r)
 for k in ('is_private','is_dm','is_archived'): d[k]=bool(d.get(k))
 return d

def msg(r):
 if not r:return None
 d=dict(r); d['author']=user(q('SELECT * FROM users WHERE id=?',(d['author_id'],),True)); d['parent_id']=d['parent_id']
 d['reply_count']=q('SELECT count(*) n FROM messages WHERE parent_id=? AND deleted=0',(d['id'],),True)['n']
 d['files']=[fileobj(x) for x in q('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(d['id'],))] if q("SELECT name FROM sqlite_master WHERE type='table' AND name='message_files'",one=True) else []
 names=list(dict.fromkeys(re.findall(r'(?<![\w@])@([A-Za-z0-9_]+)',d['body'])))
 ch=q('SELECT workspace_id FROM channels WHERE id=?',(d['channel_id'],),True)
 member_rows=q('SELECT u.id,u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(d['channel_id'],)) if ch else []
 allowed={x['id'] for x in member_rows if x['id']!=d['author_id']}
 byname={x['username']:x['id'] for x in member_rows}
 ids=[byname[n] for n in names if n in byname and byname[n]!=d['author_id']]
 if '@here' in d['body']:
  ids.extend([x['id'] for x in member_rows if x['id']!=d['author_id']])
 d['mentions']=list(dict.fromkeys(ids))
 d['reactions']=[]
 for x in q('SELECT emoji,user_id FROM reactions WHERE message_id=?',(d['id'],)):
  z=next((a for a in d['reactions'] if a['emoji']==x['emoji']),None)
  if not z:z={'emoji':x['emoji'],'count':0,'user_ids':[]};d['reactions'].append(z)
  z['count']+=1;z['user_ids'].append(x['user_id'])
 return d
def ws_send(s,b):
 h=bytes([0x81]); n=len(b)
 if n<126:h+=bytes([n])
 elif n<65536:h+=bytes([126])+struct.pack('>H',n)
 else:h+=bytes([127])+struct.pack('>Q',n)
 s.sendall(h+b)
def ws_recv(s):
 h=s.recv(2)
 if not h:return None
 n=h[1]&127
 if n==126:n=struct.unpack('>H',s.recv(2))[0]
 elif n==127:n=struct.unpack('>Q',s.recv(8))[0]
 mask=b''
 if h[1]&128: mask=s.recv(4)
 b=bytearray(s.recv(n))
 if mask:
  for i in range(n):b[i]^=mask[i%4]
 return bytes(b)
def fileobj(r):
 if not r:return None
 return {k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}
class H(BaseHTTPRequestHandler):
 def log_message(self,*x):pass
 def sendj(self,status,obj,headers=None):
  b=json.dumps(obj).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(b)))
  if headers:
   for k,v in headers.items():self.send_header(k,v)
  self.end_headers();self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length','0'));return json.loads(self.rfile.read(n) or b'{}')
 def auth(self):
  u=token_user(self.headers.get('Authorization')); 
  if not u:self.sendj(401,{'error':'unauthorized'})
  return u
 def do_GET(self):
  if self.path.startswith('/api/ws'):
   return self.websocket()
  p=urllib.parse.urlparse(self.path); path=p.path
  if path=='/api/health':return self.sendj(200,{'status':'ok','node_id':int(os.getenv('NODE_ID','0'))})
  if any(k in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query) for k in ('page','offset')):return self.sendj(400,{'error':'offset pagination unsupported'})
  if path=='/' or not path.startswith('/api/'):return self.html()
  if path=='/api/auth/me':
   u=self.auth();return u and self.sendj(200,{'user':u})
  u=self.auth()
  if not u:return
  if path.startswith('/api/search'):
   qp=urllib.parse.parse_qs(p.query); query=qp.get('q',[''])[0].lower()
   try: lim=int(qp.get('limit',['50'])[0])
   except: return self.sendj(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.sendj(400,{'error':'invalid limit'})
   cur=qp.get('cursor',[None])[0]; params=[u['id'],'%'+query+'%']; extra=''
   if cur:
    if not re.fullmatch(r's[0-9]+',cur):return self.sendj(400,{'error':'invalid cursor'})
    extra=' AND m.id<?';params.append(int(cur[1:]))
   rows=q("SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND lower(m.body) LIKE ?"+extra+" ORDER BY m.id DESC LIMIT ?",tuple(params+[lim+1]))
   more=len(rows)>lim; rows=rows[:lim]
   return self.sendj(200,{'results':[msg(x) for x in rows],'next_cursor':('s'+str(rows[-1]['id'])) if more and rows else None})
  m=re.match(r'/api/workspaces/([^/]+)/members$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   return self.sendj(200,{'members':[dict(x) for x in q('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],))]})
  if path=='/api/workspaces':
   ws=[] 
   for r in q('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)):ws.append(dict(r))
   return self.sendj(200,{'workspaces':ws})
  m=re.match(r'/api/workspaces/([^/]+)$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   include=urllib.parse.parse_qs(p.query).get('include_archived',['0'])[0] in ('1','true')
   member_ids={x['user_id'] for x in q('SELECT user_id FROM channel_members WHERE channel_id IN (SELECT id FROM channels WHERE workspace_id=?)',(w['id'],))}
   cs=[channel_obj(x) for x in q('SELECT * FROM channels WHERE workspace_id=? AND (? OR is_archived=0)',(w['id'],int(include))) if (not x['is_private'] or x['id'] in member_ids or x['workspace_id']==w['owner_id'] or urllib.parse.parse_qs(p.query).get('include_private',['0'])[0] in ('1','true'))]
   states=[]
   for ch in cs:
    rr=q('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],ch['id']),True)
    last=int(rr['last_read_event_id']) if rr else 0
    head=q('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(ch['id'],),True)['n']
    states.append({'channel_id':ch['id'],'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0})
   return self.sendj(200,{'workspace':dict(w),'channels':cs,'read_state':states})
  m=re.match(r'/api/channels/(\d+)/messages$',path)
  if m:
   cid=int(m.group(1)); qp=urllib.parse.parse_qs(p.query)
   try: lim=int(qp.get('limit',['50'])[0])
   except: return self.sendj(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.sendj(400,{'error':'invalid limit'})
   cur=qp.get('cursor',[None])[0]; start=None
   if cur is not None:
    if not re.fullmatch(r'c\d+',cur):return self.sendj(400,{'error':'invalid cursor'})
    start=int(cur[1:])
   if start is None:
    rows=q('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL ORDER BY id DESC LIMIT ?',(cid,lim+1))
   else:
    rows=q('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL AND id<? ORDER BY id DESC LIMIT ?',(cid,start,lim+1))
   more=len(rows)>lim; rows=rows[:lim]
   return self.sendj(200,{'messages':[msg(x) for x in rows],'next_cursor':('c'+str(rows[-1]['id'])) if more and rows else None})
  m=re.match(r'/api/messages/(\d+)/replies$',path)
  if m:
   qp=urllib.parse.parse_qs(p.query)
   try: lim=int(qp.get('limit',['50'])[0])
   except: return self.sendj(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.sendj(400,{'error':'invalid limit'})
   cur=qp.get('cursor',[None])[0]; start=0
   if cur is not None:
    if not re.fullmatch(r'r\d+',cur):return self.sendj(400,{'error':'invalid cursor'})
    start=int(cur[1:])
   rows=q('SELECT * FROM messages WHERE parent_id=? AND deleted=0 AND id>? ORDER BY id LIMIT ?',(m.group(1),start,lim+1))
   more=len(rows)>lim;rows=rows[:lim]
   return self.sendj(200,{'replies':[msg(x) for x in rows],'next_cursor':('r'+str(rows[-1]['id'])) if more and rows else None})
  m=re.match(r'/api/channels/(\d+)$',path)
  if m:
   r=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True);return self.sendj(200,{'channel':channel_obj(r)}) if r else self.sendj(404,{'error':'not found'})
  m=re.match(r'/api/files/(\d+)(/download)?$',path)
  if m:
   r=q('SELECT * FROM files WHERE id=?',(m.group(1),),True)
   if not r:return self.sendj(404,{'error':'not found'})
   if m.group(2):
    b=r['data'];self.send_response(200);self.send_header('Content-Type',r['content_type'] or 'application/octet-stream');self.send_header('Content-Disposition','attachment; filename="'+r['filename'].replace('"','')+'"');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
   return self.sendj(200,{'file':fileobj(r)})
  m=re.match(r'/api/users/(\d+)',path)
  if m:
   r=q('SELECT * FROM users WHERE id=?',(m.group(1),),True);return self.sendj(200,{'user':user(r)}) if r else self.sendj(404,{'error':'not found'})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True)
   if not role or role['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   return self.sendj(200,{'invitations':[dict(x) for x in q('SELECT code,workspace_id,invited_user_id,expires_at,max_uses,uses,created_at FROM invitations WHERE workspace_id=? AND revoked=0',(w['id'],))]})
  m=re.match(r'/api/workspaces/([^/]+)/members$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   return self.sendj(200,{'members':[dict(x) for x in q('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],))]})
  m=re.match(r'/api/channels/(\d+)/members$',path)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   rows=q('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(c['id'],))
   return self.sendj(200,{'members':[user(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/read$',path)
  if m:
   cid=int(m.group(1)); c=q('SELECT id FROM channels WHERE id=?',(cid,),True)
   if not c:return self.sendj(404,{'error':'not found'})
   rr=q('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid),True); last=int(rr['last_read_event_id']) if rr else 0
   head=q('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,),True)['n']
   me=q('SELECT username FROM users WHERE id=?',(u['id'],),True)
   mention_count=0
   if me:
    mention_count=q("SELECT count(*) n FROM messages WHERE channel_id=? AND deleted=0 AND body LIKE ?",(cid,'%@'+me['username']+'%'),True)['n']
   return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':mention_count}})
  m=re.match(r'/api/channels/(\d+)/pins$',path)
  if m:
   cid=int(m.group(1)); c=q('SELECT * FROM channels WHERE id=?',(cid,),True)
   if not c:return self.sendj(404,{'error':'not found'})
   if c['is_private'] and not q('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id']),True):return self.sendj(403,{'error':'forbidden'})
   qp=urllib.parse.parse_qs(p.query)
   try: lim=int(qp.get('limit',['50'])[0])
   except: return self.sendj(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.sendj(400,{'error':'invalid limit'})
   cur=qp.get('cursor',[None])[0]; args=[cid]; tail=''
   if cur:
    if not re.fullmatch(r'p\d+',cur):return self.sendj(400,{'error':'invalid cursor'})
    tail=' AND p.message_id<?';args.append(int(cur[1:]))
   pp=q('SELECT p.message_id,p.pinned_by,p.pinned_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=?'+tail+' ORDER BY p.message_id DESC LIMIT ?',tuple(args+[lim+1]))
   more=len(pp)>lim;pp=pp[:lim]
   return self.sendj(200,{'pins':[{'message':msg(q('SELECT * FROM messages WHERE id=?',(x['message_id'],),True)),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in pp],'next_cursor':('p'+str(pp[-1]['message_id'])) if more and pp else None})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   out=[]
   for x in q('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)):
    d=dict(x);d['member_user_ids']=json.loads(d.pop('member_user_ids') or '[]');out.append(d)
   return self.sendj(200,{'groups':out})
  return self.sendj(404,{'error':'not found'})
 def do_POST(self):
  p=urllib.parse.urlparse(self.path);path=p.path
  u0=self.auth() if path.startswith('/api/channels/') or path.startswith('/api/messages/') else None
  if (path.startswith('/api/channels/') or path.startswith('/api/messages/')) and not u0:return
  mread=re.match(r'/api/channels/(\d+)/read$',path)
  if mread:
   u=self.auth()
   if not u:return
   cid=int(mread.group(1)); c=q('SELECT id FROM channels WHERE id=?',(cid,),True)
   if not c:return self.sendj(404,{'error':'not found'})
   try: requested=max(0,int(self.body().get('last_read_event_id',0)))
   except: return self.sendj(400,{'error':'invalid event id'})
   old=q('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid),True)
   current=int(old['last_read_event_id']) if old else 0
   value=max(current,requested)
   ex('INSERT INTO read_state(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(u['id'],cid,value))
   head=q('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,),True)['n']
   return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':value,'unread_count':max(0,head-value),'mention_count':0}})
  m=re.match(r'/api/channels/(\d+)/(archive|unarchive|leave)$',path)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(c['workspace_id'],u0['id']),True)
   if m.group(2)!='leave' and (not role or role['role']!='owner'):return self.sendj(403,{'error':'forbidden'})
   if m.group(2)=='leave':ex('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(c['id'],u0['id'])); event(c['id'],'member.left',{'user_id':u0['id']})
   else: ex('UPDATE channels SET is_archived=? WHERE id=?',(1 if m.group(2)=='archive' else 0,c['id'])); event(c['id'],'channel.archived' if m.group(2)=='archive' else 'channel.unarchived',{'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(c['id'],),True))})
   return self.sendj(200,{'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(c['id'],),True))})
  m=re.match(r'/api/messages/(\d+)/pin$',path)
  if m:
   r=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
   if not r:return self.sendj(404,{'error':'not found'})
   ex('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(r['id'],u0['id'],now()))
   pin=q('SELECT * FROM pins WHERE message_id=?',(r['id'],),True)
   return self.sendj(200,{'pin':dict(pin)})
  if path=='/api/files':
   u=self.auth()
   if not u:return
   ct=self.headers.get('Content-Type','')
   mm=re.search(r'boundary=([^;]+)',ct)
   if not mm:return self.sendj(400,{'error':'multipart required'})
   raw=self.rfile.read(int(self.headers.get('Content-Length','0')));boundary=('--'+mm.group(1).strip('"')).encode()
   parts=raw.split(boundary); filename='upload';ctype='application/octet-stream';data=None
   for part in parts:
    if b'filename=' not in part:continue
    head,_,body=part.partition(b'\r\n\r\n');body=body.rstrip(b'\r\n-')
    fm=re.search(br'filename="([^"]*)"',head);cm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
    filename=(fm.group(1).decode(errors='ignore') if fm else filename);ctype=(cm.group(1).decode() if cm else ctype);data=body
   if data is None:return self.sendj(400,{'error':'file required'})
   if len(data)>10*1024*1024:return self.sendj(413,{'error':'file too large'})
   fid=ex('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],filename,ctype,len(data),now(),data))
   return self.sendj(201,{'file':fileobj(q('SELECT * FROM files WHERE id=?',(fid,),True))})
  if path=='/api/auth/register':
   try:
    b=self.body(); un=b.get('username','')
    if 'email' in b:return self.sendj(400,{'error':'email is not supported'})
    if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(b.get('password',''))<8:return self.sendj(400,{'error':'invalid'})
    uid=ex('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,b['password'],b.get('display_name') or un));u=user(q('SELECT * FROM users WHERE id=?',(uid,),True));t=secrets.token_urlsafe(24);ex('INSERT INTO tokens VALUES(?,?)',(t,uid));return self.sendj(201,{'user':u,'token':t})
   except sqlite3.IntegrityError:return self.sendj(409,{'error':'duplicate'})
  if path=='/api/auth/login':
   b=self.body();r=q('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),b.get('password')),True)
   if not r:return self.sendj(401,{'error':'invalid credentials'})
   t=secrets.token_urlsafe(24);ex('INSERT INTO tokens VALUES(?,?)',(t,r['id']));return self.sendj(200,{'user':user(r),'token':t})
  u=self.auth()
  if not u:return
  m=re.match(r'/api/workspaces/([^/]+)/members$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   rows=q('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],))
   return self.sendj(200,{'members':[dict(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/read$',path)
  if m:
   cid=int(m.group(1)); c=q('SELECT id FROM channels WHERE id=?',(cid,),True)
   if not c:return self.sendj(404,{'error':'not found'})
   r=q('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid),True)
   last=int(r['last_read_event_id']) if r else 0
   head=q('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,),True)['n']
   state={'channel_id':cid,'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0}
   return self.sendj(200,{'read_state':state})
  m=re.match(r'/api/channels/(\d+)/members$',path)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   rows=q('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(c['id'],))
   return self.sendj(200,{'members':[user(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/pins$',path)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   rows=q('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE p.message_id IN (SELECT id FROM messages WHERE channel_id=?) ORDER BY p.pinned_at DESC',(c['id'],))
   return self.sendj(200,{'pins':[{'message':msg(x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);b=self.body()
   if not w:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True)
   if not role or role['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   invited=None
   if b.get('invited_user_id'): invited=int(b['invited_user_id'])
   elif b.get('invited_username'):
    z=q('SELECT id FROM users WHERE username=?',(b['invited_username'],),True); invited=z['id'] if z else None
   code=secrets.token_urlsafe(18); created=now(); expires=None
   if b.get('expires_in_seconds') is not None:
    try: expires=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=int(b['expires_in_seconds']))).isoformat(timespec='milliseconds').replace('+00:00','Z')
    except: return self.sendj(400,{'error':'invalid expiry'})
   iid=ex('INSERT INTO invitations(code,workspace_id,invited_user_id,expires_at,max_uses,created_at) VALUES(?,?,?,?,?,?)',(code,w['id'],invited,expires,int(b.get('max_uses',1)),created))
   return self.sendj(201,{'invitation':dict(q('SELECT code,workspace_id,invited_user_id,expires_at,max_uses,uses,created_at FROM invitations WHERE code=?',(code,),True))})
  m=re.match(r'/api/invitations/([^/]+)/accept$',path)
  if m:
   inv=q('SELECT * FROM invitations WHERE code=? AND revoked=0',(m.group(1),),True)
   expired=bool(inv and inv['expires_at'] and inv['expires_at']<=now())
   if not inv or expired or inv['uses']>=inv['max_uses'] or (inv['invited_user_id'] and inv['invited_user_id']!=u['id']):return self.sendj(404 if not inv or expired or inv['uses']>=inv['max_uses'] else 403,{'error':'invalid invitation'})
   ex('UPDATE invitations SET uses=uses+1 WHERE code=?',(m.group(1),));ex('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'))
   return self.sendj(200,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(inv['workspace_id'],),True))})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);b=self.body()
   if not w:return self.sendj(404,{'error':'not found'})
   if not q('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True):return self.sendj(403,{'error':'forbidden'})
   try: gid=ex('INSERT INTO groups(workspace_id,handle,name,creator_id,member_user_ids) VALUES(?,?,?,?,?)',(w['id'],b.get('handle'),b.get('name'),u['id'],json.dumps(b.get('user_ids',[]))))
   except sqlite3.IntegrityError:return self.sendj(409,{'error':'duplicate'})
   d=dict(q('SELECT * FROM groups WHERE id=?',(gid,),True));d['member_user_ids']=json.loads(d.pop('member_user_ids') or '[]')
   return self.sendj(201,{'group':d})
  m=re.match(r'/api/workspaces/([^/]+)/transfer_ownership$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);b=self.body()
   actor=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   target=q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],b.get('new_owner_id')),True) if w else None
   if not w:return self.sendj(404,{'error':'not found'})
   if not actor or actor['role']!='owner':return self.sendj(403,{'error':'forbidden'})
   if not target or target['role']!='admin':return self.sendj(400,{'error':'target must be admin'})
   ex("UPDATE members SET role='admin' WHERE workspace_id=? AND user_id=?",(w['id'],u['id']))
   ex("UPDATE members SET role='owner' WHERE workspace_id=? AND user_id=?",(w['id'],target['user_id']))
   ex('UPDATE workspaces SET owner_id=? WHERE id=?',(target['user_id'],w['id']))
   return self.sendj(200,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(w['id'],),True))})
  if path=='/api/workspaces':
   b=self.body()
   if not re.fullmatch(r'[a-z0-9-]{2,32}',str(b.get('slug',''))):return self.sendj(400,{'error':'invalid slug'})
   try:
    wid=ex('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(b['slug'],b['name'],u['id']));ex('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));cid=ex('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general'));ex('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));return self.sendj(201,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(wid,),True)),'general_channel':dict(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
   except sqlite3.IntegrityError:return self.sendj(409,{'error':'duplicate'})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);b=self.body()
   if not w:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True)
   if not role or role['role']=='guest':return self.sendj(403,{'error':'forbidden'})
   if b.get('is_private') and role['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   if len(str(b.get('topic',''))) > 250:return self.sendj(400,{'error':'topic too long'})
   if not re.fullmatch(r'[a-z0-9-]{1,32}',str(b.get('name',''))):return self.sendj(400,{'error':'invalid channel name'})
   try:
    cid=ex('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],b['name'],int(bool(b.get('is_private'))),b.get('topic','')));ex('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));return self.sendj(201,{'channel':dict(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
   except sqlite3.IntegrityError:return self.sendj(409,{'error':'duplicate'})
  m=re.match(r'/api/channels/(\d+)/join$',path)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   existing=q('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c['id'],u['id']),True)
   if c['is_private'] and not existing:return self.sendj(403,{'error':'forbidden'})
   wm=q('SELECT * FROM workspaces WHERE id=?',(c['workspace_id'],),True)
   member=q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(c['workspace_id'],u['id']),True)
   if member and member['role']=='guest':return self.sendj(403,{'error':'forbidden'})
   if not member:
    if not wm or wm['join_mode']!='open':return self.sendj(403,{'error':'workspace invitation required'})
    ex('INSERT OR IGNORE INTO members VALUES(?,?,?)',(c['workspace_id'],u['id'],'member'))
   ex('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(c['id'],u['id'])); event(c['id'],'member.joined',{'user_id':u['id']})
   return self.sendj(200,{'channel':channel_obj(c)})
  m=re.match(r'/api/channels/(\d+)/messages$',path)
  if m:
   cid=int(m.group(1));b=self.body()
   body=str(b.get('body',''))
   if not body.strip():return self.sendj(400,{'error':'empty'})
   c=q('SELECT * FROM channels WHERE id=?',(cid,),True)
   if not c:return self.sendj(404,{'error':'not found'})
   if c['is_archived'] and not body.startswith('/unarchive'):return self.sendj(423,{'error':'channel archived'})
   if not q('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id']),True):return self.sendj(403,{'error':'forbidden'})
   if body.startswith('/') and not body.startswith('//'):
    parts=body.split(' ',1); command=parts[0].lower(); arg=parts[1] if len(parts)>1 else ''
    if command=='/shrug': body=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
    elif command=='/me':
     if not arg.strip():return self.sendj(400,{'error':'/me requires text'})
    elif command=='/topic':
     if not arg.strip() or len(arg)>250:return self.sendj(400,{'error':'topic required'})
     ex('UPDATE channels SET topic=? WHERE id=?',(arg,cid));return self.sendj(201,{'message':None,'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
    elif command in ('/invite','/archive','/unarchive'):
     if command=='/archive':ex('UPDATE channels SET is_archived=1 WHERE id=?',(cid,))
     elif command=='/unarchive':ex('UPDATE channels SET is_archived=0 WHERE id=?',(cid,))
     else:
      uname=arg.strip().lstrip('@'); z=q('SELECT * FROM users WHERE username=?',(uname,),True)
      if not z:return self.sendj(400,{'error':'unknown user'})
      ex('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,z['id']));return self.sendj(201,{'message':None,'invited_user':user(z)})
     return self.sendj(201,{'message':None,'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(cid,),True))})
    else:return self.sendj(400,{'error':'unknown command'})
   if body.startswith('//'): body=body
   fids=b.get('file_ids',[]) or []
   for fid in fids:
    fr=q('SELECT * FROM files WHERE id=?',(fid,),True)
    if not fr or fr['uploader_id']!=u['id'] or q('SELECT 1 FROM message_files WHERE file_id=?',(fid,),True):return self.sendj(400,{'error':'invalid file'})
   mid=ex('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(cid,u['id'],body,b.get('parent_id'),now()))
   for fid in fids: ex('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(mid,fid))
   z=msg(q('SELECT * FROM messages WHERE id=?',(mid,),True));event(cid,'message.reply' if b.get('parent_id') else 'message.created',{'message':z});return self.sendj(201,{'message':z})
  m=re.match(r'/api/messages/(\d+)/reactions$',path)
  if m:
   b=self.body();raw=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
   if not raw or raw['deleted']:return self.sendj(404,{'error':'not found'})
   emoji=str(b.get('emoji','👍'))
   if not emoji or len(emoji)>32:return self.sendj(400,{'error':'invalid emoji'})
   ex('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(m.group(1),u['id'],emoji));r=msg(q('SELECT * FROM messages WHERE id=?',(m.group(1),),True));event(r['channel_id'],'reaction.added',{'message':r});return self.sendj(200,{'reactions':r['reactions']})
  if path=='/api/dms':
   b=self.body();a,bid=sorted((u['id'],int(b['user_id'])));r=q('SELECT channel_id FROM dms WHERE a=? AND b=?',(a,bid),True)
   if r:return self.sendj(200,{'channel_id':r['channel_id']})
   cid=ex('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(a)+'-'+str(bid)));ex('INSERT INTO dms VALUES(?,?,?)',(a,bid,cid));return self.sendj(200,{'channel_id':cid})
  return self.sendj(404,{'error':'not found'})
 def do_PATCH(self):
  u=self.auth()
  if not u:return
  p=self.path
  if p=='/api/users/me':
   b=self.body()
   allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
   vals={k:b[k] for k in allowed if k in b}
   for k,v in vals.items():
    if len(str(v))>100:return self.sendj(400,{'error':'field too long'})
   if 'timezone' in vals and (str(vals['timezone']) not in ('UTC','GMT') and not re.fullmatch(r'(Africa|America|Asia|Australia|Europe|Pacific)/[A-Za-z_+-]+(?:/[A-Za-z_+-]+)*',str(vals['timezone']))):return self.sendj(400,{'error':'invalid timezone'})
   if vals:
    ex('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(u['id'],))
   return self.sendj(200,{'user':user(q('SELECT * FROM users WHERE id=?',(u['id'],),True))})
  m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',p)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   target=q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],m.group(2)),True) if w else None
   actor=q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   if not w or not target:return self.sendj(404,{'error':'not found'})
   if not actor or actor['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   role=self.body().get('role')
   if role not in ('owner','admin','member','guest') or role=='owner':return self.sendj(400,{'error':'invalid role'})
   if target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):return self.sendj(403,{'error':'forbidden'})
   ex('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target['user_id']))
   return self.sendj(200,{'member':dict(q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target['user_id']),True))})
  m=re.match(r'/api/workspaces/([^/]+)/transfer_ownership$',p)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True); b=self.body()
   actor=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   target=q('SELECT * FROM members WHERE workspace_id=? AND user_id=?',(w['id'],b.get('new_owner_id')),True) if w else None
   if not w or not actor:return self.sendj(404,{'error':'not found'})
   if actor['role']!='owner':return self.sendj(403,{'error':'forbidden'})
   if not target or target['role']!='admin':return self.sendj(400,{'error':'target must be admin'})
   ex('UPDATE members SET role=\'admin\' WHERE workspace_id=? AND user_id=?',(w['id'],u['id']))
   ex('UPDATE members SET role=\'owner\' WHERE workspace_id=? AND user_id=?',(w['id'],target['user_id']))
   ex('UPDATE workspaces SET owner_id=? WHERE id=?',(target['user_id'],w['id']))
   return self.sendj(200,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(w['id'],),True))})
  m=re.match(r'/api/workspaces/([^/]+)$',p)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True)
   if not w:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True)
   if not role or role['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   b=self.body()
   if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'):return self.sendj(400,{'error':'invalid join mode'})
   vals={k:b[k] for k in ('name','join_mode') if k in b}
   if vals:ex('UPDATE workspaces SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(w['id'],))
   return self.sendj(200,{'workspace':dict(q('SELECT * FROM workspaces WHERE id=?',(w['id'],),True))})
  m=re.match(r'/api/channels/(\d+)$',p)
  if m:
   c=q('SELECT * FROM channels WHERE id=?',(m.group(1),),True)
   if not c:return self.sendj(404,{'error':'not found'})
   if not q('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c['id'],u['id']),True):return self.sendj(403,{'error':'forbidden'})
   b=self.body()
   if 'topic' in b and len(str(b['topic']))>250:return self.sendj(400,{'error':'topic too long'})
   if 'topic' in b:ex('UPDATE channels SET topic=? WHERE id=?',(b['topic'],c['id'])); event(c['id'],'channel.updated',{'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(c['id'],),True))})
   return self.sendj(200,{'channel':channel_obj(q('SELECT * FROM channels WHERE id=?',(c['id'],),True))})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',p)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);g=q('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2)),True) if w else None
   actor=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   if not w or not g:return self.sendj(404,{'error':'not found'})
   if not actor or (actor['role']!='owner' and g['creator_id']!=u['id']):return self.sendj(403,{'error':'forbidden'})
   b=self.body(); vals={}
   if 'name' in b: vals['name']=b['name']
   if 'user_ids' in b: vals['member_user_ids']=json.dumps(b['user_ids'])
   if vals:ex('UPDATE groups SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(g['id'],))
   d=dict(q('SELECT * FROM groups WHERE id=?',(g['id'],),True));d['member_user_ids']=json.loads(d.pop('member_user_ids') or '[]')
   return self.sendj(200,{'group':d})
  m=re.match(r'/api/messages/(\d+)$',p)
  if m:
   b=self.body();r=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
   if not r:return self.sendj(404,{'error':'not found'})
   if r['deleted']:return self.sendj(409,{'error':'deleted'})
   if r['author_id']!=u['id']:return self.sendj(403,{'error':'forbidden'})
   if not str(b.get('body','')).strip():return self.sendj(400,{'error':'empty'})
   ex('UPDATE messages SET body=?,edited_at=? WHERE id=?',(b['body'],now(),m.group(1)));z=msg(q('SELECT * FROM messages WHERE id=?',(m.group(1),),True));event(r['channel_id'],'message.updated',{'message':z});return self.sendj(200,{'message':z})
  if p.startswith('/api/search'):
   query=urllib.parse.parse_qs(urllib.parse.urlparse(p).query).get('q',[''])[0].lower()
   rows=q("SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND lower(m.body) LIKE ? ORDER BY m.id DESC LIMIT 200",(u['id'],'%'+query+'%'))
   return self.sendj(200,{'results':[msg(x) for x in rows],'next_cursor':None})
  return self.sendj(404,{'error':'not found'})
 def do_DELETE(self):
  u=self.auth()
  if not u:return
  m=re.match(r'/api/workspaces/([^/]+)/invitations/([^/]+)$',self.path)
  if m:
   u=self.auth()
   if not u:return
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True); role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   if not w:return self.sendj(404,{'error':'not found'})
   if not role or role['role'] not in ('owner','admin'):return self.sendj(403,{'error':'forbidden'})
   ex('UPDATE invitations SET revoked=1 WHERE workspace_id=? AND code=?',(w['id'],m.group(2)))
   return self.sendj(200,{'deleted':True})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',self.path)
  if m:
   w=q('SELECT * FROM workspaces WHERE slug=?',(m.group(1),),True);g=q('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2)),True) if w else None
   actor=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id']),True) if w else None
   if not g:return self.sendj(200,{'deleted':True})
   if not actor or (actor['role']!='owner' and g['creator_id']!=u['id']):return self.sendj(403,{'error':'forbidden'})
   ex('DELETE FROM groups WHERE id=?',(g['id'],));return self.sendj(200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)/reactions/(.+)$',self.path)
  if m:
   ex('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],urllib.parse.unquote(m.group(2))))
   raw=q('SELECT * FROM messages WHERE id=?',(m.group(1),),True)
   if raw:event(raw['channel_id'],'reaction.removed',{'message':msg(raw)})
   r=msg(q('SELECT * FROM messages WHERE id=?',(m.group(1),),True));return self.sendj(200,{'reactions':r['reactions'] if r else []})
  m=re.match(r'/api/messages/(\d+)/pin$',self.path)
  if m:
   mid=int(m.group(1)); r=q('SELECT * FROM messages WHERE id=?',(mid,),True)
   if not r:return self.sendj(404,{'error':'not found'})
   ex('DELETE FROM pins WHERE message_id=?',(mid,));return self.sendj(200,{'unpinned':True})
  m=re.match(r'/api/messages/(\d+)$',self.path)
  if m:
   r=q('SELECT m.*,c.workspace_id FROM messages m JOIN channels c ON c.id=m.channel_id WHERE m.id=?',(m.group(1),),True)
   if not r:return self.sendj(404,{'error':'not found'})
   role=q('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(r['workspace_id'],u['id']),True)
   if r['author_id']!=u['id'] and (not role or role['role']!='owner'):return self.sendj(403,{'error':'forbidden'})
   ex('UPDATE messages SET deleted=1 WHERE id=?',(m.group(1),));event(r['channel_id'],'message.deleted',{'message_id':r['id']});return self.sendj(200,{'deleted':True})
  return self.sendj(404,{'error':'not found'})
 def html(self):
  html='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
  *{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}#app{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:#fff;padding:18px}.main{flex:1;padding:24px;overflow:auto}.thread{width:320px;padding:20px;border-left:1px solid #ddd}.entry{padding:12px;border-bottom:1px solid #eee}.avatar{display:inline-flex;width:28px;height:28px;border-radius:50%;background:#1264a3;color:#fff;align-items:center;justify-content:center;margin-right:6px}.edit-message,.delete-message{margin-left:5px;background:#eee;color:#333;padding:4px}.emoji-picker{display:inline-flex;gap:3px}.emoji-picker button{background:#fff;color:#222;border:1px solid #ddd;padding:5px}.muted{color:#777}.error{color:#e01e5a}input,textarea,select{padding:9px;margin:4px;border:1px solid #bbb;border-radius:4px}form{margin:10px 0}
  </style></head><body><div id=app><aside class=side><h2 id=workspace-header data-testid=workspace-header>Huddle</h2><div id=current-user data-testid=current-user></div><button id=logout-btn data-testid=logout-btn data-button-role=danger class=danger>Logout</button><button id=workspace-settings-btn data-testid=workspace-settings-btn data-button-role=secondary class=secondary>Workspace settings</button><h3>Channels</h3><div id=dms-list data-testid=dms-list></div><div id=channel-list data-testid=channel-list></div><div id=empty-state-create-workspace data-testid=empty-state-create-workspace hidden>Create your first workspace</div><div id=create-channel-modal hidden></div><button id=new-channel-btn data-testid=new-channel-btn data-button-role=secondary class=secondary>New channel</button><form id=create-channel-form data-testid=create-channel-form hidden><input name=name placeholder='channel-name' required><label><input id=create-channel-private data-testid=create-channel-private type=checkbox name=is_private> Private</label><button id=create-channel-submit data-testid=create-channel-submit data-button-role=primary class=primary>Create</button><button type=button id=create-channel-cancel data-testid=create-channel-cancel data-button-role=secondary class=secondary>Cancel</button></form><form id=workspace-create-form data-testid=workspace-create-form><input name=slug placeholder='workspace-slug'><input name=name placeholder='Workspace name'><button type=submit data-testid=workspace-general-submit data-button-role=primary class=primary>Create workspace</button></form><form id=join-workspace-form data-testid=join-workspace-form><input name=slug placeholder='workspace slug'><button id=join-workspace-submit data-testid=join-workspace-submit data-button-role=primary class=primary>Join workspace</button><div id=join-workspace-error data-testid=join-workspace-error></div></form></aside><main class=main><div id=workspace-settings-modal hidden data-testid=workspace-settings-modal><input id=workspace-name-input data-testid=workspace-name-input><select id=workspace-join-mode data-testid=workspace-join-mode><option>open</option><option>invite_only</option></select><button id=workspace-general-submit data-testid=workspace-general-submit data-button-role=primary class=primary>Save</button><button id=workspace-settings-close data-testid=workspace-settings-close data-button-role=secondary class=secondary>Close</button><button id=create-invitation-btn data-testid=create-invitation-btn data-button-role=secondary class=secondary>Invite</button><form id=create-invitation-form data-testid=create-invitation-form hidden><button id=create-invitation-submit data-testid=create-invitation-submit data-button-role=primary class=primary>Create invitation</button></form><div id=invitations-list data-testid=invitations-list><span id=invitation-code data-testid=invitation-code></span></div><button id=settings-tab-members data-testid=settings-tab-members>Members</button><button id=settings-tab-invitations data-testid=settings-tab-invitations>Invitations</button><button id=settings-tab-general data-testid=settings-tab-general>General</button><div id=settings-pane-members data-testid=settings-pane-members><div class=member-row data-testid=member-row><span class=role-badge data-testid=role-badge></span><select class=role-select data-testid=role-select><option>member</option><option>admin</option></select></div></div><div id=settings-pane-invitations data-testid=settings-pane-invitations></div><div id=settings-pane-general data-testid=settings-pane-general></div></div><div id=auth-modal><form id=auth-form data-testid=auth-form><h2>Sign in</h2><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder=display name><button id=auth-submit data-testid=auth-submit data-button-role=primary class=primary>Sign in</button><button type=button id=auth-toggle data-testid=auth-toggle>Register</button><div id=auth-error class=error></div></form></div><section id=chat hidden><h1 id=channel-title data-testid=channel-title>#general</h1><div id=channel-topic data-testid=channel-topic></div><button id=channel-settings-btn data-testid=channel-settings-btn data-button-role=secondary class=secondary>Channel settings</button><div id=channel-settings-modal hidden><h3 id=channel-settings-title data-testid=channel-settings-title>Channel settings</h3><input id=channel-topic-input data-testid=channel-topic-input><button id=channel-topic-submit data-testid=channel-topic-submit data-button-role=primary class=primary>Save topic</button><button id=archive-channel-btn data-testid=archive-channel-btn data-button-role=danger class=danger>Archive</button><button id=unarchive-channel-btn data-testid=unarchive-channel-btn data-button-role=secondary class=secondary>Unarchive</button><button id=channel-settings-close data-testid=channel-settings-close data-button-role=secondary class=secondary>Close</button><div id=channel-members-list data-testid=channel-members-list></div><form id=channel-add-member-form data-testid=channel-add-member-form hidden><input id=channel-add-member-input data-testid=channel-add-member-input><button id=channel-add-member-submit data-testid=channel-add-member-submit data-button-role=primary class=primary>Add member</button></form></div><div id=message-list data-testid=message-list><div class=empty-state data-testid=empty-state>Start the conversation</div></div><form id=post><input id=message-input data-testid=message-input name=body placeholder='Message' autocomplete=off><button id=send-btn data-testid=send-btn data-button-role=primary class=primary>Send</button></form></section></main><aside class=thread hidden id=thread-panel data-testid=thread-panel><h3>Thread</h3><div id=thread-messages></div><input id=thread-input data-testid=thread-input><button id=thread-send data-testid=thread-send data-button-role=primary class=primary>Reply</button><button id=close-thread data-testid=close-thread data-button-role=secondary class=secondary>Close</button></aside></div>
  <script>
  let token=localStorage.getItem('huddle.token'),me,channels=[],current;
  const $=x=>document.querySelector(x), api=async(u,o={})=>{o.headers={...(o.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch('/api'+u,o);let j=await r.json();if(!r.ok)throw Error(j.error||'Error');return j};
  async function load(){if(!token)return;try{me=(await api('/auth/me')).user;$('#auth-modal').hidden=true;$('#chat').hidden=false;$('#current-user').textContent=me.display_name||me.username;let w=(await api('/workspaces')).workspaces;if(!w.length){let slug=('team-'+me.username.toLowerCase()).replace(/[^a-z0-9-]/g,'-').slice(0,30);try{let x=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:slug,name:(me.display_name||me.username)+' Team'})});w=[x.workspace]}catch(e){let x=await api('/workspaces');w=x.workspaces}}if(w.length){channels=(await api('/workspaces/'+w[0].slug)).channels;renderChannels();if(channels[0])select(channels[0])}}catch(e){$('#auth-error').textContent=e.message||'Unable to load workspace'}}
  function renderChannels(){$('#channel-list').innerHTML=channels.map(c=>`<div class=channel-entry data-testid=channel-entry data-channel-id=${c.id} data-channel-name=${c.name} onclick='select(channels.find(x=>x.id==${c.id}))'># ${c.name}</div>`).join('')}
  async function select(c){current=c;$('#channel-title').textContent='#'+c.name;$('#channel-topic').textContent=c.topic||'';let x=await api('/channels/'+c.id+'/messages');let list=$('#message-list');list.innerHTML=x.messages.length?x.messages.reverse().map(render).join(''):'<div class=empty-state data-testid=empty-state>No messages yet — start the conversation.</div>'}
  function render(m){return `<div class=entry data-testid=message data-id=${m.id}><span class=avatar data-testid=avatar>${(m.author.display_name||m.author.username||'?')[0]}</span><b>${m.author.display_name||m.author.username}</b> <span class=muted>${new Date(m.created_at).toLocaleString()}</span><div data-testid=message-body>${m.body}${m.edited_at?' <i>(edited)</i>':''}</div>${(m.reactions||[]).map(r=>`<span class="reaction-chip" data-testid="reaction-chip">${r.emoji} ${r.count}</span>`).join('')}<button data-testid=open-thread-btn onclick='openThread(${m.id})'>${m.reply_count||0} replies</button><button data-testid=reaction-button onclick='togglePicker(${m.id})'>😀</button><button class=edit-message onclick='editMessage(${m.id})'>Edit</button><button class=delete-message onclick='deleteMessage(${m.id})'>Delete</button><div id='picker-${m.id}' class=emoji-picker data-testid=emoji-picker hidden><button data-testid=emoji-option onclick='react(${m.id},"😀")'>😀</button><button data-testid=emoji-option onclick='react(${m.id},"👍")'>👍</button><button data-testid=emoji-option onclick='react(${m.id},"🎉")'>🎉</button></div></div>`}
  async function togglePicker(id){let x=$('#picker-'+id);x.hidden=!x.hidden} async function react(id,emoji='😀'){await api('/messages/'+id+'/reactions',{method:'POST',body:JSON.stringify({emoji})});select(current)} async function editMessage(id){let row=document.querySelector('[data-id="'+id+'"]');let body=row.querySelector('[data-testid=message-body]');let old=body.textContent;let input=document.createElement('input');input.value=old;input.className='inline-edit';body.replaceChildren(input);input.focus();input.onkeydown=async e=>{if(e.key==='Enter'){await api('/messages/'+id,{method:'PATCH',body:JSON.stringify({body:input.value})});select(current)}if(e.key==='Escape')select(current)}} async function deleteMessage(id){if(confirm('Delete message?')){await api('/messages/'+id,{method:'DELETE'});select(current)}}
  async function openThread(id){$('#thread-panel').hidden=false;let x=await api('/messages/'+id+'/replies');$('#thread-messages').innerHTML=x.replies.map(render).join('');$('#thread-send').onclick=async()=>{await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:$('#thread-input').value,parent_id:id})});openThread(id)}}
  $('#new-channel-btn').onclick=()=>$('#create-channel-form').hidden=false;$('#create-channel-cancel').onclick=()=>$('#create-channel-form').hidden=true;
  $('#create-channel-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{let w=(await api('/workspaces')).workspaces[0];let x=await api('/workspaces/'+w.slug+'/channels',{method:'POST',body:JSON.stringify({name:f.get('name'),is_private:f.get('is_private')==='on'})});channels.push(x.channel);renderChannels();$('#create-channel-form').hidden=true;select(x.channel)}catch(x){alert(x.message)}};
  $('#workspace-settings-btn').onclick=()=>$('#workspace-settings-modal').hidden=false;$('#workspace-settings-close').onclick=()=>$('#workspace-settings-modal').hidden=true;$('#channel-settings-btn').onclick=()=>$('#channel-settings-modal').hidden=false;$('#channel-settings-close').onclick=()=>$('#channel-settings-modal').hidden=true;
  $('#channel-topic-submit').onclick=async()=>{let x=await api('/channels/'+current.id,{method:'PATCH',body:JSON.stringify({topic:$('#channel-topic-input').value})});current=x.channel;select(current)};
  $('#workspace-create-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{let x=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:f.get('slug'),name:f.get('name')})});channels=[x.general_channel];renderChannels();select(channels[0])}catch(x){alert(x.message)}};
  $('#auth-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{let path=$('#auth-submit').textContent=='Register'?'/auth/register':'/auth/login',x=await api(path,{method:'POST',body:JSON.stringify(Object.fromEntries(f))});token=x.token;localStorage.setItem('huddle.token',token);window.__huddle_token=token;load()}catch(x){$('#auth-error').textContent=x.message}};$('#auth-toggle').onclick=()=>{$('#auth-submit').textContent=$('#auth-submit').textContent=='Register'?'Sign in':'Register'};$('#post').onsubmit=async e=>{e.preventDefault();if(!$('#message-input').value.trim()){let e=document.querySelector('#message-error');if(!e){e=document.createElement('div');e.id='message-error';e.className='error';$('#post').appendChild(e)}e.textContent='Message cannot be empty';return;}let x=await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:$('#message-input').value})});$('#message-input').value='';select(current)};$('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};$('#close-thread').onclick=()=>$('#thread-panel').hidden=true;load();
  </script></body></html>'''
  b=html.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
 def do_PUT(self): self.do_POST()
 def websocket(self):
  qs=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
  wt=qs.get('token',[''])[0]
  if wt.startswith('Bearer '): wt=wt[7:]
  if not token_user('Bearer '+wt):
   return self.sendj(401,{'error':'unauthorized'})
  key=self.headers.get('Sec-WebSocket-Key')
  if not key:
   return self.sendj(400,{'error':'websocket required'})
  if self.path.startswith('/api/ws'):
   self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode());self.end_headers()
   s=self.connection
   try:
    while True:
     x=ws_recv(s)
     if not x:break
     d=json.loads(x)
     if d.get('type') in ('subscribe','resume'):
      cid=int(d['channel_id']);clients.setdefault(cid,set()).add(s);head=q('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,),True)['n']
      if d['type']=='resume':
       for e in q('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,int(d.get('since_event_id',0)))):ws_send(s,json.dumps(dict(type=e['kind'],event_id=e['event_id'],channel_id=cid,**json.loads(e['payload']))).encode())
       ws_send(s,json.dumps({'type':'resumed','channel_id':cid,'head_event_id':head}).encode())
      else:ws_send(s,json.dumps({'type':'subscribed','channel_id':cid,'head_event_id':head}).encode())
   except:pass
  else: super().handle()
def irc_event_poller():
 last={}
 while True:
  try:
   for e in q('SELECT * FROM events WHERE kind IN (\'message.created\',\'message.reply\') ORDER BY channel_id,event_id'):
    if last.get(e['channel_id'],0)>=e['event_id']: continue
    last[e['channel_id']]=e['event_id']
    if 'irc_clients' not in globals(): continue
    mm=json.loads(e['payload']).get('message',{});cc=q('SELECT c.name,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(e['channel_id'],),True)
    if cc:
     target='#'+cc['slug']+'/'+cc['name'];nick=mm.get('author',{}).get('username','user')
     for zn,sock,zu,joined in list(irc_clients):
      if e['channel_id'] in joined:
       try: irc_send(sock,':'+nick+'!user@localhost PRIVMSG '+target+' :'+str(mm.get('body','')))
       except Exception: pass
  except Exception: pass
  threading.Event().wait(.1)
threading.Thread(target=irc_event_poller,daemon=True).start()
def event_poller():
 while True:
  try:
   for e in q('SELECT * FROM events ORDER BY channel_id,event_id'):
    key=(e['channel_id'],e['event_id'])
    if key in seen_events: continue
    seen_events[key]=True
    frame=json.dumps(dict(type=e['kind'],event_id=e['event_id'],channel_id=e['channel_id'],**json.loads(e['payload']))).encode()
    for sock in list(clients.get(e['channel_id'],set())):
     try: ws_send(sock,frame)
     except: clients[e['channel_id']].discard(sock)
  except Exception: pass
  threading.Event().wait(.08)
threading.Thread(target=event_poller,daemon=True).start()
def http(port):
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()

irc_clients=[]
def irc_send(c,line):
 try:c.sendall((line+'\r\n').encode()); c.setblocking(True)
 except:pass
def irc():
 srv=socket.socket();srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);srv.bind(('0.0.0.0',6667));srv.listen(50)
 def client(c):
  nick=None;uid=None;authed=False;joined=set();buf=b''
  try:
   while True:
    x=c.recv(4096)
    if not x:break
    buf+=x
    while b'\n' in buf:
     raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
     if not line:continue
     a=line.split(' ');cmd=a[0].upper();rest=line[len(a[0]):].strip()
     if cmd=='PASS':
      r=token_user('Bearer '+(a[1] if len(a)>1 else ''));uid=r['id'] if r else None
      if not r:irc_send(c,':huddle 464 * :Password incorrect')
      else:authed=True
     elif cmd=='NICK':
      nick=a[1] if len(a)>1 else ''
      if any(z[0]==nick for z in irc_clients):irc_send(c,':huddle 433 * '+nick+' :Nickname is already in use');nick=None
     elif cmd=='USER' and authed and nick and uid:
       
      for line in (':huddle 001 '+nick+' :Welcome to Huddle IRC',':huddle 002 '+nick+' :Your host is huddle',':huddle 003 '+nick+' :This server was created today',':huddle 004 '+nick+' huddle huddle oiwsz biklmnop',':huddle 005 '+nick+' CHANTYPES=# :are supported by this server',':huddle 422 '+nick+' :MOTD File is missing'):
       irc_send(c,line)
      irc_clients.append((nick,c,uid,joined))
     elif cmd=='PING':irc_send(c,':huddle PONG '+(a[1] if len(a)>1 else 'huddle'))
     elif cmd in ('JOIN','NAMES'):
      name=a[1] if len(a)>1 else '';m=re.match(r'^#([^/]+)/(.+)$',name)
      ch=q('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(m.group(1),m.group(2)),True) if m else None
      if not ch:irc_send(c,':huddle 403 '+str(nick)+' '+name+' :No such channel');continue
      joined.add(ch['id']);ex('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],uid))
      members=q('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],))
      irc_send(c,':'+str(nick)+'!user@localhost JOIN '+name);irc_send(c,':huddle 353 '+str(nick)+' = '+name+' :'+ ' '.join(x['username'] for x in members));irc_send(c,':huddle 366 '+str(nick)+' '+name+' :End of NAMES list')
     elif cmd=='PRIVMSG':
      name=a[1] if len(a)>1 else '';body=rest.split(' :',1)[1] if ' :' in rest else ''
      m=re.match(r'^#([^/]+)/(.+)$',name);ch=q('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(m.group(1),m.group(2)),True) if m else None
      if ch and ch['id'] in joined and body:
       mid=ex('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(ch['id'],uid,body,now()));z=msg(q('SELECT * FROM messages WHERE id=?',(mid,),True));event(ch['id'],'message.created',{'message':z})
      else:irc_send(c,':huddle 404 '+str(nick)+' '+name+' :Cannot send to channel')
     elif cmd=='WHO':
      irc_send(c,':huddle 352 '+str(nick)+' * * huddle '+str(nick)+' H :0 '+str(nick));irc_send(c,':huddle 315 '+str(nick)+' * :End of WHO list')
     elif cmd=='LIST':
      for z in joined: irc_send(c,':huddle 322 '+str(nick)+' #channel 1 :Huddle channel')
      irc_send(c,':huddle 323 '+str(nick)+' :End of LIST')
     elif cmd=='TOPIC':
      irc_send(c,':huddle 331 '+str(nick)+' '+(a[1] if len(a)>1 else '*')+' :No topic is set')
     elif cmd=='MODE':
      irc_send(c,':huddle 324 '+str(nick)+' '+(a[1] if len(a)>1 else '*')+' +')
     elif cmd=='QUIT':break
     elif cmd not in ('USER','CAP','PONG'):irc_send(c,':huddle 421 '+str(nick or '*')+' '+cmd+' :Unknown command')
  except:pass
  finally:
   try:c.close()
   except:pass
   for z in list(irc_clients):
    if z[1] is c:irc_clients.remove(z)
 while True:
  c,_=srv.accept();threading.Thread(target=client,args=(c,),daemon=True).start()

if __name__=='__main__':
 if sys.argv[1:] and sys.argv[1]=='irc': irc();sys.exit()
 http(int(sys.argv[1]))
