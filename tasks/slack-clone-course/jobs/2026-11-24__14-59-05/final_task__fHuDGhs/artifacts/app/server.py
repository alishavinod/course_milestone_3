#!/usr/bin/env python3
import asyncio, base64, hashlib, json, os, re, secrets, signal, sqlite3, struct, sys, threading, time
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, unquote
try:
 from zoneinfo import ZoneInfo
except ImportError:
 ZoneInfo=None

DB='/app/data/huddle.sqlite3'
NODE=int(sys.argv[1]) if len(sys.argv)>1 else 0
PORT=8000+NODE
os.makedirs('/app/data',exist_ok=True)
db_lock=threading.RLock()
ws_clients={}
def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def conn():
    c=sqlite3.connect(DB,check_same_thread=False,timeout=2, isolation_level=None)
    c.execute('PRAGMA busy_timeout=1500')
    c.execute('PRAGMA journal_mode=WAL')
    c.row_factory=sqlite3.Row
    return c
def init():
    with db_lock:
      c=conn()
      c.executescript('''
      PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,created_at TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
      CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
      CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
      CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
      CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
      CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
      CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
      CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
      CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
      CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
      CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
      CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
      CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));
      CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,expires_at TEXT,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);
      ''')
      cols={r[1] for r in c.execute('pragma table_info(users)')}
      for name,definition in [('timezone',"TEXT DEFAULT 'UTC'"),('avatar_url',"TEXT DEFAULT ''"),('status_text',"TEXT DEFAULT ''"),('status_emoji',"TEXT DEFAULT ''")]:
       if name not in cols: c.execute('alter table users add column '+name+' '+definition)
      c.commit(); c.close()
init()
def jdump(x): return json.dumps(x,separators=(',',':'))
def user(r):
 return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],
         'timezone':r['timezone'] or 'UTC','avatar_url':r['avatar_url'] or '',
         'status_text':r['status_text'] or '','status_emoji':r['status_emoji'] or ''}
def getuser(c,uid):
 r=c.execute('select * from users where id=?',(uid,)).fetchone(); return user(r) if r else None
def token_user(headers):
 t=headers.get('authorization','')
 if t.lower().startswith('bearer '):
  with db_lock:
   r=conn().execute('select user_id from tokens where token=?',(t[7:].strip(),)).fetchone()
   return r['user_id'] if r else None
 return None
def send_event(ch,event):
 for loop,q in list(ws_clients.get(ch,[])):
  try: loop.call_soon_threadsafe(q.put_nowait,event)
  except: pass
def msgobj(c,r):
 a=getuser(c,r['author_id'])
 rs=c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(r['id'],)).fetchall()
 reactions=[]
 for x in rs:
  ids=[z['user_id'] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(r['id'],x['emoji']))]
  reactions.append({'emoji':x['emoji'],'count':x['n'],'user_ids':ids})
 replies=c.execute('select count(*) n from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()['n']
 ment=[]
 try:
  ws=c.execute('select workspace_id from channels where id=?',(r['channel_id'],)).fetchone()['workspace_id']
  for uname in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',r['body'] or ''):
   z=c.execute('select u.id from users u join members m on m.user_id=u.id where u.username=? and m.workspace_id=?',(uname,ws)).fetchone()
   if z and z['id']!=r['author_id'] and z['id'] not in ment: ment.append(z['id'])
 except: pass
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':a,'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[],'reactions':reactions,'mentions':ment,'event_id':r['event_id']}
def raw_response(status,b,content_type='application/octet-stream',headers=None):
 h=f'HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nContent-Length: {len(b)}\r\nConnection: close\r\n'
 for k,v in (headers or {}).items(): h+=f'{k}: {v}\r\n'
 return (h+'\r\n').encode()+b
def response(status,obj=None,headers=None):
 b=b'' if obj is None else jdump(obj).encode()
 reasons={200:'OK',201:'Created',204:'No Content',400:'Bad Request',401:'Unauthorized',403:'Forbidden',404:'Not Found',409:'Conflict',413:'Payload Too Large',423:'Locked'}
 h=f'HTTP/1.1 {status} {reasons.get(status,"Error")}\r\nContent-Type: application/json\r\nContent-Length: {len(b)}\r\nConnection: close\r\n'
 for k,v in (headers or {}).items(): h+=f'{k}: {v}\r\n'
 return (h+'\r\n').encode()+b
async def ws_send(writer,obj):
 b=jdump(obj).encode(); n=len(b)
 if n<126: head=bytes([0x81,n])
 elif n<65536: head=bytes([0x81,126])+struct.pack('>H',n)
 else: head=bytes([0x81,127])+struct.pack('>Q',n)
 writer.write(head+b); await writer.drain()
async def websocket(reader,writer,headers):
 key=headers.get('sec-websocket-key','')
 accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
 writer.write(('HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\nConnection: Upgrade\\r\\nSec-WebSocket-Accept: '+accept+'\\r\\n\\r\\n').encode()); await writer.drain()
 uid=token_user(headers); subs=[]; q=asyncio.Queue(); loop=asyncio.get_running_loop(); seen={}; stop=asyncio.Event()
 async def poll_events():
  while not stop.is_set():
   await asyncio.sleep(0.05)
   if not subs: continue
   try:
    with db_lock:
     c=conn()
     for ch in list(subs):
      last=seen.get(ch,0)
      rows=c.execute('select * from messages where channel_id=? and event_id>? and deleted=0 order by event_id',(ch,last)).fetchall()
      for r in rows:
       seen[ch]=r['event_id']
       await q.put({'type':'message.reply' if r['parent_id'] else 'message.created','event_id':r['event_id'],'channel_id':ch,'message':msgobj(c,r)})
   except Exception: pass
 async def incoming():
  data=await reader.read(2)
  if not data:return None
  ln=data[1]&127; masked=data[1]&128
  if ln==126:ln=int.from_bytes(await reader.read(2),'big')
  elif ln==127:ln=int.from_bytes(await reader.read(8),'big')
  mask=await reader.read(4) if masked else b''; payload=bytearray(await reader.read(ln))
  if masked:
   for i in range(ln):payload[i]^=mask[i%4]
  try:return json.loads(payload)
  except:return {}
 try:
  poll=asyncio.create_task(poll_events())
  while True:
   it=asyncio.create_task(incoming()); ev=asyncio.create_task(q.get())
   done,_=await asyncio.wait((it,ev),return_when=asyncio.FIRST_COMPLETED)
   if ev in done:
    it.cancel(); await ws_send(writer,ev.result()); continue
   ev.cancel(); m=it.result()
   if m is None:break
   if m.get('type') not in ('subscribe','resume'):continue
   ch=int(m['channel_id'])
   if ch not in subs:subs.append(ch);ws_clients.setdefault(ch,[]).append((loop,q))
   with db_lock:
    c=conn(); head=c.execute('select coalesce(max(event_id),0) n from messages where channel_id=?',(ch,)).fetchone()['n']; seen[ch]=head
    if m['type']=='resume':
     since=int(m.get('since_event_id',0)); rows=c.execute('select * from messages where channel_id=? and event_id>? and deleted=0 order by event_id',(ch,since)).fetchall()
     for r in rows:await ws_send(writer,{'type':'message.reply' if r['parent_id'] else 'message.created','event_id':r['event_id'],'channel_id':ch,'message':msgobj(c,r)})
     await ws_send(writer,{'type':'resumed','channel_id':ch,'head_event_id':head})
    else:await ws_send(writer,{'type':'subscribed','channel_id':ch,'head_event_id':head})
 finally:
  stop.set()
  try: poll.cancel()
  except: pass
  for ch in subs:ws_clients[ch]=[(l,x) for l,x in ws_clients.get(ch,[]) if l!=loop]
  writer.close()
async def handle(reader,writer):
 try:
  raw=await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'),5)
  head=raw.decode(errors='ignore').split('\r\n'); method,path,_=head[0].split(' ',2)
  headers={}
  for x in head[1:]:
   if ':' in x: k,v=x.split(':',1); headers[k.lower()]=v.strip()
  u=urlparse(path); route=u.path; qs=parse_qs(u.query)
  if headers.get('upgrade','').lower()=='websocket' and route=='/api/ws':
   if qs.get('token'): headers['authorization']='Bearer '+qs['token'][0]
   return await websocket(reader,writer,headers)
  if route in ('/','/index.html'):
   b=open('/app/index.html','rb').read(); writer.write(raw_response(200,b,'text/html')); await writer.drain(); return
  n=int(headers.get('content-length','0')); body=await reader.readexactly(n) if n else b''
  ctype=headers.get('content-type','')
  if method=='POST' and route=='/api/files' and ctype.startswith('multipart/form-data'):
   mm=re.search(r'boundary=([^;]+)',ctype); boundary=mm.group(1).encode() if mm else b''
   data={'__upload__':body,'__boundary__':boundary}
  else:
   try: data=json.loads(body or b'{}')
   except: data={}
  if route=='/api/health': out=response(200,{'status':'ok','node_id':NODE})
  elif route=='/api/auth/register' and method=='POST':
   un=str(data.get('username','')); pw=str(data.get('password',''))
   if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8 or 'email' in data: out=response(400,{'error':'invalid registration'})
   else:
    with db_lock:
     c=conn()
     try:
      c.execute('insert into users(username,password,display_name,created_at) values(?,?,?,?)',(un,pw,data.get('display_name') or un,now())); uid=c.execute('select last_insert_rowid()').fetchone()[0]; t=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(t,uid)); c.commit(); out=response(201,{'user':getuser(c,uid),'token':t})
     except sqlite3.IntegrityError: out=response(409,{'error':'username exists'})
  elif route=='/api/auth/login' and method=='POST':
   with db_lock:
    c=conn(); r=c.execute('select * from users where username=? and password=?',(data.get('username'),data.get('password'))).fetchone()
    if not r: out=response(401,{'error':'invalid credentials'})
    else:
     t=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(t,r['id'])); c.commit(); out=response(200,{'user':user(r),'token':t})
  else:
   uid=token_user(headers)
   if not uid: out=response(401,{'error':'authentication required'})
   else: out=await api(method,route,qs,data,uid)
  writer.write(out); await writer.drain()
 except Exception as e:
  try: writer.write(response(400,{'error':str(e)})); await writer.drain()
  except: pass
 finally: writer.close()
async def api(method,route,qs,data,uid):
 with db_lock:
  c=conn()
  if route=='/api/auth/me': return response(200,{'user':getuser(c,uid)})
  if route=='/api/files' and method=='POST':
   raw=data.get('__upload__',b''); boundary=data.get('__boundary__',b'')
   if not boundary:return response(400,{'error':'file required'})
   parts=raw.split(b'--'+boundary)
   part=next((x for x in parts if b'Content-Disposition' in x and b'name="file"' in x),None)
   if not part:return response(400,{'error':'file required'})
   hm=re.search(br'filename="([^"]*)"',part); ct=re.search(br'Content-Type:\s*([^\r\n]+)',part)
   filename=(hm.group(1).decode(errors='replace') if hm else 'file')
   payload=part.split(b'\r\n\r\n',1)[1].rsplit(b'\r\n',1)[0]
   if len(payload)>10*1024*1024:return response(413,{'error':'file too large'})
   c.execute('insert into files(uploader_id,filename,content_type,size,created_at,data) values(?,?,?,?,?,?)',(uid,filename,(ct.group(1).decode() if ct else 'application/octet-stream'),len(payload),now(),payload)); fid=c.execute('select last_insert_rowid()').fetchone()[0]; c.commit()
   r=c.execute('select * from files where id=?',(fid,)).fetchone(); return response(201,{'file':{'id':r['id'],'uploader_id':r['uploader_id'],'filename':r['filename'],'content_type':r['content_type'],'size':r['size'],'created_at':r['created_at']}})
  m=re.fullmatch(r'/api/files/(\d+)',route)
  if m and method=='GET':
   r=c.execute('select * from files where id=?',(m.group(1),)).fetchone()
   return response(200,{'file':{k:r[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}}) if r else response(404,{'error':'not found'})
  m=re.fullmatch(r'/api/files/(\d+)/download',route)
  if m and method=='GET':
   r=c.execute('select * from files where id=?',(m.group(1),)).fetchone()
   if not r:return response(404,{'error':'not found'})
   return raw_response(200,r['data'],r['content_type'],{'Content-Disposition':'attachment; filename="'+r['filename']+'"'})
  if route=='/api/dms' and method=='POST':
   other=int(data.get('user_id',0)); u=min(uid,other); v=max(uid,other); slug='dm-%s-%s'%(u,v)
   r=c.execute('select id from channels where name=? and is_dm=1',(slug,)).fetchone()
   if r:return response(200,{'channel_id':r['id']})
   c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,slug,uid)); wid=c.execute('select last_insert_rowid()').fetchone()[0]
   c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(wid,slug)); cid=c.execute('select last_insert_rowid()').fetchone()[0]
   c.execute('insert into channel_members values(?,?)',(cid,uid)); c.execute('insert into channel_members values(?,?)',(cid,other)); c.commit()
   return response(200,{'channel_id':cid})
  m=re.fullmatch(r'/api/users/(\d+)',route)
  if m and method=='GET':
   target=getuser(c,int(m.group(1)))
   return response(200,{'user':target}) if target else response(404,{'error':'user not found'})
  if route=='/api/users/me' and method=='PATCH':
   allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
   if any(k not in allowed for k in data): return response(400,{'error':'invalid profile field'})
   limits={'display_name':120,'avatar_url':500,'status_text':250,'status_emoji':32}
   for k,v in data.items():
    if k in limits and (not isinstance(v,str) or len(v)>limits[k]): return response(400,{'error':'field too long'})
   if 'timezone' in data:
    if not isinstance(data['timezone'],str) or len(data['timezone'])>64 or not ZoneInfo: return response(400,{'error':'invalid timezone'})
    try: ZoneInfo(data['timezone'])
    except Exception: return response(400,{'error':'invalid timezone'})
   if data:
    sets=[]; vals=[]
    for k,v in data.items(): sets.append(k+'=?'); vals.append(v)
    vals.append(uid); c.execute('update users set '+','.join(sets)+' where id=?',vals); c.commit()
   return response(200,{'user':getuser(c,uid)})
  def wrole(wid, user_id=uid):
   z=c.execute('select role from members where workspace_id=? and user_id=?',(wid,user_id)).fetchone()
   return z['role'] if z else None
  def group_obj(r):
   return {'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':json.loads(r['user_ids'] or '[]')}
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups',route)
  if m and method in ('GET','POST'):
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   if not wrole(w['id']):return response(403,{'error':'not a member'})
   if method=='GET':
    return response(200,{'groups':[group_obj(x) for x in c.execute('select * from groups where workspace_id=?',(w['id'],)).fetchall()]})
   handle=data.get('handle',''); name=data.get('name',''); ids=data.get('user_ids',[])
   if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',handle) or not isinstance(ids,list):return response(400,{'error':'invalid group'})
   try:
    c.execute('insert into groups(workspace_id,handle,name,creator_id,user_ids) values(?,?,?,?,?)',(w['id'],handle,name,uid,json.dumps([int(x) for x in ids]))); c.commit()
    return response(201,{'group':group_obj(c.execute('select * from groups where id=?',(c.execute('select last_insert_rowid()').fetchone()[0],)).fetchone())})
   except sqlite3.IntegrityError:return response(409,{'error':'duplicate group'})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',route)
  if m and method in ('PATCH','DELETE'):
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); g=c.execute('select * from groups where workspace_id=? and handle=?',(w['id'] if w else 0,m.group(2))).fetchone()
   if not w or not g:return response(404,{'error':'not found'})
   if g['creator_id']!=uid and wrole(w['id'])!='owner':return response(403,{'error':'forbidden'})
   if method=='DELETE':c.execute('delete from groups where id=?',(g['id'],));c.commit();return response(200,{'deleted':True})
   ids=data.get('user_ids',json.loads(g['user_ids'] or '[]')); name=data.get('name',g['name'])
   if not isinstance(ids,list):return response(400,{'error':'invalid user_ids'})
   c.execute('update groups set name=?,user_ids=? where id=?',(name,json.dumps([int(x) for x in ids]),g['id']));c.commit()
   return response(200,{'group':group_obj(c.execute('select * from groups where id=?',(g['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations',route)
  if m and method in ('GET','POST'):
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   role=wrole(w['id'])
   if role not in ('owner','admin'):return response(403,{'error':'forbidden'})
   if method=='GET':
    rows=c.execute('select * from invitations where workspace_id=? and revoked=0 and (expires_at is null or expires_at>?) and uses<max_uses',(w['id'],now())).fetchall()
    return response(200,{'invitations':[{'code':x['code'],'workspace_id':x['workspace_id'],'max_uses':x['max_uses'],'uses':x['uses'],'invited_user_id':x['invited_user_id'],'expires_at':x['expires_at']} for x in rows]})
   code=secrets.token_urlsafe(16); exp=None
   if data.get('expires_in_seconds') is not None: exp=datetime.fromtimestamp(time.time()+int(data['expires_in_seconds']),timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
   target=data.get('invited_user_id')
   if target is None and data.get('invited_username'):
    z=c.execute('select id from users where username=?',(data['invited_username'],)).fetchone(); target=z['id'] if z else None
   mx=max(1,int(data.get('max_uses',1)))
   c.execute('insert into invitations values(?,?,?,?,?,?,?,0)',(code,w['id'],uid,exp,mx,0,target));c.commit()
   return response(201,{'invitation':{'code':code,'workspace_id':w['id'],'max_uses':mx,'uses':0,'invited_user_id':target,'expires_at':exp}})
  m=re.fullmatch(r'/api/invitations/([^/]+)/accept',route)
  if m and method=='POST':
   x=c.execute('select * from invitations where code=?',(m.group(1),)).fetchone()
   if not x or x['revoked'] or x['uses']>=x['max_uses'] or (x['expires_at'] and x['expires_at']<=now()):return response(404,{'error':'invalid invitation'})
   if x['invited_user_id'] and x['invited_user_id']!=uid:return response(403,{'error':'targeted invitation'})
   c.execute('insert or ignore into members values(?,?,?)',(x['workspace_id'],uid,'member'));c.execute('update invitations set uses=uses+1 where code=?',(x['code'],));c.commit()
   return response(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(x['workspace_id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations/([^/]+)',route)
  if m and method=='DELETE':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w or wrole(w['id']) not in ('owner','admin'):return response(403,{'error':'forbidden'})
   c.execute('update invitations set revoked=1 where workspace_id=? and code=?',(w['id'],m.group(2)));c.commit();return response(200,{'deleted':True})
  if route=='/api/search' and method=='GET':
   qtext=qs.get('q',[''])[0].strip()
   lim=int(qs.get('limit',['50'])[0])
   if lim<1 or lim>200:return response(400,{'error':'invalid limit'})
   rows=c.execute('select m.* from messages m join channels ch on ch.id=m.channel_id join channel_members cm on cm.channel_id=ch.id and cm.user_id=? where m.deleted=0 and m.body like ? order by m.id desc limit ?',(uid,'%'+qtext+'%',lim)).fetchall()
   return response(200,{'results':[msgobj(c,x) for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/channels/(\d+)/read',route)
  if m and method in ('GET','POST'):
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   if not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],uid)).fetchone():return response(403,{'error':'not a member'})
   z=c.execute('select * from read_state where user_id=? and channel_id=?',(uid,ch['id'])).fetchone()
   cur=int(z['last_read_event_id']) if z else 0
   if method=='POST':
    try:nxt=max(cur,int(data.get('last_read_event_id',0)))
    except:return response(400,{'error':'invalid read state'})
    c.execute('insert into read_state(user_id,channel_id,last_read_event_id) values(?,?,?) on conflict(user_id,channel_id) do update set last_read_event_id=max(last_read_event_id,excluded.last_read_event_id)',(uid,ch['id'],nxt));c.commit();cur=nxt
   head=c.execute('select coalesce(max(event_id),0) n from messages where channel_id=?',(ch['id'],)).fetchone()['n']
   st={'channel_id':ch['id'],'last_read_event_id':cur,'unread_count':max(0,head-cur),'mention_count':0}
   return response(200,{'read_state':st})
  if route=='/api/workspaces' and method=='POST':
   slug=data.get('slug',''); name=data.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug): return response(400,{'error':'invalid slug'})
   try:
    c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(slug,name,uid)); wid=c.execute('select last_insert_rowid()').fetchone()[0]
    c.execute('insert into members values(?,?,?)',(wid,uid,'owner')); c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general')); cid=c.execute('select last_insert_rowid()').fetchone()[0]; c.execute('insert into channel_members values(?,?)',(cid,uid)); c.commit()
    w=dict(c.execute('select * from workspaces where id=?',(wid,)).fetchone()); return response(201,{'workspace':w,'general_channel':dict(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return response(409,{'error':'duplicate slug'})
  if route=='/api/workspaces' and method=='GET':
   rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=?',(uid,)).fetchall(); return response(200,{'workspaces':[dict(x) for x in rows]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)',route)
  if m and method=='GET':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   if not wrole(w['id']): return response(403,{'error':'not a member'})
   inc=qs.get('include_archived',['0'])[0] in ('1','true')
   ch=c.execute('select * from channels where workspace_id=? '+('' if inc else 'and is_archived=0'),(w['id'],)).fetchall()
   ch=[x for x in ch if not x['is_private'] or c.execute('select 1 from channel_members where channel_id=? and user_id=?',(x['id'],uid)).fetchone()]
   return response(200,{'workspace':dict(w),'channels':[dict(x) for x in ch],'read_state':[]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/members',route)
  if m and method=='GET':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   if not wrole(w['id']):return response(403,{'error':'not a member'})
   rows=c.execute('select user_id,role from members where workspace_id=?',(w['id'],)).fetchall()
   return response(200,{'members':[dict(x) for x in rows]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)',route)
  if m and method=='PATCH':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   if wrole(w['id']) not in ('owner','admin'):return response(403,{'error':'forbidden'})
   if 'join_mode' in data and data['join_mode'] not in ('open','invite_only'):return response(400,{'error':'invalid join_mode'})
   vals=[]; sets=[]
   for k in ('name','join_mode'):
    if k in data: sets.append(k+'=?'); vals.append(data[k])
   if sets:
    vals.append(w['id'])
    try: c.execute('update workspaces set '+','.join(sets)+' where id=?',vals)
    except sqlite3.OperationalError as e: return response(400,{'error':'database busy'})
   return response(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/members/(\d+)',route)
  if m and method=='PATCH':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   actor=wrole(w['id']); target=int(m.group(2)); old=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone()
   role=data.get('role')
   if role not in ('owner','admin','member','guest'):return response(400,{'error':'invalid role'})
   if role=='owner':return response(400,{'error':'use transfer_ownership'})
   if not old:return response(404,{'error':'member not found'})
   if target==w['owner_id'] or actor not in ('owner','admin') or (actor=='admin' and old['role']=='admin'):return response(403,{'error':'forbidden'})
   c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],target)); c.commit()
   return response(200,{'member':{'user_id':target,'role':role}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/transfer_ownership',route)
  if m and method=='POST':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   target=data.get('new_owner_id')
   if not w:return response(404,{'error':'not found'})
   if uid!=w['owner_id']:return response(403,{'error':'owner only'})
   z=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone()
   if not z or z['role']!='admin':return response(400,{'error':'target must be admin'})
   c.execute('update members set role=? where workspace_id=? and user_id=?',('admin',w['id'],uid)); c.execute('update members set role=? where workspace_id=? and user_id=?',('owner',w['id'],target)); c.execute('update workspaces set owner_id=? where id=?',(target,w['id'])); c.commit()
   return response(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/channels',route)
  if m and method=='POST':
   w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
   if not w:return response(404,{'error':'not found'})
   role=wrole(w['id'])
   if not role:return response(403,{'error':'not member'})
   if role=='guest' or (data.get('is_private') and role not in ('owner','admin')):return response(403,{'error':'forbidden'})
   name=data.get('name','')
   if not re.fullmatch(r'[a-z0-9-]{1,32}',name) or len(name)>32:return response(400,{'error':'invalid name'})
   if not isinstance(data.get('topic',''),str) or len(data.get('topic',''))>250:return response(400,{'error':'invalid topic'})
   try:c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],name,int(bool(data.get('is_private'))),data.get('topic',''))); cid=c.execute('select last_insert_rowid()').fetchone()[0]; c.execute('insert or ignore into channel_members values(?,?)',(cid,uid)); c.commit(); return response(201,{'channel':dict(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return response(409,{'error':'duplicate channel'})
  m=re.fullmatch(r'/api/channels/(\d+)',route)
  if m and method=='PATCH':
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   role=wrole(ch['workspace_id'])
   if role!='owner' and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],uid)).fetchone():return response(403,{'error':'forbidden'})
   if 'topic' not in data or not isinstance(data['topic'],str) or len(data['topic'])>250:return response(400,{'error':'invalid topic'})
   c.execute('update channels set topic=? where id=?',(data['topic'],ch['id']));c.commit()
   return response(200,{'channel':dict(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
  m=re.fullmatch(r'/api/channels/(\d+)/leave',route)
  if m and method=='POST':
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   c.execute('delete from channel_members where channel_id=? and user_id=?',(ch['id'],uid));c.commit();return response(200,{'channel':dict(ch)})
  m=re.fullmatch(r'/api/channels/(\d+)/members',route)
  if m and method=='GET':
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   if ch['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],uid)).fetchone():return response(403,{'error':'forbidden'})
   rows=c.execute('select u.* from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(ch['id'],)).fetchall()
   return response(200,{'members':[user(x) for x in rows]})
  for action,val in (('archive',1),('unarchive',0)):
   m=re.fullmatch(r'/api/channels/(\d+)/'+action,route)
   if m and method=='POST':
    ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
    if not ch:return response(404,{'error':'not found'})
    if wrole(ch['workspace_id'])!='owner':return response(403,{'error':'owner only'})
    c.execute('update channels set is_archived=? where id=?',(val,ch['id']));c.commit();return response(200,{'channel':dict(c.execute('select * from channels where id=?',(ch['id'],)).fetchone())})
  m=re.fullmatch(r'/api/channels/(\d+)/pins',route)
  if m and method=='GET':
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   if ch['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],uid)).fetchone():return response(403,{'error':'forbidden'})
   rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=? order by p.pinned_at desc',(ch['id'],)).fetchall()
   return response(200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/messages/(\d+)/pin',route)
  if m and method=='POST':
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not r:return response(404,{'error':'not found'})
   z=c.execute('select * from pins where message_id=?',(r['id'],)).fetchone()
   if not z:c.execute('insert into pins values(?,?,?)',(r['id'],uid,now()));c.commit();z=c.execute('select * from pins where message_id=?',(r['id'],)).fetchone()
   return response(200,{'pin':dict(z)})
  if m and method=='DELETE':
   c.execute('delete from pins where message_id=?',(m.group(1),));c.commit();return response(200,{'unpinned':True})
  m=re.fullmatch(r'/api/channels/(\d+)/join',route)
  if m and method=='POST':
   ch=c.execute('select * from channels where id=?',(m.group(1),)).fetchone()
   if not ch:return response(404,{'error':'not found'})
   role=wrole(ch['workspace_id'])
   if ch['is_private'] and not role:return response(403,{'error':'private channel'})
   if ch['is_private'] and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(ch['id'],uid)).fetchone():return response(403,{'error':'private channel'})
   if role=='guest':return response(403,{'error':'guest cannot join'})
   if not role and c.execute('select join_mode from workspaces where id=?',(ch['workspace_id'],)).fetchone()['join_mode']!='open':return response(403,{'error':'invite required'})
   c.execute('insert or ignore into channel_members values(?,?)',(ch['id'],uid))
   if not role:c.execute('insert or ignore into members values(?,?,?)',(ch['workspace_id'],uid,'member'))
   c.commit(); return response(200,{'channel':dict(ch)})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',route)
  if m and method=='POST':
   ch=int(m.group(1)); cr=c.execute('select * from channels where id=?',(ch,)).fetchone()
   if not cr:return response(404,{'error':'not found'})
   if cr['is_archived']:return response(423,{'error':'channel archived'})
   if not data.get('body') or not isinstance(data.get('body'),str) or not data['body'].strip():return response(400,{'error':'empty body'})
   command=data['body']
   if command.startswith('/') and not command.startswith('//'):
    if command.startswith('/me '):
     pass
    elif command=='/me': return response(400,{'error':'/me requires text'})
    elif command.startswith('/shrug'):
     text=command[6:].strip(); data['body']=((text+' ') if text else '')+'¯\\_(ツ)_/¯'
    elif command.startswith('/topic '):
     topic=command[7:].strip()
     if not topic or len(topic)>250:return response(400,{'error':'invalid topic'})
     if wrole(cr['workspace_id']) not in ('owner','admin') and not c.execute('select 1 from channel_members where channel_id=? and user_id=?',(cr['id'],uid)).fetchone():return response(403,{'error':'forbidden'})
     c.execute('update channels set topic=? where id=?',(topic,cr['id']));c.commit(); return response(201,{'message':None,'channel':dict(c.execute('select * from channels where id=?',(cr['id'],)).fetchone())})
    elif command in ('/archive','/unarchive'):
     if wrole(cr['workspace_id'])!='owner':return response(403,{'error':'owner only'})
     val=1 if command=='/archive' else 0;c.execute('update channels set is_archived=? where id=?',(val,cr['id']));c.commit();return response(201,{'message':None,'channel':dict(c.execute('select * from channels where id=?',(cr['id'],)).fetchone())})
    else:return response(400,{'error':'unknown command'})
   if command.startswith('/shrug'): data['body']=data['body']
   if command.startswith('/me '): data['body']=command
   body=data['body']
   mentions=[]
   for uname in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',body):
    z=c.execute('select u.id from users u join members m on m.user_id=u.id where u.username=? and m.workspace_id=?',(uname,cr['workspace_id'])).fetchone()
    if z and z['id']!=uid and z['id'] not in mentions: mentions.append(z['id'])
   fids=data.get('file_ids',[])
   if not isinstance(fids,list):return response(400,{'error':'invalid file_ids'})
   for fid in fids:
    fr=c.execute('select * from files where id=?',(fid,)).fetchone()
    if not fr or fr['uploader_id']!=uid or c.execute('select 1 from message_files where file_id=?',(fid,)).fetchone():return response(400,{'error':'invalid attachment'})
   eid=(c.execute('select coalesce(max(event_id),0)+1 n from messages where channel_id=?',(ch,)).fetchone()['n'])
   c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at,event_id) values(?,?,?,?,?,?)',(ch,uid,body,data.get('parent_id'),now(),eid)); r=c.execute('select * from messages where id=?',(c.execute('select last_insert_rowid()').fetchone()[0],)).fetchone();
   for fid in fids:c.execute('insert into message_files values(?,?)',(r['id'],fid))
   c.commit(); obj=msgobj(c,r); obj['mentions']=mentions; return response(201,{'message':obj})
  m=re.fullmatch(r'/api/messages/(\d+)',route)
  if m and method=='PATCH':
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not r:return response(404,{'error':'not found'})
   if r['deleted']:return response(409,{'error':'message deleted'})
   if r['author_id']!=uid:return response(403,{'error':'author only'})
   if not isinstance(data.get('body'),str) or not data['body'].strip():return response(400,{'error':'empty body'})
   c.execute('update messages set body=?,edited_at=? where id=?',(data['body'],now(),r['id'])); c.commit()
   r=c.execute('select * from messages where id=?',(r['id'],)).fetchone(); return response(200,{'message':msgobj(c,r)})
  if m and method=='DELETE':
   r=c.execute('select m.*,w.owner_id from messages m join channels ch on ch.id=m.channel_id join workspaces w on w.id=ch.workspace_id where m.id=?',(m.group(1),)).fetchone()
   if not r:return response(404,{'error':'not found'})
   if r['author_id']!=uid and r['owner_id']!=uid:return response(403,{'error':'forbidden'})
   c.execute('update messages set deleted=1 where id=?',(r['id'],)); c.execute('delete from reactions where message_id=?',(r['id'],)); c.commit(); return response(200,{'deleted':True})
  m=re.fullmatch(r'/api/messages/(\d+)/replies',route)
  if m and method=='GET':
   parent=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not parent:return response(404,{'error':'not found'})
   rows=c.execute('select * from messages where parent_id=? and deleted=0 order by id',(parent['id'],)).fetchall()
   return response(200,{'replies':[msgobj(c,x) for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions',route)
  if m and method=='POST':
   r=c.execute('select * from messages where id=? and deleted=0',(m.group(1),)).fetchone()
   emoji=data.get('emoji')
   if not r or not isinstance(emoji,str) or not emoji:return response(404,{'error':'message not found'})
   c.execute('insert or ignore into reactions values(?,?,?)',(r['id'],uid,emoji)); c.commit()
   return response(200,{'reactions':msgobj(c,r)['reactions']})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',route)
  if m and method=='DELETE':
   r=c.execute('select * from messages where id=?',(m.group(1),)).fetchone()
   if not r:return response(404,{'error':'message not found'})
   c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(r['id'],uid,unquote(m.group(2)))); c.commit()
   return response(200,{'reactions':msgobj(c,r)['reactions']})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',route)
  if m and method=='GET':
   rows=c.execute('select * from messages where channel_id=? and deleted=0 order by id desc limit 200',(m.group(1),)).fetchall(); return response(200,{'messages':[msgobj(c,x) for x in rows],'next_cursor':None})
  return response(404,{'error':'not found'})
async def main():
 s=await asyncio.start_server(handle,'127.0.0.1',PORT); print(f'node {NODE} listening {PORT}',flush=True)
 async with s: await s.serve_forever()
if __name__=='__main__': asyncio.run(main())
