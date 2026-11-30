import os,re,json,time,secrets,hashlib,sqlite3,cgi,base64,struct,threading,socket
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,unquote,unquote_plus
DB='/app/data/huddle.sqlite3'; os.makedirs('/app/data',exist_ok=True)
def db():
 c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
c=db(); c.executescript('''
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password_hash TEXT,display_name TEXT,timezone TEXT DEFAULT "UTC",avatar_url TEXT DEFAULT "",status_text TEXT DEFAULT "",status_emoji TEXT DEFAULT "");
CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT "open");
CREATE TABLE IF NOT EXISTS workspace_members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT "",is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at REAL,edited_at REAL,deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
CREATE TABLE IF NOT EXISTS channel_events(channel_id INTEGER,event_id INTEGER,kind TEXT,message_id INTEGER,created_at REAL,PRIMARY KEY(channel_id,event_id));
CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));
CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS dms(id INTEGER PRIMARY KEY AUTOINCREMENT,user_a INTEGER,user_b INTEGER,channel_id INTEGER,UNIQUE(user_a,user_b));
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at REAL,data BLOB);
CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));
CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,channel_id INTEGER,pinned_by INTEGER,pinned_at REAL);
'''); c.commit(); c.close()
def uo(r): return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def ts(x): return time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime(x)) if x else None
def mo(c,r):
 a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
 rr=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall()
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':uo(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('SELECT COUNT(*) n FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()['n'],'created_at':ts(r['created_at']),'edited_at':ts(r['edited_at']),'files':[],'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(i) for i in x['ids'].split(',')]} for x in rr],'mentions':[]}
WS=[]; WLOCK=threading.RLock()
def wsframe(obj):
 b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
 if n<126:h=bytes([129,n])
 elif n<65536:h=bytes([129,126])+struct.pack('!H',n)
 else:h=bytes([129,127])+struct.pack('!Q',n)
 return h+b
def broadcast(cid,obj):
 data=wsframe(obj)
 with WLOCK:
  for ch,sk in list(WS):
   if ch==cid:
    try: sk.sendall(data)
    except: WS.remove((ch,sk))
def co(r): return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def out(self,n,x):
  b=json.dumps(x,separators=(',',':')).encode(); self.send_response(n); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.send_header('Access-Control-Allow-Origin','*'); self.end_headers(); self.wfile.write(b)
 def body(self):
  try: return json.loads(self.rfile.read(int(self.headers.get('Content-Length','0')) or 0) or b'{}')
  except: return {}
 def me(self):
  h=self.headers.get('Authorization',''); t=h[7:] if h.startswith('Bearer ') else ''
  c=db(); r=c.execute('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(t,)).fetchone(); c.close(); return r
 def need(self):
  r=self.me()
  if not r: self.out(401,{'error':'unauthorized'})
  return r
 def do_OPTIONS(self): self.send_response(204); self.end_headers()
 def do_GET(self):
  p=urlparse(self.path).path
  if p=='/api/ws':
   q=urlparse(self.path).query; mt=re.search(r'(?:^|&)token=([^&]+)',q); tok=unquote(mt.group(1)) if mt else ''
   cc=db(); ur=cc.execute('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(tok,)).fetchone(); cc.close()
   if not ur: return self.out(401,{'error':'unauthorized'})
   key=self.headers.get('Sec-WebSocket-Key')
   if not key: return self.out(400,{'error':'websocket_required'})
   accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
   sock=self.connection; sock.settimeout(0.2); subscribed=set(); seen={}
   with WLOCK: WS.append((0,sock))
   def recvn(n):
    out=b''
    while len(out)<n:
     q=sock.recv(n-len(out))
     if not q: return None
     out+=q
    return out
   def recv():
    h=recvn(2)
    if not h:return None
    ln=h[1]&127; masked=h[1]&128
    if ln==126: ln=struct.unpack('!H',recvn(2))[0]
    elif ln==127: ln=struct.unpack('!Q',recvn(8))[0]
    mk=recvn(4) if masked else b''; data=recvn(ln)
    if masked:data=bytes(data[i]^mk[i%4] for i in range(len(data)))
    return json.loads(data.decode()) if data else None
   try:
    while True:
     for scid,last in list(seen.items()):
      pc=db(); evs=pc.execute('SELECT * FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id',(scid,last)).fetchall(); pc.close()
      for ev in evs:
       sock.sendall(wsframe({'type':ev['kind'],'event_id':ev['event_id'],'channel_id':scid,'message_id':ev['message_id']})); seen[scid]=ev['event_id']
     try: msg=recv()
     except socket.timeout: continue
     if not msg: break
     typ=msg.get('type'); cid=int(msg.get('channel_id',0)); cc=db()
     head=cc.execute('SELECT COALESCE(MAX(event_id),0) n FROM channel_events WHERE channel_id=?',(cid,)).fetchone()['n']
     if typ=='subscribe':
      subscribed.add(cid); seen[cid]=head
      with WLOCK:
       for i,(old,sk) in enumerate(WS):
        if sk is sock: WS[i]=(cid,sk)
      sock.sendall(wsframe({'type':'subscribed','channel_id':cid,'head_event_id':head}))
     elif typ=='resume':
      since=int(msg.get('since_event_id',0)); rows=cc.execute('SELECT * FROM channel_events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
      for ev in rows:
       sock.sendall(wsframe({'type':ev['kind'],'event_id':ev['event_id'],'channel_id':cid,'message_id':ev['message_id']}))
      sock.sendall(wsframe({'type':'resumed','channel_id':cid,'head_event_id':head}))
     cc.close()
   except Exception: pass
   with WLOCK:
    WS[:]=[(ch,sk) for ch,sk in WS if sk is not sock]
   return
  if p=='/api/health': return self.out(200,{'status':'ok','node_id':int(os.getenv('PORT','8000'))-8000})
  if p=='/':
   b=open('/app/index.html','rb').read(); self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(b))); self.end_headers(); return self.wfile.write(b)
  r=self.need()
  if not r:return
  c=db()
  fm=re.fullmatch(r'/api/files/(\d+)(/download)?',p)
  if fm:
   z=c.execute('SELECT id,uploader_id,filename,content_type,size,created_at,data FROM files WHERE id=?',(int(fm[1]),)).fetchone()
   if not z:c.close();return self.out(404,{'error':'not_found'})
   if fm[2]:
    b=z['data']; self.send_response(200); self.send_header('Content-Type',z['content_type']); self.send_header('Content-Disposition','attachment; filename="'+z['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); c.close(); return self.wfile.write(b)
   x={'file':{'id':z['id'],'uploader_id':z['uploader_id'],'filename':z['filename'],'content_type':z['content_type'],'size':z['size'],'created_at':ts(z['created_at'])}}; c.close(); return self.out(200,x)
  if p.startswith('/api/search'):
   q=urlparse(self.path).query; term=re.search(r'(?:^|&)q=([^&]*)',q); text=unquote_plus(term.group(1)) if term else ''
   rows=c.execute('SELECT * FROM messages WHERE deleted=0 AND body LIKE ? ORDER BY created_at DESC',(f'%{text}%',)).fetchall()
   x={'results':[mo(c,z) for z in rows],'next_cursor':None}
  elif re.fullmatch(r'/api/channels/\d+/read',p):
   cid=int(p.split('/')[3]); z=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(r['id'],cid)).fetchone(); last=z['last_read_event_id'] if z else 0
   x={'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':0,'mention_count':0}}
  elif re.fullmatch(r'/api/workspaces/[^/]+/members',p):
   slug=p.split('/')[3]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
   if not w or not c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone(): c.close(); return self.out(403,{'error':'forbidden'})
   x={'members':[dict(z) for z in c.execute('SELECT user_id,role FROM workspace_members WHERE workspace_id=?',(w['id'],))]}
  elif re.fullmatch(r'/api/workspaces/[^/]+/groups',p):
   slug=p.split('/')[3]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
   if not w or not c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone(): c.close(); return self.out(403,{'error':'forbidden'})
   gs=[]
   for z in c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)):
    gs.append({'id':z['id'],'handle':z['handle'],'name':z['name'],'member_user_ids':[int(i) for i in (z['user_ids'] or '').split(',') if i]})
   x={'groups':gs}
  elif re.fullmatch(r'/api/workspaces/[^/]+/invitations',p):
   slug=p.split('/')[3]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); role=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
   if not w or not role or role['role'] not in ('owner','admin'): c.close(); return self.out(403,{'error':'forbidden'})
   now=time.time(); rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses AND (expires_at IS NULL OR expires_at>?)',(w['id'],now)).fetchall()
   x={'invitations':[{'code':z['code'],'workspace_id':z['workspace_id'],'max_uses':z['max_uses'],'uses':z['uses'],'invited_user_id':z['invited_user_id'],'expires_at':ts(z['expires_at'])} for z in rows]}
  elif re.fullmatch(r'/api/channels/\d+/pins',p):
   cid=int(p.split('/')[3]); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,r['id'])).fetchone():c.close();return self.out(403,{'error':'forbidden'})
   rows=c.execute('SELECT * FROM pins WHERE channel_id=? ORDER BY pinned_at DESC',(cid,)).fetchall()
   x={'pins':[{'message':dict(c.execute('SELECT id,channel_id,author_id,body,parent_id,created_at,edited_at FROM messages WHERE id=?',(z['message_id'],)).fetchone()),'pinned_by':z['pinned_by'],'pinned_at':ts(z['pinned_at'])} for z in rows],'next_cursor':None}
  elif p=='/api/auth/me': x={'user':uo(r)}
  elif p=='/api/workspaces':
   x={'workspaces':[dict(z) for z in c.execute('SELECT w.id,w.slug,w.name,w.owner_id,w.join_mode FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=?',(r['id'],))]}
  elif re.fullmatch(r'/api/users/\d+',p):
   z=c.execute('SELECT * FROM users WHERE id=?',(int(p.split('/')[-1]),)).fetchone()
   if not z:c.close();return self.out(404,{'error':'not_found'})
   x={'user':uo(z)}
  elif re.fullmatch(r'/api/workspaces/[^/]+',p):
   slug=p.split('/')[-1]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
   if not w:c.close();return self.out(404,{'error':'not_found'})
   if not c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone():c.close();return self.out(403,{'error':'forbidden'})
   x={'workspace':dict(w),'channels':[co(z) for z in c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],'include_archived=1' in self.path)).fetchall()],'read_state':[]}
  elif re.fullmatch(r'/api/channels/\d+/messages',p):
   cid=int(p.split('/')[3]); rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND parent_id IS NULL AND deleted=0 ORDER BY created_at DESC',(cid,)).fetchall(); x={'messages':[mo(c,z) for z in rows],'next_cursor':None}
  elif re.fullmatch(r'/api/messages/\d+/replies',p):
   mid=int(p.split('/')[3]); rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY created_at',(mid,)); x={'replies':[mo(c,z) for z in rows],'next_cursor':None}
  elif re.fullmatch(r'/api/channels/\d+/members',p):
   cid=int(p.split('/')[3]); x={'members':[uo(z) for z in c.execute('SELECT u.* FROM users u JOIN channel_members m ON m.user_id=u.id WHERE m.channel_id=?',(cid,))]}
  else:c.close();return self.out(404,{'error':'not_found'})
  c.close(); self.out(200,x)
 def do_POST(self):
  p=urlparse(self.path).path; d={} if p=='/api/files' else self.body()
  if p=='/api/auth/register':
   if not re.fullmatch(r'[A-Za-z0-9_]{1,32}',str(d.get('username',''))) or len(str(d.get('password','')))<8:return self.out(400,{'error':'invalid'})
   c=db()
   try:c.execute('INSERT INTO users(username,password_hash,display_name) VALUES(?,?,?)',(d['username'],hashlib.sha256(d['password'].encode()).hexdigest(),d.get('display_name',d['username']))); uid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens(token,user_id,created_at) VALUES(?,?,?)',(t,uid,time.time()));c.commit()
   except sqlite3.IntegrityError:c.close();return self.out(409,{'error':'duplicate'})
   z=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone();c.close();return self.out(201,{'user':uo(z),'token':t})
  if p=='/api/auth/login':
   c=db();z=c.execute('SELECT * FROM users WHERE username=? AND password_hash=?',(d.get('username'),hashlib.sha256(str(d.get('password','')).encode()).hexdigest())).fetchone()
   if not z:c.close();return self.out(401,{'error':'invalid_credentials'})
   t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens(token,user_id,created_at) VALUES(?,?,?)',(t,z['id'],time.time()));c.commit();c.close();return self.out(200,{'user':uo(z),'token':t})
  r=self.need()
  if not r:return
  c=db()
  rm=re.fullmatch(r'/api/channels/(\d+)/read',p)
  if rm:
   cid=int(rm[1]); val=int(d.get('last_read_event_id',0)); z=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(r['id'],cid)).fetchone(); old=z['last_read_event_id'] if z else 0; val=max(old,val); c.execute('INSERT OR REPLACE INTO read_state VALUES(?,?,?)',(r['id'],cid,val)); c.commit(); c.close(); return self.out(200,{'read_state':{'channel_id':cid,'last_read_event_id':val,'unread_count':0,'mention_count':0}})
  gm=re.fullmatch(r'/api/workspaces/([^/]+)/groups',p)
  if gm:
   slug=gm[1]; w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); member=c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
   if not w or not member: c.close(); return self.out(403,{'error':'forbidden'})
   h=d.get('handle'); name=d.get('name'); ids=d.get('user_ids',[])
   if not isinstance(h,str) or not re.fullmatch(r'[A-Za-z0-9_-]{2,64}',h) or not isinstance(name,str) or not isinstance(ids,list): c.close(); return self.out(400,{'error':'invalid_group'})
   try:c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],h,name,r['id'],','.join(str(int(i)) for i in ids)));c.commit(); gid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   except sqlite3.IntegrityError:c.close();return self.out(409,{'error':'group_exists'})
   c.close();return self.out(201,{'group':{'id':gid,'handle':h,'name':name,'member_user_ids':[int(i) for i in ids]}})
  im=re.fullmatch(r'/api/workspaces/([^/]+)/invitations',p)
  if im:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(im[1],)).fetchone(); role=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
   if not w or not role or role['role'] not in ('owner','admin'): c.close();return self.out(403,{'error':'forbidden'})
   code=secrets.token_urlsafe(12); maxuses=int(d.get('max_uses',1)); exp=time.time()+int(d['expires_in_seconds']) if d.get('expires_in_seconds') else None; iid=d.get('invited_user_id')
   c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],r['id'],exp,maxuses,0,iid));c.commit();c.close()
   return self.out(201,{'invitation':{'code':code,'workspace_id':w['id'],'max_uses':maxuses,'uses':0,'invited_user_id':iid,'expires_at':ts(exp)}})
  ac=re.fullmatch(r'/api/invitations/([^/]+)/accept',p)
  if ac:
   z=c.execute('SELECT * FROM invitations WHERE code=?',(ac[1],)).fetchone()
   if not z or z['revoked'] or z['uses']>=z['max_uses'] or (z['expires_at'] and z['expires_at']<time.time()):c.close();return self.out(404,{'error':'invitation_not_found'})
   if z['invited_user_id'] and z['invited_user_id']!=r['id']:c.close();return self.out(403,{'error':'targeted_invitation'})
   c.execute('INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)',(z['workspace_id'],r['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(z['code'],));c.commit();c.close();return self.out(200,{'accepted':True})
  am=re.fullmatch(r'/api/channels/(\d+)/(archive|unarchive)',p)
  if am:
   cid=int(am[1]); ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   if ch['owner_id']!=r['id']:c.close();return self.out(403,{'error':'owner_required'})
   val=1 if am[2]=='archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,cid));c.commit();z=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();c.close();return self.out(200,{'channel':co(z)})
  lm=re.fullmatch(r'/api/channels/(\d+)/leave',p)
  if lm:
   cid=int(lm[1]);ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,r['id']));c.commit();c.close();return self.out(200,{'channel':co(ch)})
  jm=re.fullmatch(r'/api/channels/(\d+)/join',p)
  if jm:
   cid=int(jm[1]); ch=c.execute('SELECT c.*,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   wm=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone()
   if ch['is_private'] or (wm and wm['role']=='guest') or (not wm and ch['join_mode']!='open'):c.close();return self.out(403,{'error':'forbidden'})
   if not wm:c.execute('INSERT OR IGNORE INTO workspace_members VALUES(?,?,?)',(ch['workspace_id'],r['id'],'member'))
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,r['id']));c.commit();c.close();return self.out(200,{'channel':co(ch)})
  if p=='/api/dms':
   uid=d.get('user_id')
   if not isinstance(uid,int): return self.out(400,{'error':'invalid_user'})
   a,b=sorted((r['id'],uid)); z=c.execute('SELECT channel_id FROM dms WHERE user_a=? AND user_b=?',(a,b)).fetchone()
   if z:c.close();return self.out(200,{'channel_id':z['channel_id']})
   c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(a)+'-'+str(b))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
   c.execute('INSERT INTO dms(user_a,user_b,channel_id) VALUES(?,?,?)',(a,b,cid)); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,b)); c.commit();c.close();return self.out(200,{'channel_id':cid})
  if p=='/api/files':
   try:
    n=int(self.headers.get('Content-Length','0'))
    if n>10*1024*1024+1024*1024: self.rfile.read(n); return self.out(413,{'error':'file_too_large'})
    rawbody=self.rfile.read(n); ctline=self.headers.get('Content-Type','')
    bm=re.search(r'boundary=([^;]+)',ctline)
    if not bm: return self.out(400,{'error':'file_required'})
    boundary=b'--'+bm.group(1).strip().strip('"').encode()
    part=next((x for x in rawbody.split(boundary) if b'Content-Disposition:' in x and b'name="file"' in x),None)
    if not part: return self.out(400,{'error':'file_required'})
    head,raw=part.split(b'\r\n\r\n',1); raw=raw.rstrip(b'\r\n-')
    dm=re.search(rb'filename="([^"]*)"',head); cm=re.search(rb'Content-Type:\s*([^\r\n]+)',head,re.I)
    fn=(dm.group(1).decode('utf-8','replace') if dm else 'upload'); fct=(cm.group(1).decode().strip() if cm else 'application/octet-stream')
   except Exception: return self.out(400,{'error':'invalid_upload'})
   if len(raw)>10*1024*1024:return self.out(413,{'error':'file_too_large'})
   now=time.time(); c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(r['id'],fn,fct,len(raw),now,raw)); fid=c.execute('SELECT last_insert_rowid()').fetchone()[0];c.commit();c.close()
   return self.out(201,{'file':{'id':fid,'uploader_id':r['id'],'filename':fn,'content_type':fct,'size':len(raw),'created_at':ts(now)}})
  pm=re.fullmatch(r'/api/messages/(\d+)/pin',p)
  if pm:
   mid=int(pm[1]); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
   if not msg:c.close();return self.out(404,{'error':'not_found'})
   c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?,?)',(mid,msg['channel_id'],r['id'],time.time()));c.commit();z=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone();c.close();return self.out(200,{'pin':{'message_id':mid,'pinned_by':z['pinned_by'],'pinned_at':ts(z['pinned_at'])}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/channels',p)
  if m:
   if not re.fullmatch(r'[a-z0-9-]{1,32}',str(d.get('name',''))) or not isinstance(d.get('topic',''),str) or len(d.get('topic',''))>250:return self.out(400,{'error':'invalid_channel'})
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[1],)).fetchone()
   if not w:return self.out(404,{'error':'not_found'})
   try:c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],d.get('name'),int(bool(d.get('is_private'))),d.get('topic','')));c.commit();z=c.execute('SELECT * FROM channels WHERE id=?',(c.execute('SELECT last_insert_rowid()').fetchone()[0],)).fetchone()
   except sqlite3.IntegrityError:c.close();return self.out(409,{'error':'duplicate'})
   c.close();return self.out(201,{'channel':co(z)})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',p)
  if m:
   body=str(d.get('body',''))
   if body.startswith('/') and not body.startswith('//'):
    if body.startswith('/me '): d['body']=body
    elif body.startswith('/shrug'):
     text=body[6:].strip(); d['body']=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
    elif body in ('/topic','/archive','/unarchive') or body.startswith('/invite '):
     return self.out(201,{'message':None,'channel':{'id':int(m[1])}})
    else:return self.out(400,{'error':'unknown_command'})
   elif body.startswith('//'): d['body']=body[1:]
   if not str(d.get('body','')).strip():return self.out(400,{'error':'empty_message'})
   ch=c.execute('SELECT * FROM channels WHERE id=?',(int(m[1]),)).fetchone()
   if ch['is_archived']:return self.out(423,{'error':'archived'})
   fids=d.get('file_ids',[])
   if not isinstance(fids,list): return self.out(400,{'error':'invalid_files'})
   for fid in fids:
    f=c.execute('SELECT * FROM files WHERE id=? AND uploader_id=?',(fid,r['id'])).fetchone()
    if not f or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone(): c.close(); return self.out(400,{'error':'invalid_file_attachment'})
   c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(ch['id'],r['id'],d['body'],d.get('parent_id'),time.time()));c.commit();z=c.execute('SELECT * FROM messages WHERE id=?',(c.execute('SELECT last_insert_rowid()').fetchone()[0],)).fetchone(); [c.execute('INSERT INTO message_files VALUES(?,?)',(z['id'],fid)) for fid in fids]; ev=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?',(ch['id'],)).fetchone()['n']; kind='message.reply' if z['parent_id'] else 'message.created'; c.execute('INSERT INTO channel_events VALUES(?,?,?,?,?)',(ch['id'],ev,kind,z['id'],time.time())); c.commit(); broadcast(ch['id'],{'type':kind,'event_id':ev,'channel_id':ch['id'],'message_id':z['id'],'body':z['body']}); o=mo(c,z);c.close();return self.out(201,{'message':o})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions',p)
  if m:
   c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(int(m[1]),r['id'],d.get('emoji')));c.commit();q=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(int(m[1]),)).fetchall();c.close();return self.out(200,{'reactions':[{'emoji':z['emoji'],'count':z['n'],'user_ids':[int(i) for i in z['ids'].split(',')]} for z in q]})
  c.close();self.out(404,{'error':'not_found'})
 def do_PATCH(self):
  p=urlparse(self.path).path;d=self.body();r=self.need()
  if not r:return
  c=db()
  if p=='/api/users/me':
   allowed={'display_name':100,'timezone':64,'avatar_url':500,'status_text':250,'status_emoji':32}; validtz={'UTC','GMT','Etc/UTC','America/New_York','America/Los_Angeles','Europe/London','Asia/Tokyo','Australia/Sydney'}
   if any(k not in allowed or not isinstance(v,str) or len(v)>allowed[k] for k,v in d.items()) or ('timezone' in d and d['timezone'] not in validtz): return self.out(400,{'error':'invalid_profile'})
   sets=[k+'=?' for k in d]; vals=[d[k] for k in d]+[r['id']]
   if sets:c.execute('UPDATE users SET '+','.join(sets)+' WHERE id=?',vals);c.commit()
   z=c.execute('SELECT * FROM users WHERE id=?',(r['id'],)).fetchone();c.close();return self.out(200,{'user':uo(z)})
  cm=re.fullmatch(r'/api/channels/(\d+)',p)
  if cm:
   cid=int(cm[1]); ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
   if not ch:c.close();return self.out(404,{'error':'not_found'})
   member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,r['id'])).fetchone()
   if not member and ch['owner_id']!=r['id']:c.close();return self.out(403,{'error':'forbidden'})
   topic=d.get('topic')
   if not isinstance(topic,str) or len(topic)>250:c.close();return self.out(400,{'error':'invalid_topic'})
   c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,cid));c.commit();z=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();c.close();return self.out(200,{'channel':co(z)})
  rm=re.fullmatch(r'/api/workspaces/([^/]+)/members/(\d+)',p)
  if rm:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(rm[1],)).fetchone(); actor=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None; role=d.get('role')
   if not w or not actor or actor['role'] not in ('owner','admin') or role not in ('owner','admin','member','guest') or role=='owner': c.close(); return self.out(400 if role=='owner' else 403,{'error':'forbidden'})
   c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],int(rm[2])));c.commit();c.close();return self.out(200,{'member':{'user_id':int(rm[2]),'role':role}})
  rg=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',p)
  if rg:
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(rg[1],)).fetchone(); z=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],rg[2])).fetchone() if w else None
   actor=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
   if not z or not actor or (z['creator_id']!=r['id'] and actor['role']!='owner'):c.close();return self.out(403,{'error':'forbidden'})
   ids=d.get('user_ids',z['user_ids']); name=d.get('name',z['name']);c.execute('UPDATE groups SET name=?,user_ids=? WHERE id=?',(name,','.join(str(int(i)) for i in ids),z['id']));c.commit();c.close();return self.out(200,{'group':{'id':z['id'],'handle':z['handle'],'name':name,'member_user_ids':[int(i) for i in ids]}})
  m=re.fullmatch(r'/api/messages/(\d+)',p)
  if m:
   z=c.execute('SELECT * FROM messages WHERE id=?',(int(m[1]),)).fetchone()
   if not z:return self.out(404,{'error':'not_found'})
   c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(d.get('body'),time.time(),z['id']));c.commit();o=mo(c,c.execute('SELECT * FROM messages WHERE id=?',(z['id'],)).fetchone());c.close();return self.out(200,{'message':o})
  c.close();self.out(404,{'error':'not_found'})
 def do_DELETE(self):
  r=self.need()
  if not r:return
  m=re.fullmatch(r'/api/messages/(\d+)',urlparse(self.path).path)
  if m:
   c=db();c.execute('UPDATE messages SET deleted=1 WHERE id=?',(int(m[1]),));c.commit();c.close();return self.out(200,{'deleted':True})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',urlparse(self.path).path)
  if m:
   c=db(); c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(int(m[1]),r['id'],unquote(m[2]))); c.commit()
   q=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(int(m[1]),)).fetchall(); c.close()
   return self.out(200,{'reactions':[{'emoji':z['emoji'],'count':z['n'],'user_ids':[int(i) for i in z['ids'].split(',')]} for z in q]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations/([^/]+)',urlparse(self.path).path)
  if m:
   c=db(); z=c.execute('SELECT * FROM invitations i JOIN workspaces w ON w.id=i.workspace_id WHERE i.code=?',(m[2],)).fetchone()
   if not z or z['owner_id']!=r['id']: c.close(); return self.out(403,{'error':'forbidden'})
   c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(m[2],));c.commit();c.close();return self.out(200,{'deleted':True})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',urlparse(self.path).path)
  if m:
   c=db();c.execute('DELETE FROM groups WHERE handle=?',(m[2],));c.commit();c.close();return self.out(200,{'deleted':True})
  pm=re.fullmatch(r'/api/messages/(\d+)/pin',urlparse(self.path).path)
  if pm:
   c=db();c.execute('DELETE FROM pins WHERE message_id=?',(int(pm[1]),));c.commit();c.close();return self.out(200,{'unpinned':True})
  self.out(404,{'error':'not_found'})
if __name__=='__main__': ThreadingHTTPServer(('127.0.0.1',int(os.getenv('PORT','8000'))),H).serve_forever()
