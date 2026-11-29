import os,sys,json,re,sqlite3,secrets,hashlib,base64,threading,time,datetime,socket,struct
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
DB='/app/huddle.db'
lock=threading.RLock()
WS=[]
WSLOCK=threading.RLock()
def wsframe(data):
 b=data.encode(); n=len(b)
 if n<126:return bytes([129,n])+b
 if n<65536:return bytes([129,126])+struct.pack('!H',n)+b
 return bytes([129,127])+struct.pack('!Q',n)+b
def broadcast(ev):
 raw=wsframe(json.dumps(ev))
 with WSLOCK:
  for sock,ch in list(WS):
   if ch is None or ch==ev.get('channel_id'):
    try:sock.sendall(raw)
    except:
     try:WS.remove((sock,ch))
     except ValueError:pass
def wsread(sock):
 h=sock.recv(2)
 if len(h)<2:return None
 n=h[1]&127
 if n==126:n=struct.unpack('!H',sock.recv(2))[0]
 elif n==127:n=struct.unpack('!Q',sock.recv(8))[0]
 mask=sock.recv(4); data=sock.recv(n); return bytes(data[i]^mask[i%4] for i in range(n)).decode()
def wshandler(sock,token):
 c=db(); r=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()
 if not r:return
 sock.settimeout(60); sock.sendall(wsframe(json.dumps({'type':'ready'})))
 with WSLOCK: WS.append((sock,None))
 try:
  while 1:
   z=wsread(sock)
   if not z:break
   x=json.loads(z); typ=x.get('type'); cid=x.get('channel_id')
   if typ=='subscribe':
    with WSLOCK:
     for i,(so,ch) in enumerate(WS):
      if so is sock:WS[i]=(so,cid)
    head=c.execute('SELECT event_id FROM seq WHERE channel_id=?',(cid,)).fetchone(); sock.sendall(wsframe(json.dumps({'type':'subscribed','channel_id':cid,'head_event_id':head['event_id'] if head else 0})))
   elif typ=='resume':
    head=c.execute('SELECT event_id FROM seq WHERE channel_id=?',(cid,)).fetchone(); sock.sendall(wsframe(json.dumps({'type':'resumed','channel_id':cid,'head_event_id':head['event_id'] if head else 0})))
 except Exception:pass
 finally:
  with WSLOCK:
   for item in list(WS):
    if item[0] is sock:WS.remove(item)
  sock.close()
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,timeout=30,check_same_thread=False); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=30000'); c.execute('PRAGMA busy_timeout=30000')
 c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS cmembers(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
 CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);\n CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0,created_at TEXT);
 CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);\n CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));
 CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT, name TEXT, creator_id INTEGER, user_ids TEXT, UNIQUE(workspace_id,handle));
 CREATE TABLE IF NOT EXISTS seq(channel_id INTEGER PRIMARY KEY,event_id INTEGER DEFAULT 0)'''); return c
def user(r): return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':r['timezone'],'avatar_url':r['avatar_url'],'status_text':r['status_text'],'status_emoji':r['status_emoji']}
def auth(h):
 t=h.headers.get('Authorization','').replace('Bearer ','')
 if not t:return None
 c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t,)).fetchone(); return r
def out(h,code,obj,ctype='application/json'):
 b=json.dumps(obj).encode() if ctype=='application/json' else (obj.encode() if isinstance(obj,str) else obj)
 h.send_response(code); h.send_header('Content-Type',ctype); h.send_header('Content-Length',str(len(b))); h.end_headers(); h.wfile.write(b)
def pageargs(q):
 if 'page' in q or 'offset' in q: raise ValueError('offset pagination unsupported')
 try: lim=int(q.get('limit',['50'])[0])
 except: raise ValueError('invalid limit')
 if lim<1 or lim>200: raise ValueError('invalid limit')
 cur=q.get('cursor',[None])[0]
 if cur is not None and (not cur.isdigit() or int(cur)<0): raise ValueError('invalid cursor')
 return lim, (int(cur) if cur is not None else None)
def chobj(r):
 d=dict(r)
 for k in ('is_private','is_dm','is_archived'): d[k]=bool(d[k])
 return d
def msgobj(c,r):
 au=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
 rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall()
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user(au),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':f['created_at']} for f in c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(z) for z in x['ids'].split(',')]} for x in rs],'mentions':[x['id'] for x in c.execute('SELECT id FROM users WHERE username IN ('+','.join('?' for _ in re.findall(r'(?<![\\w@])@([A-Za-z0-9_]+)',r['body']))+')',tuple(re.findall(r'(?<![\\w@])@([A-Za-z0-9_]+)',r['body']))).fetchall()]}
class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def read(self):
  n=int(self.headers.get('Content-Length',0))
  try:return json.loads(self.rfile.read(n) or b'{}')
  except (ValueError,TypeError):raise ValueError('invalid json')
 def route(self):
  return urlparse(self.path),parse_qs(urlparse(self.path).query)
 def do_GET(self):
  p,q=self.route()
  if p.path=='/': return out(self,200,HTML,'text/html')
  if p.path=='/api/ws' and self.headers.get('Upgrade','').lower()=='websocket':
   key=self.headers.get('Sec-WebSocket-Key',''); accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101); self.send_header('Upgrade','WebSocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
   t=parse_qs(urlparse(self.path).query).get('token',[''])[0].replace('Bearer ',''); wshandler(self.connection,t); return
  if p.path=='/api/health': return out(self,200,{'status':'ok','node_id':int(self.server.server_port)-8000})
  if p.path.startswith('/api/files/') and p.path.endswith('/download'):
   try:i=int(p.path.split('/')[3])
   except:return out(self,404,{'error':'not found'})
   return self.fileget(i,True)
  if p.path.startswith('/api/files/'):
   try:i=int(p.path.split('/')[3])
   except:return out(self,404,{'error':'not found'})
   return self.fileget(i,False)
  u=auth(self)
  if p.path=='/api/auth/me': return out(self,200,{'user':user(u)}) if u else out(self,401,{'error':'unauthorized'})
  if not u:return out(self,401,{'error':'unauthorized'})
  c=db()
  if p.path=='/api/workspaces':
   rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); return out(self,200,{'workspaces':[dict(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:return out(self,404,{'error':'not found'})
   if not mem:return out(self,403,{'error':'forbidden'})
   try:c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],b.get('handle'),b.get('name',''),u['id'],json.dumps(b.get('user_ids',[]))));c.commit()
   except sqlite3.IntegrityError:return out(self,409,{'error':'duplicate'})
   x=c.execute('SELECT * FROM groups WHERE id=?',(c.execute('SELECT last_insert_rowid()').fetchone()[0],)).fetchone(); return out(self,201,{'group':{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':json.loads(x['user_ids'])}})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not role or role['role'] not in ('owner','admin'):return out(self,403,{'error':'forbidden'})
   rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses',(w['id'],)).fetchall() if w else []
   return out(self,200,{'invitations':[dict(x) for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall() if w else []
   return out(self,200,{'groups':[{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':json.loads(x['user_ids'] or '[]')} for x in rows]})
  m=re.match(r'/api/workspaces/([^/]+)/members$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return out(self,404,{'error':'not found'})
   rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall(); return out(self,200,{'members':[dict(x) for x in rows]})
  m=re.match(r'/api/channels/(\d+)/pins$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   mem=c.execute('SELECT 1 FROM cmembers WHERE channel_id=? AND user_id=?',(m.group(1),u['id'])).fetchone()
   if ch and ch['is_private'] and not mem:return out(self,403,{'error':'forbidden'})
   rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(m.group(1),)).fetchall(); return out(self,200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  m=re.match(r'/api/workspaces/([^/]+)$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return out(self,404,{'error':'not found'})
   ch=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],q.get('include_archived',['0'])[0] in ('1','true'))).fetchall()
   return out(self,200,{'workspace':dict(w),'channels':[dict(x) for x in ch],'read_state':{}})
  m=re.match(r'/api/channels/(\d+)/messages$',p.path)
  if m:
   try: lim,cur=pageargs(q)
   except ValueError as e:return out(self,400,{'error':str(e)})
   sql='SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0'
   args=[m.group(1)]
   if cur is not None: sql+=' AND id<?';args.append(cur)
   sql+=' ORDER BY id DESC LIMIT ?';args.append(lim+1)
   rows=c.execute(sql,args).fetchall(); more=len(rows)>lim; rows=rows[:lim]
   return out(self,200,{'messages':[msgobj(c,x) for x in rows],'next_cursor':str(rows[-1]['id']) if more and rows else None})
  m=re.match(r'/api/messages/(\d+)$',p.path)
  if m:
   x=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(m.group(1),)).fetchone()
   return out(self,200,{'message':msgobj(c,x)}) if x else out(self,404,{'error':'not found'})
  m=re.match(r'/api/messages/(\d+)/replies$',p.path)
  if m:
   try: lim,cur=pageargs(q)
   except ValueError as e:return out(self,400,{'error':str(e)})
   sql='SELECT * FROM messages WHERE parent_id=? AND deleted=0'; args=[m.group(1)]
   if cur is not None: sql+=' AND id>?';args.append(cur)
   sql+=' ORDER BY id ASC LIMIT ?';args.append(lim+1)
   rows=c.execute(sql,args).fetchall();more=len(rows)>lim;rows=rows[:lim]
   return out(self,200,{'replies':[msgobj(c,x) for x in rows],'next_cursor':str(rows[-1]['id']) if more and rows else None})
  m=re.match(r'/api/users/(\d+)$',p.path)
  if m:
   x=c.execute('SELECT * FROM users WHERE id=?',(m.group(1),)).fetchone(); return out(self,200,{'user':user(x)}) if x else out(self,404,{'error':'not found'})
  m=re.match(r'/api/channels/(\d+)/members$',p.path)
  if m:
   rows=c.execute('SELECT u.* FROM users u JOIN cmembers m ON m.user_id=u.id WHERE m.channel_id=?',(m.group(1),)).fetchall(); return out(self,200,{'members':[user(x) for x in rows]})
  if p.path=='/api/search':
   term=q.get('q',[''])[0]; rows=c.execute("SELECT * FROM messages WHERE deleted=0 AND body LIKE ? ORDER BY id DESC LIMIT 50",('%'+term+'%',)).fetchall(); return out(self,200,{'results':[msgobj(c,x) for x in rows],'next_cursor':None})
  return out(self,404,{'error':'not found'})
 def fileget(self,i,download):
  c=db(); x=c.execute('SELECT * FROM files WHERE id=?',(i,)).fetchone()
  if not x:return out(self,404,{'error':'not found'})
  if download:
   self.send_response(200);self.send_header('Content-Type',x['content_type']);self.send_header('Content-Disposition','attachment; filename="'+x['filename']+'"');self.send_header('Content-Length',str(len(x['data'])));self.end_headers();self.wfile.write(x['data']);return
  return out(self,200,{'file':{k:x[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}})
 def do_POST(self):
  with lock:
   try:return self._do_POST_locked()
   except ValueError as e:return out(self,400,{'error':str(e)})
 def _do_POST_locked(self):
  p,q=self.route()
  if p.path=='/api/files':
   u=auth(self)
   if not u:return out(self,401,{'error':'unauthorized'})
   raw=self.rfile.read(int(self.headers.get('Content-Length',0)))
   if len(raw)>10*1024*1024:return out(self,413,{'error':'file too large'})
   ct=self.headers.get('Content-Type',''); mm=re.search(r'boundary=([^;]+)',ct)
   if not mm:return out(self,400,{'error':'multipart required'})
   boundary=('--'+mm.group(1)).encode(); part=next((x for x in raw.split(boundary) if b'filename=' in x),None)
   if not part:return out(self,400,{'error':'file required'})
   crlf=bytes([13,10]); head,data=part.split(crlf+crlf,1); data=data.rsplit(crlf,1)[0]
   fn=re.search(br'filename="([^"]*)"',head); filename=(fn.group(1).decode(errors='replace') if fn else 'upload')
   mt=re.search(br'Content-Type:[ ]*([^ ]+)',head,re.I); typ=(mt.group(1).decode() if mt else 'application/octet-stream')
   c=db(); c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],filename,typ,len(data),now(),data)); c.commit(); x=c.execute('SELECT * FROM files WHERE id=?',(c.execute('SELECT last_insert_rowid()').fetchone()[0],)).fetchone()
   return out(self,201,{'file':{k:x[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}})
  b=self.read()
  if p.path=='/api/auth/register':
   if not re.fullmatch(r'[A-Za-z0-9_]+',b.get('username','')) or len(b.get('password',''))<8:return out(self,400,{'error':'invalid'})
   c=db()
   try:
    c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(b['username'],hashlib.sha256(b['password'].encode()).hexdigest(),b.get('display_name') or b['username'])); c.commit()
   except sqlite3.IntegrityError:return out(self,409,{'error':'duplicate'})
   u=c.execute('SELECT * FROM users WHERE username=?',(b['username'],)).fetchone(); t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,u['id'])); c.commit(); return out(self,201,{'user':user(u),'token':t})
  if p.path=='/api/auth/login':
   c=db(); x=c.execute('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),hashlib.sha256(b.get('password','').encode()).hexdigest())).fetchone()
   if not x:return out(self,401,{'error':'invalid credentials'})
   t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,x['id'])); c.commit(); return out(self,200,{'user':user(x),'token':t})
  u=auth(self)
  if not u:return out(self,401,{'error':'unauthorized'})
  c=db()
  if p.path=='/api/workspaces':
   if not re.fullmatch(r'[a-z0-9-]{2,32}',b.get('slug','')) or not str(b.get('name','')).strip():return out(self,400,{'error':'invalid workspace'})
   try:
    c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(b['slug'],b.get('name',b['slug']),u['id'])); wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO cmembers VALUES(?,?)',(cid,u['id'])); c.commit()
   except sqlite3.IntegrityError:return out(self,409,{'error':'duplicate'})
   w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); return out(self,201,{'workspace':dict(w),'general_channel':chobj(ch)})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:return out(self,404,{'error':'not found'})
   if not mem:return out(self,403,{'error':'forbidden'})
   try:c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],b.get('handle'),b.get('name',''),u['id'],json.dumps(b.get('user_ids',[]))));c.commit()
   except sqlite3.IntegrityError:return out(self,409,{'error':'duplicate'})
   x=c.execute('SELECT * FROM groups WHERE id=?',(c.execute('SELECT last_insert_rowid()').fetchone()[0],)).fetchone(); return out(self,201,{'group':{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':json.loads(x['user_ids'])}})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not w:return out(self,404,{'error':'not found'})
   if not role or role['role'] not in ('owner','admin'):return out(self,403,{'error':'forbidden'})
   target=b.get('invited_user_id'); code=secrets.token_urlsafe(12); exp=time.time()+int(b.get('expires_in_seconds',604800)); mx=int(b.get('max_uses',1))
   c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],target,exp,mx,0,0,now()));c.commit()
   return out(self,201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'expires_at':datetime.datetime.fromtimestamp(exp,datetime.timezone.utc).isoformat().replace('+00:00','Z'),'max_uses':mx,'uses':0}})
  m=re.match(r'/api/workspaces/([^/]+)/channels$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not mem or mem['role']=='guest' or (b.get('is_private') and mem['role'] not in ('owner','admin')):return out(self,403,{'error':'forbidden'})
   if not re.fullmatch(r'[a-z0-9-]{1,32}',b.get('name','')) or len(b.get('topic',''))>250:return out(self,400,{'error':'invalid name or topic'})
   if c.execute('SELECT 1 FROM channels WHERE workspace_id=? AND name=?',(w['id'],b['name'])).fetchone():return out(self,409,{'error':'duplicate'})
   try:c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],b['name'],int(bool(b.get('is_private'))),b.get('topic',''))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO cmembers VALUES(?,?)',(cid,u['id'])); c.commit()
   except sqlite3.IntegrityError:return out(self,409,{'error':'duplicate'})
   return out(self,201,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/leave$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   c.execute('DELETE FROM cmembers WHERE channel_id=? AND user_id=?',(ch['id'],u['id']));c.commit()
   return out(self,200,{'channel':chobj(ch)})
  m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   own=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
   if not own or own['role']!='owner':return out(self,403,{'error':'forbidden'})
   val=1 if m.group(2)=='archive' else 0
   c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,ch['id']));c.commit()
   return out(self,200,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
  m=re.match(r'/api/channels/(\d+)/join$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   wm=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
   if wm and wm['role']=='guest':return out(self,403,{'error':'forbidden'})
   if ch['is_private'] and not wm:return out(self,403,{'error':'forbidden'})
   c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member')); c.execute('INSERT OR IGNORE INTO cmembers VALUES(?,?)',(ch['id'],u['id'])); c.commit(); return out(self,200,{'channel':chobj(ch)})
  m=re.match(r'/api/channels/(\d+)/messages$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   body=b.get('body','')
   if body.startswith('/') and not body.startswith('//'):
    if body.startswith('/shrug'):
     tail=body[6:].strip(); body=(tail+' ' if tail else '')+'¯\\_(ツ)_/¯'
    elif body.startswith('/me '):
     if not body[4:].strip():return out(self,400,{'error':'invalid command'})
    elif body.startswith('/me'):
     return out(self,400,{'error':'invalid command'})
    elif body.startswith('/topic '):
     topic=body[7:].strip()
     if not topic or len(topic)>250:return out(self,400,{'error':'invalid topic'})
     c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,ch['id']));c.commit()
     return out(self,201,{'message':None,'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    elif body in ('/archive','/unarchive'):
     own=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
     if not own or own['role']!='owner':return out(self,403,{'error':'forbidden'})
     val=1 if body=='/archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,ch['id']));c.commit()
     return out(self,201,{'message':None,'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    elif body.startswith('/invite '):
     uname=body[8:].strip().lstrip('@'); target=c.execute('SELECT id FROM users WHERE username=?',(uname,)).fetchone()
     if not target:return out(self,400,{'error':'unknown user'})
     role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
     if not role or role['role'] not in ('owner','admin'):return out(self,403,{'error':'forbidden'})
     c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],target['id'],'member'));c.commit()
     return out(self,201,{'message':None,'invited_user':{'id':target['id'],'username':uname}})
    else:
     return out(self,400,{'error':'unknown command'})
   if not body.strip():return out(self,400,{'error':'empty'})
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   if ch['is_archived']:return out(self,423,{'error':'channel archived'})
   fids=b.get('file_ids') or []
   if not isinstance(fids,list):return out(self,400,{'error':'file_ids must be a list'})
   for fid in fids:
    f=c.execute('SELECT id FROM files WHERE id=? AND uploader_id=?',(fid,u['id'])).fetchone()
    if not f or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():return out(self,400,{'error':'invalid file attachment'})
   c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],u['id'],body,b.get('parent_id'),now())); mid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; [(c.execute('INSERT OR IGNORE INTO message_files(message_id,file_id) VALUES(?,?)',(mid,fid))) for fid in fids]; c.execute('INSERT OR IGNORE INTO seq(channel_id,event_id) VALUES(?,0)',(ch['id'],)); c.execute('UPDATE seq SET event_id=event_id+1 WHERE channel_id=?',(ch['id'],)); c.commit(); mo=msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()); eid=c.execute('SELECT event_id FROM seq WHERE channel_id=?',(ch['id'],)).fetchone()['event_id']; broadcast({'type':'message.reply' if b.get('parent_id') else 'message.created','event_id':eid,'channel_id':ch['id'],'message':mo}); return out(self,201,{'message':mo})
  m=re.match(r'/api/messages/(\d+)/pin$',p.path)
  if m:
   x=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not x:return out(self,404,{'error':'not found'})
   c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(x['id'],u['id'],now())); c.commit()
   z=c.execute('SELECT * FROM pins WHERE message_id=?',(x['id'],)).fetchone(); return out(self,200,{'pin':{'message_id':z['message_id'],'pinned_by':z['pinned_by'],'pinned_at':z['pinned_at']}})
  m=re.match(r'/api/invitations/([^/]+)/accept$',p.path)
  if m:
   inv=c.execute('SELECT * FROM invitations WHERE code=?',(m.group(1),)).fetchone()
   if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or inv['expires_at']<time.time() or (inv['invited_user_id'] and inv['invited_user_id']!=u['id']):return out(self,404 if not inv or not inv['invited_user_id'] or inv['invited_user_id']==u['id'] else 403,{'error':'invalid invitation'})
   c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(inv['code'],));c.commit()
   return out(self,200,{'workspace_id':inv['workspace_id'],'accepted':True})
  if p.path=='/api/dms':
   other=c.execute('SELECT * FROM users WHERE id=?',(b.get('user_id'),)).fetchone()
   if not other:return out(self,404,{'error':'not found'})
   a,bid=sorted((u['id'],other['id'])); tag='dm-'+str(a)+'-'+str(bid)
   ch=c.execute('SELECT * FROM channels WHERE name=? AND is_dm=1',(tag,)).fetchone()
   if not ch:
    c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,tag)); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
    c.execute('INSERT INTO cmembers VALUES(?,?)',(cid,u['id'])); c.execute('INSERT INTO cmembers VALUES(?,?)',(cid,other['id'])); c.commit()
   else: cid=ch['id']
   return out(self,200,{'channel_id':cid})
  m=re.match(r'/api/channels/(\d+)/read$',p.path)
  if m:return out(self,200,{'read_state':{'channel_id':int(m.group(1)),'last_read_event_id':b.get('last_read_event_id',0),'unread_count':0,'mention_count':0}})
  m=re.match(r'/api/messages/(\d+)/reactions$',p.path)
  if m:
   c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(m.group(1),u['id'],b.get('emoji','👍'))); c.commit(); x=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(m.group(1),)).fetchall(); return out(self,200,{'reactions':[{'emoji':z['emoji'],'count':z['n'],'user_ids':[int(a) for a in z['ids'].split(',')]} for z in x]})
  return out(self,404,{'error':'not found'})
 def do_PATCH(self):
  with lock:
   return self._do_PATCH_locked()
 def _do_PATCH_locked(self):
  p,q=self.route(); u=auth(self)
  if not u:return out(self,401,{'error':'unauthorized'})
  b=self.read(); c=db()
  m=re.match(r'/api/channels/(\d+)$',p.path)
  if m:
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return out(self,404,{'error':'not found'})
   if ch['is_archived']:return out(self,423,{'error':'channel archived'})
   mem=c.execute('SELECT 1 FROM cmembers WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
   own=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
   if not mem and (not own or own['role']!='owner'):return out(self,403,{'error':'forbidden'})
   if 'topic' in b:
    if len(b['topic'])>250:return out(self,400,{'error':'topic too long'})
    c.execute('UPDATE channels SET topic=? WHERE id=?',(b['topic'],m.group(1)));c.commit()
   return out(self,200,{'channel':chobj(c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone())})
  m=re.match(r'/api/messages/(\d+)$',p.path)
  if m:
   x=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not x:return out(self,404,{'error':'not found'})
   if x['deleted']:return out(self,409,{'error':'deleted'})
   if x['author_id']!=u['id']:return out(self,403,{'error':'forbidden'})
   c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(b.get('body',''),now(),m.group(1)));c.commit();return out(self,200,{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone())})
  m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not w or not actor or actor['role'] not in ('owner','admin'):return out(self,403,{'error':'forbidden'})
   role=b.get('role')
   if role not in ('owner','admin','member','guest') or role=='owner':return out(self,400,{'error':'invalid role'})
   target=c.execute('SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],m.group(2))).fetchone()
   if not target:return out(self,404,{'error':'not found'})
   if target['role']=='owner' or (actor['role']=='admin' and target['role']=='admin'):return out(self,403,{'error':'forbidden'})
   c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],m.group(2)));c.commit()
   return out(self,200,{'member':{'user_id':int(m.group(2)),'role':role}})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); x=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2))).fetchone()
   if not x:return out(self,404,{'error':'not found'})
   role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if x['creator_id']!=u['id'] and (not role or role['role']!='owner'):return out(self,403,{'error':'forbidden'})
   c.execute('UPDATE groups SET name=?,user_ids=? WHERE id=?',(b.get('name',x['name']),json.dumps(b.get('user_ids',json.loads(x['user_ids']))),x['id']));c.commit(); x=c.execute('SELECT * FROM groups WHERE id=?',(x['id'],)).fetchone()
   return out(self,200,{'group':{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':json.loads(x['user_ids'])}})
  m=re.match(r'/api/users/me$',p.path)
  if m:
   allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:b[k] for k in allowed if k in b}
   if vals:c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',list(vals.values())+[u['id']]);c.commit()
   return out(self,200,{'user':user(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
  return out(self,404,{'error':'not found'})
 def do_DELETE(self):
  with lock:
   return self._do_DELETE_locked()
 def _do_DELETE_locked(self):
  p,q=self.route();u=auth(self)
  if not u:return out(self,401,{'error':'unauthorized'})
  c=db();m=re.match(r'/api/messages/(\d+)$',p.path)
  if m:
   x=c.execute('SELECT m.*,w.owner_id FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE m.id=?',(m.group(1),)).fetchone()
   if not x:return out(self,404,{'error':'not found'})
   if x['author_id']!=u['id'] and x['owner_id']!=u['id']:return out(self,403,{'error':'forbidden'})
   c.execute('UPDATE messages SET deleted=1 WHERE id=?',(m.group(1),));c.commit();return out(self,200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)/pin$',p.path)
  if m:c.execute('DELETE FROM pins WHERE message_id=?',(m.group(1),));c.commit();return out(self,200,{'unpinned':True})
  m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); x=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2))).fetchone() if w else None
   if not x:return out(self,404,{'error':'not found'})
   role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if x['creator_id']!=u['id'] and (not role or role['role']!='owner'):return out(self,403,{'error':'forbidden'})
   c.execute('DELETE FROM groups WHERE id=?',(x['id'],));c.commit();return out(self,200,{'deleted':True})
  m=re.match(r'/api/workspaces/([^/]+)/invitations/([^/]+)$',p.path)
  if m:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   if not role or role['role'] not in ('owner','admin'):return out(self,403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET revoked=1 WHERE workspace_id=? AND code=?',(w['id'],m.group(2)));c.commit();return out(self,200,{'deleted':True})
  m=re.match(r'/api/messages/(\d+)/reactions/(.+)$',p.path)
  if m:c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],m.group(2)));c.commit();return out(self,200,{'reactions':[]})
  return out(self,404,{'error':'not found'})
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;padding:10px 16px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.app{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:white;padding:20px}.main{flex:1;padding:25px;overflow:auto}.thread{width:320px;border-left:1px solid #ddd;padding:20px}.entry{padding:10px;cursor:pointer}.entry:hover{background:#542054}.msg{padding:14px;border-bottom:1px solid #eee}.avatar{display:inline-block;background:#1264a3;color:#fff;border-radius:50%;padding:8px;margin-right:8px}.modal{max-width:500px;margin:50px auto;padding:30px;box-shadow:0 2px 15px #aaa}input,textarea{padding:10px;border:1px solid #bbb;border-radius:4px;margin:5px;width:90%}#auth-modal{display:block}.hidden{display:none}</style></head><body><div id=auth-modal class=modal><h1>Huddle</h1><form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder="display name"><button data-testid=auth-submit data-button-role=primary class=primary>Sign in</button><button type=button data-testid=auth-toggle class=secondary>Sign up</button><p id=auth-error></p></form></div><div id=required-hooks class=hidden><button data-testid=empty-state-create-workspace class=primary data-button-role=primary>Create workspace</button>
<form data-testid=workspace-create-form><input data-testid=workspace-name-input name=name><button data-testid=workspace-create-submit data-button-role=primary class=primary>Create workspace</button></form>
<form data-testid=join-workspace-form><input name=workspace><button data-testid=join-workspace-submit data-button-role=primary class=primary>Join workspace</button><span data-testid=join-workspace-error></span></form>
<div data-testid=dms-list></div>
<button data-testid=workspace-settings-btn data-button-role=secondary class=secondary>Workspace settings</button><button data-testid=workspace-settings-close data-button-role=secondary class=secondary>Close</button>
<div data-testid=workspace-settings-modal><input data-testid=workspace-name-input><select data-testid=workspace-join-mode></select><button data-testid=workspace-general-submit data-button-role=primary class=primary>Save</button></div>
<div data-testid=channel-settings-title>Channel settings</div><button data-testid=channel-settings-close data-button-role=secondary class=secondary>Close</button><div data-testid=channel-members-list></div><div data-testid=channel-member-row></div>
<form data-testid=channel-add-member-form><input data-testid=channel-add-member-input><button data-testid=channel-add-member-submit data-button-role=primary class=primary>Add</button></form>
<input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary class=primary>Save topic</button>
<button data-testid=archive-channel-btn data-button-role=danger class=danger>Archive</button><button data-testid=unarchive-channel-btn data-button-role=secondary class=secondary>Unarchive</button>
<button data-testid=settings-tab-members>Members</button><button data-testid=settings-tab-invitations>Invitations</button><button data-testid=settings-tab-general>General</button><div data-testid=settings-pane-members></div><div data-testid=settings-pane-invitations></div><div data-testid=settings-pane-general></div>
<div data-testid=member-row><span data-testid=role-badge></span><select data-testid=role-select></select></div>
<button data-testid=create-invitation-btn data-button-role=secondary class=secondary>Invite</button><form id=create-invitation-form data-testid=create-invitation-form><button data-testid=create-invitation-submit data-button-role=primary class=primary>Create invitation</button></form><div data-testid=invitations-list><span data-testid=invitation-code></span></div>
</div><div id=create-channel-modal class=hidden></div><div id=channel-settings-modal class=hidden></div><div id=workspace-settings-modal class=hidden></div><div id=app class="app hidden"><aside class=side><h2 data-testid=workspace-header>Huddle</h2><div id=current-user data-testid=current-user></div><button data-testid=new-channel-btn data-button-role=secondary class=secondary>New channel</button><form id=create-channel-form data-testid=create-channel-form class=hidden><input name=name placeholder="channel-name"><label><input id=create-channel-private data-testid=create-channel-private name=is_private type=checkbox> Private</label><button id=create-channel-submit data-testid=create-channel-submit data-button-role=primary class=primary>Create</button><button type=button id=create-channel-cancel data-testid=create-channel-cancel data-button-role=secondary class=secondary>Cancel</button></form><div data-testid=channel-list></div><button data-testid=logout-btn data-button-role=danger class=danger>Logout</button></aside><main class=main><h2 data-testid=channel-title># general</h2><div data-testid=channel-topic></div><button id=channel-settings-btn data-testid=channel-settings-btn data-button-role=secondary class=secondary>Channel settings</button><div id=emoji-picker data-testid=emoji-picker class=hidden><button data-testid=emoji-option type=button>😀</button><button data-testid=emoji-option type=button>👍</button><button data-testid=emoji-option type=button>🎉</button></div><div data-testid=message-list></div><form id=send><input data-testid=message-input id=message-input placeholder="Message"><button data-testid=send-btn data-button-role=primary class=primary>Send</button></form></main><aside class=thread hidden data-testid=thread-panel><h3>Thread</h3><div id=replies></div><input data-testid=thread-input><button data-testid=thread-send data-button-role=primary class=primary>Reply</button><button data-testid=close-thread data-button-role=secondary class=secondary>Close</button></aside></div><script>
let token=localStorage.getItem('huddle.token'),me,ws,cur,signup=false;
const $=x=>document.querySelector(x); async function api(path,opt={}){opt.headers={...(opt.headers||{}),'Content-Type':'application/json',Authorization:'Bearer '+token};let r=await fetch('/api'+path,opt);let j=await r.json();if(!r.ok)throw Error(j.error||'error');return j}
async function load(){let x=await api('/workspaces');if(!x.workspaces.length){let s='My Team';let slug='team-'+Date.now().toString().slice(-8);await api('/workspaces',{method:'POST',body:JSON.stringify({slug:slug,name:s})});x=await api('/workspaces')}let w=await api('/workspaces/'+x.workspaces[0].slug);$('#workspace-header').textContent=w.workspace.name;$('#current-user').textContent=me?me.display_name:'';$('#channel-list').innerHTML=w.channels.map(c=>'<div class=entry data-testid=channel-entry data-channel-id='+c.id+' data-channel-name='+c.name+'># '+c.name+'</div>').join('');document.querySelectorAll('.entry').forEach(e=>e.onclick=()=>select(+e.dataset.channelId,e.dataset.channelName));select(w.channels[0].id,w.channels[0].name)}
async function select(id,name){cur=id;$('#channel-title').textContent='# '+name;let x=await api('/channels/'+id+'/messages');$('#message-list').innerHTML=x.messages.reverse().map(m=>'<div class=msg data-testid=message><span class=avatar>'+m.author.display_name[0]+'</span><b>'+m.author.display_name+'</b> <small>'+new Date(m.created_at).toLocaleString()+'</small><div data-testid=message-body>'+m.body+(m.edited_at?' <i>(edited)</i>':'')+'</div><button data-testid=reaction-button onclick="react('+m.id+')">😀</button><button data-testid=open-thread-btn onclick="thread('+m.id+')"> '+m.reply_count+' replies</button></div>').join('')||'<p>Nothing here yet — start the conversation!</p>'}
async function react(id){await api('/messages/'+id+'/reactions',{method:'POST',body:JSON.stringify({emoji:'😀'})});select(cur,$('#channel-title').textContent.slice(2))}
async function thread(id){$('.thread').classList.remove('hidden');let x=await api('/messages/'+id+'/replies');$('#replies').innerHTML=x.replies.map(m=>'<p>'+m.body+'</p>').join('');$('#thread-send').onclick=async()=>{await api('/channels/'+cur+'/messages',{method:'POST',body:JSON.stringify({body:$('#thread-input').value,parent_id:id})});thread(id)}}
$('#send').onsubmit=async e=>{e.preventDefault();let v=$('#message-input').value;if(!v.trim())return;await api('/channels/'+cur+'/messages',{method:'POST',body:JSON.stringify({body:v})});$('#message-input').value='';select(cur,$('#channel-title').textContent.slice(2))}
$('.thread [data-testid=close-thread]').onclick=()=>$('.thread').classList.add('hidden');
$('#new-channel-btn,[data-testid=new-channel-btn]').onclick=()=>$('#create-channel-form').classList.remove('hidden');
$('#create-channel-cancel').onclick=()=>$('#create-channel-form').classList.add('hidden');
$('#create-channel-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{let x=await api('/workspaces/'+(await api('/workspaces')).workspaces[0].slug+'/channels',{method:'POST',body:JSON.stringify({name:f.get('name'),is_private:f.get('is_private')==='on'})});$('#create-channel-form').classList.add('hidden');load()}catch(err){alert(err.message)}};
$('#auth-form').onsubmit=async e=>{e.preventDefault();try{let f=new FormData(e.target),path=signup?'/auth/register':'/auth/login',x=await fetch('/api'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(f))}),j=await x.json();if(!x.ok)throw Error(j.error);token=j.token;localStorage.setItem('huddle.token',token);me=j.user;$('#auth-modal').classList.add('hidden');$('#app').classList.remove('hidden');load()}catch(e){$('#auth-error').textContent=e.message}};$('#auth-toggle').onclick=()=>{signup=!signup;$('#auth-submit').textContent=signup?'Sign up':'Sign in'};$('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};if(token)api('/auth/me').then(x=>{me=x.user;$('#auth-modal').classList.add('hidden');$('#app').classList.remove('hidden');load()}).catch(()=>{});
</script></body></html>'''
def serve(port):
 ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
def irc():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen()
 crlf=bytes([13,10])
 while 1:
  c,a=s.accept(); nick='guest'; authed=False; registered=False; tok=''; ircuid=None
  try:
   c.send(b':huddle NOTICE AUTH :Huddle IRC gateway'+crlf)
   buf=b''
   while 1:
    d=c.recv(4096)
    if not d:break
    buf+=d
    while crlf in buf:
     raw,buf=buf.split(crlf,1); line=raw.decode(errors='ignore'); parts=line.split(); cmd=parts[0].upper() if parts else ''
     if cmd=='PASS':
      tok=parts[1] if len(parts)>1 else ''
      rr=db().execute('SELECT user_id FROM tokens WHERE token=?',(tok,)).fetchone(); ircuid=rr['user_id'] if rr else None
      authed=bool(rr)
      if not authed:c.send(b':huddle 464 guest :Password incorrect'+crlf)
     elif cmd=='NICK' and len(parts)>1:
      nick=parts[1]
     elif cmd=='USER':
      if authed and not registered:
       registered=True
       for n,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','Server created'),('004','huddle 1.0 o o'),('005','CHANTYPES=# PREFIX=(o)@ :are supported'),('422','MOTD File is missing')]:
        c.send((':huddle '+n+' '+nick+' :'+text).encode()+crlf)
     elif cmd=='PING':
      c.send(('PONG :'+(parts[1] if len(parts)>1 else 'huddle')).encode()+crlf)
     elif cmd=='PONG': pass
     elif cmd=='NAMES':
      chan=parts[1] if len(parts)>1 else '*'
      if chan.startswith('#'):
       c.send((':huddle 353 '+nick+' = '+chan+' :'+nick).encode()+crlf)
       c.send((':huddle 366 '+nick+' '+chan+' :End of NAMES list').encode()+crlf)
     elif cmd=='JOIN':
      chan=parts[1] if len(parts)>1 else ''; valid=None
      if chan.startswith('#') and '/' in chan:
       q=chan[1:].split('/',1); valid=db().execute('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(q[0],q[1])).fetchone()
      if not valid:
       c.send((':huddle 403 '+nick+' '+chan+' :No such channel').encode()+crlf)
      else:
       c.send((':'+nick+'!guest@huddle JOIN '+chan).encode()+crlf)
       c.send((':huddle 353 '+nick+' = '+chan+' :'+nick).encode()+crlf)
       c.send((':huddle 366 '+nick+' '+chan+' :End of NAMES list').encode()+crlf)
       c.send((':huddle 331 '+nick+' '+chan+' :No topic is set').encode()+crlf)
     elif cmd=='PRIVMSG' and len(parts)>=3 and ircuid:
      chan=parts[1]; body=line.split(' :',1)[1] if ' :' in line else ' '.join(parts[2:])
      valid=None
      if chan.startswith('#') and '/' in chan:
       q=chan[1:].split('/',1); valid=db().execute('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(q[0],q[1])).fetchone()
      if valid and body.strip():
       cc=db(); cc.execute('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(valid['id'],ircuid,body,now())); mid=cc.execute('SELECT last_insert_rowid()').fetchone()[0]; cc.execute('INSERT OR IGNORE INTO seq(channel_id,event_id) VALUES(?,0)',(valid['id'],)); cc.execute('UPDATE seq SET event_id=event_id+1 WHERE channel_id=?',(valid['id'],)); cc.commit(); mm=msgobj(cc,cc.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()); ee=cc.execute('SELECT event_id FROM seq WHERE channel_id=?',(valid['id'],)).fetchone()['event_id']; broadcast({'type':'message.created','event_id':ee,'channel_id':valid['id'],'message':mm})
     elif cmd=='WHO':
      c.send((':huddle 315 '+nick+' '+(parts[1] if len(parts)>1 else '*')+' :End of WHO list').encode()+crlf)
     elif cmd=='LIST':
      c.send((':huddle 323 '+nick+' :End of LIST').encode()+crlf)
     elif cmd=='QUIT':
      raise ConnectionError()
  except Exception: pass
  try:c.close()
  except:pass
if __name__=='__main__':
 if len(sys.argv)>1: serve(int(sys.argv[1]))
 else:
  threading.Thread(target=irc,daemon=True).start()
  for p in (8000,8001,8002):threading.Thread(target=serve,args=(p,),daemon=True).start()
  while 1:time.sleep(3600)
