#!/usr/bin/env python3
import os,sys,json,sqlite3,socket,secrets,hashlib,re,datetime,threading,urllib.parse,base64,struct
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
DB='/app/data/huddle.db'
os.makedirs('/app/data',exist_ok=True)
lock=threading.RLock()
OPEN_WS=set()
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,timeout=30,check_same_thread=False); c.row_factory=sqlite3.Row; return c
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
  CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
  CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,type TEXT,message_id INTEGER,created_at TEXT);
  CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id)); CREATE TABLE IF NOT EXISTS ws_presence(user_id INTEGER PRIMARY KEY,opened_at TEXT); CREATE TABLE IF NOT EXISTS profile_events(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,user_json TEXT,created_at TEXT); CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER, UNIQUE(workspace_id,handle)); CREATE TABLE IF NOT EXISTS group_members(group_id INTEGER,user_id INTEGER,PRIMARY KEY(group_id,user_id)); CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0); CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB,attached INTEGER DEFAULT 0); CREATE TABLE IF NOT EXISTS dm_pairs(user1 INTEGER,user2 INTEGER,channel_id INTEGER,PRIMARY KEY(user1,user2));''')
  c.commit(); c.close()
def userobj(r):
 return {k:r[k] for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def channelobj(r): return {k:(bool(r[k]) if k in ('is_private','is_dm','is_archived') else r[k]) for k in ['id','workspace_id','name','is_private','is_dm','topic','is_archived']}
def emit_event(c,cid,kind,mid=None):
 seq=c.execute('select coalesce(max(event_id),0)+1 from events where channel_id=?',(cid,)).fetchone()[0]
 c.execute('insert into events(channel_id,event_id,type,message_id,created_at) values(?,?,?,?,?)',(cid,seq,kind,mid,now()))
def resolved_mentions(c,r):
 body=r['body']; ids=[]
 if '@channel' in body:
  ids += [x[0] for x in c.execute('select user_id from channel_members where channel_id=? and user_id<>?',(r['channel_id'],r['author_id']))]
 if '@here' in body:
  ids += [x[0] for x in c.execute('select cm.user_id from channel_members cm join ws_presence wp on wp.user_id=cm.user_id where cm.channel_id=? and cm.user_id<>?',(r['channel_id'],r['author_id']))]
 for m in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',body):
  if m in ('channel','here'): continue
  g=c.execute('select g.id from groups g join channels ch on ch.workspace_id=g.workspace_id where ch.id=? and g.handle=?',(r['channel_id'],m)).fetchone()
  if g:
   ids += [x[0] for x in c.execute('select gm.user_id from group_members gm join channel_members cm on cm.user_id=gm.user_id where gm.group_id=? and cm.channel_id=? and gm.user_id<>?',(g[0],r['channel_id'],r['author_id']))]; continue
  x=c.execute('select u.id from users u join members wm on wm.user_id=u.id join channels ch on ch.workspace_id=wm.workspace_id where ch.id=? and u.username=? and u.id<>?',(r['channel_id'],m,r['author_id'])).fetchone()
  if x: ids.append(x[0])
 return list(dict.fromkeys(ids))
def msgobj(c,r):
 u=c.execute('select * from users where id=?',(r['author_id'],)).fetchone()
 rx=[]
 for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(r['id'],)):
  rx.append({'emoji':x['emoji'],'count':x['n'],'user_ids':[z[0] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(r['id'],x['emoji']))]})
 files=[{k:x[k] for k in ('id','uploader_id','filename','content_type','size','created_at')} for x in c.execute('select * from files where attached=?',(r['id'],))]; return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':c.execute('select count(*) from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()[0],'created_at':r['created_at'],'edited_at':r['edited_at'],'files':files,'reactions':rx,'mentions':resolved_mentions(c,r)}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def sendj(self,status,obj):
  b=json.dumps(obj,separators=(',',':')).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
 def auth(self):
  t=self.headers.get('Authorization','')
  if not t.startswith('Bearer '): return None
  with lock:
   c=db(); r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(t[7:],)).fetchone(); c.close(); return r
 def reqpath(self):
  return urllib.parse.urlparse(self.path)
 def do_GET(self):
  p=self.reqpath(); path=p.path
  if path=='/api/ws' and self.headers.get('Upgrade','').lower()=='websocket':
   token=urllib.parse.parse_qs(p.query).get('token',[''])[0].removeprefix('Bearer ')
   c=db(); ok=c.execute('select user_id from tokens where token=?',(token,)).fetchone();c.close()
   if not ok:return self.sendj(401,{'error':'unauthorized'})
   uid=ok[0]; pc0=db(); global_seq=pc0.execute('select coalesce(max(id),0) from profile_events').fetchone()[0]; pc0.close(); OPEN_WS.add(uid); pc=db();pc.execute('insert or replace into ws_presence(user_id,opened_at) values(?,?)',(uid,now()));pc.commit();pc.close()
   key=self.headers.get('Sec-WebSocket-Key','');accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers();self.connection.settimeout(.1)
   def out(o):
    d=json.dumps(o,separators=(',',':')).encode();n=len(d);h=bytearray([129])
    if n<126:h.append(n)
    else:h.extend([126,(n>>8)&255,n&255])
    self.connection.sendall(bytes(h)+d)
   subs={}; running=True
   try:
    while running:
     try:
      h=self.connection.recv(2)
      if h:
       n=h[1]&127
       if n==126:n=struct.unpack('>H',self.connection.recv(2))[0]
       mask=self.connection.recv(4) if h[1]&128 else b'';d=self.connection.recv(n)
       if mask:d=bytes(d[i]^mask[i%4] for i in range(n))
       q=json.loads(d.decode());typ=q.get('type');cid=int(q.get('channel_id',0))
       if typ=='subscribe':
        subs[cid]=0;cc=db();head=cc.execute('select coalesce(max(event_id),0) from events where channel_id=?',(cid,)).fetchone()[0];cc.close();out({'type':'subscribed','channel_id':cid,'head_event_id':head});subs[cid]=head
       elif typ=='resume':
        since=int(q.get('since_event_id',0));cc=db();rows=cc.execute('select event_id,type,channel_id,message_id from events where channel_id=? and event_id>? order by event_id',(cid,since)).fetchall();head=cc.execute('select coalesce(max(event_id),0) from events where channel_id=?',(cid,)).fetchone()[0]
        for e in rows:
         ev={'type':e['type'],'event_id':e['event_id'],'channel_id':cid,'message_id':e['message_id']}
         if e['message_id']:
          er=cc.execute('select body from messages where id=?',(e['message_id'],)).fetchone();ev['body']=er['body'] if er else ''
         out(ev)
        out({'type':'resumed','channel_id':cid,'head_event_id':head});cc.close();subs[cid]=head
     except (socket.timeout,TimeoutError):pass
     except Exception: running=False
     gc=db(); prows=gc.execute('select id,user_json from profile_events where id>? order by id',(global_seq,)).fetchall(); gc.close()
     for pe in prows:
      out({'type':'user.updated','user':json.loads(pe['user_json'])}); global_seq=pe['id']
     for cid,last in list(subs.items()):
      cc=db();rows=cc.execute('select event_id,type,channel_id,message_id from events where channel_id=? and event_id>? order by event_id',(cid,last)).fetchall()
      for e in rows:
       ev={'type':e['type'],'event_id':e['event_id'],'channel_id':cid,'message_id':e['message_id']}
       if e['message_id']:
        er=cc.execute('select body from messages where id=?',(e['message_id'],)).fetchone();ev['body']=er['body'] if er else ''
       out(ev);subs[cid]=e['event_id']
      cc.close()
   finally:
    OPEN_WS.discard(uid)
   return
  if path=='/api/health': return self.sendj(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
  if path=='/': return self.html()
  u=self.auth()
  if path=='/api/auth/me':
   return self.sendj(200,{'user':userobj(u)}) if u else self.sendj(401,{'error':'unauthorized'})
  if path.startswith('/api/users/'):
   try: uid=int(path.split('/')[3])
   except: return self.sendj(404,{'error':'not found'})
   c=db(); r=c.execute('select * from users where id=?',(uid,)).fetchone(); c.close()
   return self.sendj(200,{'user':userobj(r)}) if r else self.sendj(404,{'error':'not found'})
  if not u: return self.sendj(401,{'error':'unauthorized'})
  with lock:
   c=db()
   m=re.match(r'/api/channels/(\d+)/members$',path)
   if m:
    ch=c.execute('select * from channels where id=?',(int(m.group(1)),)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    rows=c.execute('select u.* from channel_members cm join users u on u.id=cm.user_id where cm.channel_id=?',(ch['id'],)).fetchall();c.close();return self.sendj(200,{'members':[userobj(x) for x in rows]})
   c.close()
  with lock:
   c=db()
   m=re.match(r'/api/channels/(\d+)/pins$',path)
   if m:
    cid=int(m.group(1)); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    if ch['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(cid,u['id'])).fetchone():c.close();return self.sendj(403,{'error':'forbidden'})
    rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(cid,)).fetchall()
    out=[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows];c.close();return self.sendj(200,{'pins':out,'next_cursor':None})
   m=re.match(r'/api/files/(\d+)(/download)?$',path)
   if m:
    f=c.execute('select * from files where id=?',(int(m.group(1)),)).fetchone()
    if not f:c.close();return self.sendj(404,{'error':'not found'})
    if m.group(2):
     data=f['data'];c.close();self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
    out={k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')};c.close();return self.sendj(200,{'file':out})
   if path=='/api/workspaces':
    rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(u['id'],)).fetchall()
    c.close(); return self.sendj(200,{'workspaces':[dict(x) for x in rows]})
   m=re.match(r'/api/workspaces/([^/]+)/members$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    rows=c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall(); c.close()
    return self.sendj(200,{'members':[{'user_id':x['user_id'],'role':x['role']} for x in rows]})
   m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    gs=c.execute('select * from groups where workspace_id=?',(w['id'],)).fetchall();out=[{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[x[0] for x in c.execute('select user_id from group_members where group_id=?',(g['id'],))]} for g in gs];c.close();return self.sendj(200,{'groups':out})
   m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not role or role['role'] not in ('owner','admin'):c.close();return self.sendj(403,{'error':'forbidden'})
    rows=c.execute('select code,workspace_id,created_by,expires_at,max_uses,uses,invited_user_id from invitations where workspace_id=? and revoked=0 and (expires_at is null or expires_at>?)',(w['id'],now())).fetchall();c.close();return self.sendj(200,{'invitations':[dict(x) for x in rows]})
   m=re.match(r'/api/workspaces/([^/]+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w: c.close(); return self.sendj(404,{'error':'not found'})
    include=urllib.parse.parse_qs(p.query).get('include_archived',['0'])[0] in ('1','true'); cs=c.execute('select * from channels where workspace_id=? and (is_archived=0 or ?)',(w['id'],include)).fetchall(); cm={x[0] for x in c.execute('select channel_id from channel_members where user_id=?',(u['id'],))}; cs=[x for x in cs if not x['is_private'] or x['id'] in cm]
    c.close(); return self.sendj(200,{'workspace':dict(w),'channels':[channelobj(x) for x in cs],'read_state':[]})
   m=re.match(r'/api/messages/(\d+)/pin$',path)
   if m:
    mid=int(m.group(1));r=c.execute('select * from messages where id=?',(mid,)).fetchone()
    if not r:c.close();return self.sendj(404,{'error':'not found'})
    c.execute('insert or ignore into pins values(?,?,?)',(mid,u['id'],now()));c.commit();x=c.execute('select * from pins where message_id=?',(mid,)).fetchone();c.close();return self.sendj(200,{'pin':{'message_id':mid,'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']}})
   m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',path)
   if m:
    ch=c.execute('select * from channels where id=?',(int(m.group(1)),)).fetchone()
    w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone() if ch else None
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    if w['owner_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    val=1 if m.group(2)=='archive' else 0;c.execute('update channels set is_archived=? where id=?',(val,ch['id']));emit_event(c,ch['id'],'channel.archived' if val else 'channel.unarchived');c.commit();r=c.execute('select * from channels where id=?',(ch['id'],)).fetchone();c.close();return self.sendj(200,{'channel':channelobj(r)})
   m=re.match(r'/api/channels/(\d+)/leave$',path)
   if m:
    cid=int(m.group(1));ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    c.execute('delete from channel_members where channel_id=? and user_id=?',(cid,u['id']));emit_event(c,cid,'member.left');c.commit();c.close();return self.sendj(200,{'channel':channelobj(ch)})
   m=re.match(r'/api/channels/(\d+)/read$',path)
   if m:
    cid=int(m.group(1));x=c.execute('select last_read_event_id from read_state where user_id=? and channel_id=?',(u['id'],cid)).fetchone();v=x[0] if x else 0;head=c.execute('select coalesce(max(event_id),0) from events where channel_id=?',(cid,)).fetchone()[0];mentions=c.execute('select count(*) from messages where channel_id=? and author_id<>? and deleted=0 and body like ?',(cid,u['id'],'%@'+u['username']+'%')).fetchone()[0];c.close();return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':v,'unread_count':max(0,head-v),'mention_count':mentions}})
   m=re.match(r'/api/channels/(\d+)/messages',path)
   if m:
    q=urllib.parse.parse_qs(p.query); lim=int(q.get('limit',['50'])[0]); cur=q.get('cursor',[None])[0];
    if lim<1 or lim>200 or (cur is not None and (not cur.isdigit())):c.close();return self.sendj(400,{'error':'invalid pagination'})
    args=[int(m.group(1))]; sql='select * from messages where channel_id=? and deleted=0 and parent_id is null';
    if cur:sql+=' and id<?';args.append(int(cur))
    sql+=' order by id desc limit ?';args.append(lim+1);rows=c.execute(sql,args).fetchall(); more=len(rows)>lim;rows=rows[:lim];out=[msgobj(c,x) for x in rows];c.close();return self.sendj(200,{'messages':out,'next_cursor':str(rows[-1]['id']) if more and rows else None})
   m=re.match(r'/api/messages/(\d+)/replies',path)
   if m:
    q=urllib.parse.parse_qs(p.query);lim=int(q.get('limit',['50'])[0]);cur=q.get('cursor',[None])[0];
    if lim<1 or lim>200 or (cur is not None and not cur.isdigit()):c.close();return self.sendj(400,{'error':'invalid pagination'})
    args=[int(m.group(1))];sql='select * from messages where parent_id=? and deleted=0';
    if cur:sql+=' and id>?';args.append(int(cur))
    sql+=' order by id limit ?';args.append(lim+1);rows=c.execute(sql,args).fetchall();more=len(rows)>lim;rows=rows[:lim];out=[msgobj(c,x) for x in rows];c.close();return self.sendj(200,{'replies':out,'next_cursor':str(rows[-1]['id']) if more and rows else None})
   m=re.match(r'/api/channels/(\d+)/read$',path)
   if m:
    cid=int(m.group(1));x=c.execute('select last_read_event_id from read_state where user_id=? and channel_id=?',(u['id'],cid)).fetchone();v=x[0] if x else 0;head=c.execute('select coalesce(max(event_id),0) from events where channel_id=?',(cid,)).fetchone()[0];mentions=c.execute('select count(*) from messages where channel_id=? and author_id<>? and deleted=0 and body like ?',(cid,u['id'],'%@'+u['username']+'%')).fetchone()[0];c.close();return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':v,'unread_count':max(0,head-v),'mention_count':mentions}})
   if path=='/api/search':
    qp=urllib.parse.parse_qs(p.query);q=qp.get('q',[''])[0]
    try:lim=int(qp.get('limit',['50'])[0])
    except:lim=0
    cur=qp.get('cursor',[None])[0]
    if lim<1 or lim>200 or (cur is not None and not cur.isdigit()):c.close();return self.sendj(400,{'error':'invalid pagination'})
    sql='select m.* from messages m join channel_members cm on cm.channel_id=m.channel_id where cm.user_id=? and m.deleted=0 and m.body like ?';args=[u['id'],'%'+q+'%']
    if qp.get('workspace_id'):sql+=' and m.channel_id in (select id from channels where workspace_id=?)';args.append(int(qp['workspace_id'][0]))
    if cur:sql+=' and m.id<?';args.append(int(cur))
    sql+=' order by m.id desc limit ?';args.append(lim+1);rows=c.execute(sql,args).fetchall();more=len(rows)>lim;rows=rows[:lim];out=[msgobj(c,x) for x in rows];c.close();return self.sendj(200,{'results':out,'next_cursor':str(rows[-1]['id']) if more and rows else None})
   c.close()
  return self.sendj(404,{'error':'not found'})
 def do_POST(self):
  path=self.reqpath().path; b={} if self.headers.get('Content-Type','').lower().startswith('multipart/') else self.body()
  if path=='/api/auth/register':
   if not re.fullmatch(r'[A-Za-z0-9_]+',str(b.get('username',''))) or len(str(b.get('password','')))<8:return self.sendj(400,{'error':'invalid'})
   with lock:
    c=db()
    try:
     c.execute('insert into users(username,password,display_name) values(?,?,?)',(b['username'],hashlib.sha256(b['password'].encode()).hexdigest(),b.get('display_name') or b['username'])); c.commit()
    except sqlite3.IntegrityError: c.close(); return self.sendj(409,{'error':'duplicate'})
    u=c.execute('select * from users where username=?',(b['username'],)).fetchone(); t=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(t,u['id'])); c.commit(); c.close()
   return self.sendj(201,{'user':userobj(u),'token':t})
  if path=='/api/auth/login':
   c=db(); u=c.execute('select * from users where username=? and password=?',(b.get('username'),hashlib.sha256(str(b.get('password','')).encode()).hexdigest())).fetchone()
   if not u:c.close();return self.sendj(401,{'error':'invalid'})
   t=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(t,u['id']));c.commit();c.close();return self.sendj(200,{'user':userobj(u),'token':t})
  u=self.auth()
  if not u:return self.sendj(401,{'error':'unauthorized'})
  if re.match(r'/api/workspaces/[^/]+/transfer_ownership$',path):
   slug=path.split('/')[3]
   with lock:
    c=db(); w=c.execute('select * from workspaces where slug=?',(slug,)).fetchone(); target=b.get('new_owner_id')
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    tr=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone()
    if not actor or actor['role']!='owner':c.close();return self.sendj(403,{'error':'forbidden'})
    if not tr or tr['role']!='admin':c.close();return self.sendj(400,{'error':'target must be admin'})
    c.execute("update members set role='admin' where workspace_id=? and user_id=?",(w['id'],u['id'])); c.execute("update members set role='owner' where workspace_id=? and user_id=?",(w['id'],target)); c.execute('update workspaces set owner_id=? where id=?',(target,w['id'])); c.commit(); r=c.execute('select * from workspaces where id=?',(w['id'],)).fetchone(); c.close(); return self.sendj(200,{'workspace':dict(r)})
  if path=='/api/dms':
   target=b.get('user_id')
   if not target or int(target)==u['id']:return self.sendj(400,{'error':'invalid user'})
   with lock:
    c=db(); a,bid=sorted((u['id'],int(target)));r=c.execute('select channel_id from dm_pairs where user1=? and user2=?',(a,bid)).fetchone()
    if r:c.close();return self.sendj(200,{'channel_id':r['channel_id']})
    cur=c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(0,'dm-'+str(a)+'-'+str(bid)));cid=cur.lastrowid;c.execute('insert into dm_pairs values(?,?,?)',(a,bid,cid));c.execute('insert into channel_members values(?,?),(?,?)',(cid,a,cid,bid));c.commit();c.close();return self.sendj(200,{'channel_id':cid})
  if path=='/api/files':
   ct=self.headers.get('Content-Type',''); m=re.search(r'boundary=([^;]+)',ct)
   if not m:return self.sendj(400,{'error':'multipart required'})
   raw=self.rfile.read(int(self.headers.get('Content-Length','0'))); boundary=m.group(1).strip('"').encode(); parts=raw.split(b'--'+boundary)
   payload=None; filename='upload';ctype='application/octet-stream'
   for part in parts:
    if b'filename=' in part:
     head,data=part.split(b'\r\n\r\n',1); data=data.rstrip(b'\r\n-'); fm=re.search(br'filename="([^"]*)"',head); tm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I); filename=fm.group(1).decode() if fm else filename;ctype=tm.group(1).decode() if tm else ctype;payload=data;break
   if payload is None:return self.sendj(400,{'error':'file required'})
   if len(payload)>10*1024*1024:return self.sendj(413,{'error':'too large'})
   with lock:
    c=db();cur=c.execute('insert into files(uploader_id,filename,content_type,size,created_at,data) values(?,?,?,?,?,?)',(u['id'],filename,ctype,len(payload),now(),payload));fid=cur.lastrowid;c.commit();f=c.execute('select * from files where id=?',(fid,)).fetchone();c.close();return self.sendj(201,{'file':{k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}})
  m=re.match(r'/api/workspaces/([^/]+)/groups$',path)
  if m:
   with lock:
    c=db();w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone();role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not role:c.close();return self.sendj(403,{'error':'forbidden'})
    try:cur=c.execute('insert into groups(workspace_id,handle,name,creator_id) values(?,?,?,?)',(w['id'],b.get('handle'),b.get('name'),u['id']));gid=cur.lastrowid;c.executemany('insert into group_members values(?,?)',[(gid,int(x)) for x in (b.get('user_ids') or [])]);c.commit()
    except sqlite3.IntegrityError:c.close();return self.sendj(409,{'error':'duplicate'})
    out={'id':gid,'handle':b.get('handle'),'name':b.get('name'),'member_user_ids':[int(x) for x in (b.get('user_ids') or [])]};c.close();return self.sendj(201,{'group':out})
  m=re.match(r'/api/workspaces/([^/]+)/invitations$',path)
  if m:
   with lock:
    c=db();w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone();role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not role or role['role'] not in ('owner','admin'):c.close();return self.sendj(403,{'error':'forbidden'})
    code=secrets.token_urlsafe(12);target=b.get('invited_user_id');c.execute('insert into invitations(code,workspace_id,created_by,max_uses,invited_user_id) values(?,?,?,?,?)',(code,w['id'],u['id'],int(b.get('max_uses',1)),target));c.commit();c.close();return self.sendj(201,{'invitation':{'code':code,'max_uses':int(b.get('max_uses',1)),'uses':0}})
  m=re.match(r'/api/invitations/([^/]+)/accept$',path)
  if m:
   with lock:
    c=db();inv=c.execute('select * from invitations where code=? and revoked=0',(m.group(1),)).fetchone()
    if not inv or inv['uses']>=inv['max_uses'] or (inv['invited_user_id'] and inv['invited_user_id']!=u['id']):c.close();return self.sendj(403 if inv and inv['invited_user_id'] and inv['invited_user_id']!=u['id'] else 404,{'error':'invalid invitation'})
    c.execute('insert or ignore into members values(?,?,?)',(inv['workspace_id'],u['id'],'member'));c.execute('update invitations set uses=uses+1 where code=?',(m.group(1),));c.commit();c.close();return self.sendj(200,{'accepted':True})
  with lock:
   c=db()
   m=re.match(r'/api/messages/(\d+)/reactions$',path)
   if m:
    mid=int(m.group(1));r=c.execute('select * from messages where id=?',(mid,)).fetchone()
    if not r:c.close();return self.sendj(404,{'error':'not found'})
    c.execute('insert or ignore into reactions values(?,?,?)',(mid,u['id'],b.get('emoji','')));rr=c.execute('select channel_id from messages where id=?',(mid,)).fetchone();emit_event(c,rr[0],'reaction.added',mid);c.commit();rx=[{'emoji':x['emoji'],'count':x['n'],'user_ids':[z[0] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(mid,x['emoji']))]} for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(mid,))];c.close();return self.sendj(200,{'reactions':rx})
  with lock:
   c=db()
   if path=='/api/workspaces':
    slug=b.get('slug',''); name=b.get('name','')
    if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):c.close();return self.sendj(400,{'error':'invalid slug'})
    try:cur=c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,name,u['id'])); wid=cur.lastrowid;c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'));cur=c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'));cid=cur.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
    except sqlite3.IntegrityError:c.close();return self.sendj(409,{'error':'duplicate'})
    w=c.execute('select * from workspaces where id=?',(wid,)).fetchone(); ch=c.execute('select * from channels where id=?',(cid,)).fetchone();c.close();return self.sendj(201,{'workspace':dict(w),'general_channel':channelobj(ch)})
   m=re.match(r'/api/workspaces/([^/]+)/channels',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}',str(b.get('name',''))) or len(str(b.get('name',''))) > 32 or ' ' in str(b.get('name','')):c.close();return self.sendj(400,{'error':'invalid channel name'})
    if len(str(b.get('topic',''))) > 250:c.close();return self.sendj(400,{'error':'topic too long'})
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    if not role:c.close();return self.sendj(403,{'error':'forbidden'})
    if role['role']=='guest' or (bool(b.get('is_private')) and role['role'] not in ('owner','admin')):c.close();return self.sendj(403,{'error':'forbidden'})
    try:cur=c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],b.get('name'),int(bool(b.get('is_private'))),b.get('topic','')));cid=cur.lastrowid;c.execute('insert into channel_members values(?,?)',(cid,u['id']));c.commit()
    except sqlite3.IntegrityError:c.close();return self.sendj(409,{'error':'duplicate'})
    except sqlite3.IntegrityError:c.close();return self.sendj(409,{'error':'duplicate'})
    ch=c.execute('select * from channels where id=?',(cid,)).fetchone();c.close();return self.sendj(201,{'channel':channelobj(ch)})
   m=re.match(r'/api/messages/(\d+)/pin$',path)
   if m:
    mid=int(m.group(1));r=c.execute('select * from messages where id=?',(mid,)).fetchone()
    if not r:c.close();return self.sendj(404,{'error':'not found'})
    c.execute('insert or ignore into pins values(?,?,?)',(mid,u['id'],now()));c.commit();x=c.execute('select * from pins where message_id=?',(mid,)).fetchone();c.close();return self.sendj(200,{'pin':{'message_id':mid,'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']}})
   m=re.match(r'/api/channels/(\d+)/(archive|unarchive)$',path)
   if m:
    ch=c.execute('select * from channels where id=?',(int(m.group(1)),)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
    if w['owner_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    val=1 if m.group(2)=='archive' else 0;c.execute('update channels set is_archived=? where id=?',(val,ch['id']));emit_event(c,ch['id'],'channel.archived' if val else 'channel.unarchived');c.commit();r=c.execute('select * from channels where id=?',(ch['id'],)).fetchone();c.close();return self.sendj(200,{'channel':channelobj(r)})
   m=re.match(r'/api/channels/(\d+)/leave$',path)
   if m:
    cid=int(m.group(1));ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    c.execute('delete from channel_members where channel_id=? and user_id=?',(cid,u['id']));emit_event(c,cid,'member.left');c.commit();c.close();return self.sendj(200,{'channel':channelobj(ch)})
   m=re.match(r'/api/channels/(\d+)/join',path)
   if m:
    cid=int(m.group(1));ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    wm=c.execute('select w.join_mode,m.role from workspaces w left join members m on m.workspace_id=w.id and m.user_id=? where w.id=?',(u['id'],ch['workspace_id'])).fetchone()
    if ch['is_private'] or not wm or wm['role']=='guest' or (wm['role'] is None and wm['join_mode']!='open'):c.close();return self.sendj(403,{'error':'forbidden'})
    c.execute('insert or ignore into channel_members values(?,?)',(cid,u['id']));emit_event(c,cid,'member.joined')
    c.execute("insert or ignore into members select workspace_id,?,'member' from channels where id=?", (u['id'],cid));c.commit();c.close();return self.sendj(200,{'channel':channelobj(ch)})
   m=re.match(r'/api/channels/(\d+)/read$',path)
   if m:
    cid=int(m.group(1));requested=max(0,int(b.get('last_read_event_id',0)));x=c.execute('select last_read_event_id from read_state where user_id=? and channel_id=?',(u['id'],cid)).fetchone();v=max(requested,x[0] if x else 0);c.execute('insert or replace into read_state(user_id,channel_id,last_read_event_id) values(?,?,?)',(u['id'],cid,v));c.commit();head=c.execute('select coalesce(max(event_id),0) from events where channel_id=?',(cid,)).fetchone()[0];c.close();return self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':v,'unread_count':max(0,head-v),'mention_count':0}})
   m=re.match(r'/api/channels/(\d+)/messages',path)
   if m:
    cid=int(m.group(1)); body=str(b.get('body',''))
    if body.startswith('/shrug'):
     t=body[6:].strip();body=(t+' ' if t else '')+'¯\\_(ツ)_/¯'
    elif body.startswith('/') and not body.startswith('//'):
     if body=='/me' or (body.startswith('/me ') and not body[4:].strip()):c.close();return self.sendj(400,{'error':'/me requires text'})
     if body.split()[0] not in ('/me','/shrug','/topic','/invite','/archive','/unarchive'):c.close();return self.sendj(400,{'error':'unknown command'})
    if not body.strip():c.close();return self.sendj(400,{'error':'empty'})
    file_ids=b.get('file_ids') or []
    if not isinstance(file_ids,list) or any(not isinstance(x,int) for x in file_ids):c.close();return self.sendj(400,{'error':'invalid files'})
    if file_ids and (len(set(file_ids))!=len(file_ids) or any(not c.execute('select 1 from files where id=? and uploader_id=? and attached=0',(x,u['id'])).fetchone() for x in file_ids)):c.close();return self.sendj(400,{'error':'invalid files'})
    ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    if ch['is_archived'] and body not in ('/archive','/unarchive'):c.close();return self.sendj(423,{'error':'archived'})
    if body.startswith('/invite @'):
     name=body[9:].strip().split()[0] if body[9:].strip() else ''
     target=c.execute('select * from users where username=?',(name,)).fetchone()
     if not target:c.close();return self.sendj(400,{'error':'unknown user'})
     c.execute("insert or ignore into members select workspace_id,?,'member' from channels where id=?", (target['id'],cid));c.execute('insert or ignore into channel_members values(?,?)',(cid,target['id']));c.commit();c.close();return self.sendj(201,{'message':None,'invited_user':userobj(target)})
    if body.startswith('/topic '):
     topic=body[7:].strip()
     if len(topic)>250:c.close();return self.sendj(400,{'error':'topic too long'})
     c.execute('update channels set topic=? where id=?',(topic,cid));c.commit();x=c.execute('select * from channels where id=?',(cid,)).fetchone();c.close();return self.sendj(201,{'message':None,'channel':channelobj(x)})
    if body in ('/archive','/unarchive'):
     val=1 if body=='/archive' else 0;c.execute('update channels set is_archived=? where id=?',(val,cid));emit_event(c,cid,'channel.archived' if val else 'channel.unarchived');c.commit();x=c.execute('select * from channels where id=?',(cid,)).fetchone();c.close();return self.sendj(201,{'message':None,'channel':channelobj(x)})
    cur=c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at) values(?,?,?,?,?)',(cid,u['id'],body,b.get('parent_id'),now()));mid=cur.lastrowid
    if file_ids:c.executemany('update files set attached=? where id=?',[(mid,x) for x in file_ids])
    typ='message.reply' if b.get('parent_id') else 'message.created';emit_event(c,cid,typ,mid);c.commit();r=c.execute('select * from messages where id=?',(mid,)).fetchone();o=msgobj(c,r);c.close();return self.sendj(201,{'message':o})
   c.close()
  return self.sendj(404,{'error':'not found'})
 def do_DELETE(self):
  u=self.auth()
  if not u:return self.sendj(401,{'error':'unauthorized'})
  path=self.reqpath().path
  with lock:
   c=db()
   m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    g=c.execute('select * from groups where workspace_id=? and handle=?',(w['id'],m.group(2))).fetchone() if w else None
    if not g:c.close();return self.sendj(200,{'deleted':True})
    if g['creator_id']!=u['id'] and w['owner_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    c.execute('delete from group_members where group_id=?',(g['id'],));c.execute('delete from groups where id=?',(g['id'],));c.commit();c.close();return self.sendj(200,{'deleted':True})
   m=re.match(r'/api/workspaces/([^/]+)/invitations/([^/]+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone();inv=c.execute('select * from invitations where code=? and workspace_id=?',(m.group(2),w['id'])).fetchone() if w else None
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w or not inv:c.close();return self.sendj(404,{'error':'not found'})
    if not role or role['role'] not in ('owner','admin'):c.close();return self.sendj(403,{'error':'forbidden'})
    c.execute('update invitations set revoked=1 where code=?',(m.group(2),));c.commit();c.close();return self.sendj(200,{'deleted':True})
   m=re.match(r'/api/messages/(\d+)/pin$',path)
   if m:
    c.execute('delete from pins where message_id=?',(int(m.group(1)),));c.commit();c.close();return self.sendj(200,{'unpinned':True})
   m=re.match(r'/api/messages/(\d+)/reactions/(.+)$',path)
   if m:
    mid=int(m.group(1));emoji=urllib.parse.unquote(m.group(2));c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(mid,u['id'],emoji));rr=c.execute('select channel_id from messages where id=?',(mid,)).fetchone();emit_event(c,rr[0],'reaction.removed',mid);c.commit()
    rx=[{'emoji':x['emoji'],'count':x['n'],'user_ids':[z[0] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(mid,x['emoji']))]} for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(mid,))]
    c.close();return self.sendj(200,{'reactions':rx})
   c=db();m=re.match(r'/api/messages/(\d+)$',path)
   if m:
    r=c.execute('select m.*,w.owner_id from messages m join channels ch on ch.id=m.channel_id join workspaces w on w.id=ch.workspace_id where m.id=?',(int(m.group(1)),)).fetchone()
    if not r:c.close();return self.sendj(404,{'error':'not found'})
    if r['author_id']!=u['id'] and r['owner_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    c.execute('update messages set deleted=1 where id=?',(r['id'],));emit_event(c,r['channel_id'],'message.deleted',r['id']);c.commit();c.close();return self.sendj(200,{'deleted':True})
  return self.sendj(404,{'error':'not found'})
 def do_PATCH(self):
  u=self.auth()
  if not u:return self.sendj(401,{'error':'unauthorized'})
  path=self.reqpath().path;b=self.body()
  with lock:
   c=db()
   m=re.match(r'/api/channels/(\d+)$',path)
   if m:
    ch=c.execute('select * from channels where id=?',(int(m.group(1)),)).fetchone()
    if not ch:c.close();return self.sendj(404,{'error':'not found'})
    mem=c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],u['id'])).fetchone()
    owner=c.execute('select owner_id from workspaces where id=?',(ch['workspace_id'],)).fetchone()
    if not mem and (not owner or owner['owner_id']!=u['id']):c.close();return self.sendj(403,{'error':'forbidden'})
    if 'topic' not in b or not isinstance(b['topic'],str) or len(b['topic'])>250:c.close();return self.sendj(400,{'error':'invalid topic'})
    c.execute('update channels set topic=? where id=?',(b['topic'],ch['id']));emit_event(c,ch['id'],'channel.updated');c.commit();r=c.execute('select * from channels where id=?',(ch['id'],)).fetchone();c.close();return self.sendj(200,{'channel':channelobj(r)})
   m=re.match(r'/api/messages/(\d+)$',path)
   if m:
    r=c.execute('select m.*,ch.workspace_id,w.owner_id from messages m join channels ch on ch.id=m.channel_id join workspaces w on w.id=ch.workspace_id where m.id=?',(int(m.group(1)),)).fetchone()
    if not r:c.close();return self.sendj(404,{'error':'not found'})
    if r['deleted']:c.close();return self.sendj(409,{'error':'deleted'})
    if r['author_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    if not isinstance(b.get('body'),str) or not b['body'].strip():c.close();return self.sendj(400,{'error':'empty'})
    c.execute('update messages set body=?,edited_at=? where id=?',(b['body'],now(),r['id']));emit_event(c,r['channel_id'],'message.updated',r['id']);c.commit();x=c.execute('select * from messages where id=?',(r['id'],)).fetchone();o=msgobj(c,x);c.close();return self.sendj(200,{'message':o})
   m=re.match(r'/api/workspaces/([^/]+)/groups/([^/]+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone();g=c.execute('select * from groups where workspace_id=? and handle=?',(w['id'],m.group(2))).fetchone() if w else None
    if not g:c.close();return self.sendj(404,{'error':'not found'})
    if g['creator_id']!=u['id'] and w['owner_id']!=u['id']:c.close();return self.sendj(403,{'error':'forbidden'})
    if 'name' in b:c.execute('update groups set name=? where id=?',(b['name'],g['id']))
    if 'user_ids' in b:c.execute('delete from group_members where group_id=?',(g['id'],));c.executemany('insert into group_members values(?,?)',[(g['id'],int(x)) for x in b['user_ids']])
    c.commit();g=c.execute('select * from groups where id=?',(g['id'],)).fetchone();ids=[x[0] for x in c.execute('select user_id from group_members where group_id=?',(g['id'],))];c.close();return self.sendj(200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':ids}})
   m=re.match(r'/api/workspaces/([^/]+)/members/(\d+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); target=int(m.group(2)); role=b.get('role')
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    current=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone()
    if not actor or not current:c.close();return self.sendj(404,{'error':'not found'})
    if role not in ('owner','admin','member','guest'):c.close();return self.sendj(400,{'error':'invalid role'})
    if role=='owner':c.close();return self.sendj(400,{'error':'use transfer'})
    if target==w['owner_id'] or actor['role'] not in ('owner','admin') or (actor['role']=='admin' and current['role']=='admin'):
     c.close();return self.sendj(403,{'error':'forbidden'})
    c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],target));c.commit();c.close()
    return self.sendj(200,{'member':{'user_id':target,'role':role}})
   m=re.match(r'/api/workspaces/([^/]+)/transfer_ownership$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); target=b.get('new_owner_id')
    actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    tr=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone() if w else None
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not actor or actor['role']!='owner':c.close();return self.sendj(403,{'error':'forbidden'})
    if not tr or tr['role']!='admin':c.close();return self.sendj(400,{'error':'target must be admin'})
    c.execute('update members set role=\'admin\' where workspace_id=? and user_id=?',(w['id'],u['id']));c.execute('update members set role=\'owner\' where workspace_id=? and user_id=?',(w['id'],target));c.execute('update workspaces set owner_id=? where id=?',(target,w['id']));c.commit();c.close()
    return self.sendj(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())}) if False else self.sendj(200,{'workspace':{'id':w['id'],'slug':w['slug'],'name':w['name'],'owner_id':target,'join_mode':w['join_mode']}})
   m=re.match(r'/api/workspaces/([^/]+)$',path)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    actor=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:c.close();return self.sendj(404,{'error':'not found'})
    if not actor or actor['role'] not in ('owner','admin'):c.close();return self.sendj(403,{'error':'forbidden'})
    if 'name' in b and (not isinstance(b['name'],str) or not b['name']):c.close();return self.sendj(400,{'error':'invalid name'})
    if 'join_mode' in b and b['join_mode'] not in ('open','invite_only'):c.close();return self.sendj(400,{'error':'invalid join mode'})
    vals=[]; sets=[]
    for k in ('name','join_mode'):
     if k in b:sets.append(k+'=?');vals.append(b[k])
    if sets:c.execute('update workspaces set '+','.join(sets)+' where id=?',vals+[w['id']]);c.commit()
    r=c.execute('select * from workspaces where id=?',(w['id'],)).fetchone();c.close();return self.sendj(200,{'workspace':dict(r)})
   if path=='/api/users/me':
    fields={k:b[k] for k in ['display_name','timezone','avatar_url','status_text','status_emoji'] if k in b}
    allowed_tz={'UTC','America/New_York','America/Los_Angeles','Europe/London','Europe/Berlin','Asia/Tokyo','Asia/Kolkata','Australia/Sydney'}
    if 'timezone' in fields and fields['timezone'] not in allowed_tz:
     c.close(); return self.sendj(400,{'error':'invalid timezone'})
    limits={'display_name':100,'timezone':64,'avatar_url':500,'status_text':250,'status_emoji':32}
    if any(not isinstance(v,str) or len(v)>limits[k] for k,v in fields.items()):
     c.close(); return self.sendj(400,{'error':'field too long'})
    if fields:
     c.execute('update users set '+','.join(k+'=?' for k in fields)+' where id=?',list(fields.values())+[u['id']]);c.commit()
    r=c.execute('select * from users where id=?',(u['id'],)).fetchone();c.execute('insert into profile_events(user_id,user_json,created_at) values(?,?,?)',(u['id'],json.dumps(userobj(r)),now()));c.commit();c.close();return self.sendj(200,{'user':userobj(r)})
  return self.sendj(404,{'error':'not found'})
 def html(self):
  b=open('/app/ui.html','rb').read()
  self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)

if __name__=='__main__':
 init(); port=int(sys.argv[1]);ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
