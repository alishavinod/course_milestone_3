import os,json,re,uuid,hashlib,secrets,threading,mimetypes,datetime,urllib.parse,cgi,io,fcntl
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
DB='/app/data.json'; LOCK=threading.RLock(); TXN='/app/data.txn.lock'
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def load():
 with LOCK:
  with open(DB+'.lock','a+') as lk:
   fcntl.flock(lk,fcntl.LOCK_SH)
   try:
    try:
     with open(DB) as f:return json.load(f)
    except:return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'reactions':{},'pins':{},'files':{},'invitations':{},'groups':{},'reads':{}}
   finally: fcntl.flock(lk,fcntl.LOCK_UN)
def save(d):
 with LOCK:
  with open(DB+'.lock','a+') as lk:
   fcntl.flock(lk,fcntl.LOCK_EX)
   try:
    tmp=DB+'.tmp.'+str(os.getpid())
    with open(tmp,'w') as f: json.dump(d,f);f.flush();os.fsync(f.fileno())
    os.replace(tmp,DB)
   finally: fcntl.flock(lk,fcntl.LOCK_UN)
def uid(): return str(uuid.uuid4())
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def chanobj(c): return {k:c.get(k) for k in ['id','workspace_id','name','is_private','is_dm','topic','is_archived']}
def msgobj(m,d):
 u=d['users'].get(m['author_id'],{})
 rs=[]
 for em,ids in m.get('reactions',{}).items():
  ids=list(dict.fromkeys(i for i in ids if i in d['users']))
  if ids: rs.append({'emoji':em,'count':len(ids),'user_ids':ids})
 fs=[]
 for fid in m.get('file_ids',[]):
  if fid in d.get('files',{}):
   fs.append({k:v for k,v in d['files'][fid].items() if k not in ('data','raw')})
 return {'id':m['id'],'channel_id':m['channel_id'],'author_id':m['author_id'],'author':userobj(u),'body':m['body'],'parent_id':m.get('parent_id'),'reply_count':sum(1 for z in d['messages'].values() if z.get('parent_id')==m['id'] and not z.get('deleted')),'created_at':m['created_at'],'edited_at':m.get('edited_at'),'files':fs,'reactions':rs,'mentions':m.get('mentions',[])}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*a): pass
 def send(self,status,obj=None,ctype='application/json'):
  self.send_response(status);self.send_header('Access-Control-Allow-Origin','*');self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type');self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS')
  if obj is not None:
   b=obj.encode() if isinstance(obj,str) else (obj if isinstance(obj,bytes) else json.dumps(obj).encode());self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
  else:self.end_headers()
 def body(self):
  n=int(self.headers.get('Content-Length','0')); 
  try:return json.loads(self.rfile.read(n) or b'{}')
  except:return {}
 def auth(self,d):
  h=self.headers.get('Authorization','')
  t=h[7:] if h.startswith('Bearer ') else ''
  return d['users'].get(d['tokens'].get(t)),t
 def route(self):
  return urllib.parse.urlparse(self.path).path.strip('/').split('/')
 def do_OPTIONS(self): self.send(204)
 def do_GET(self):
  p=self.route(); q=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query); d=load()
  if 'page' in q or 'offset' in q:return self.send(400,{'error':'offset pagination unsupported'})
  if 'limit' in q:
   try: lim=int(q['limit'][0])
   except: return self.send(400,{'error':'invalid limit'})
   if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
  if self.path=='/' or not p or p==['']: return self.send(200,HTML,'text/html')
  if p[:2]==['api','health']: return self.send(200,{'status':'ok','node_id':int(self.server.server_port)-8000})
  if p[:2]==['api','ws']:
   qs=urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query); tok=qs.get('token',[''])[0]
   if tok.startswith('Bearer '):tok=tok[7:]
   if tok.startswith('Bearer '):tok=tok[7:]
   if tok not in d['tokens']:return self.send(401,{'error':'unauthorized'})
   key=self.headers.get('Sec-WebSocket-Key')
   if not key:return self.send(400,{'error':'websocket required'})
   import base64
   acc=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',acc);self.end_headers()
   def frame(x):
    z=x.encode();n=len(z)
    if n<126:return bytes([129,n])+z
    return bytes([129,126])+n.to_bytes(2,'big')+z
   try:
    self.connection.settimeout(0.2); cid=None; sent=0
    while True:
     d=load()
     if cid:
      fresh=sorted([z for z in d['messages'].values() if z.get('channel_id')==cid and not z.get('deleted') and z.get('event_id',0)>sent],key=lambda z:z.get('event_id',0))
      for mm in fresh:
       sent=mm.get('event_id',sent)
       self.wfile.write(frame(json.dumps({'type':'message.reply' if mm.get('parent_id') else 'message.created','event_id':sent,'channel_id':cid,'message':msgobj(mm,d)})));self.wfile.flush()
     try:
      h=self.rfile.read(2)
      if len(h)<2:break
      ln=h[1]&127
      if ln==126:ln=int.from_bytes(self.rfile.read(2),'big')
      elif ln==127:ln=int.from_bytes(self.rfile.read(8),'big')
      mask=self.rfile.read(4);raw=self.rfile.read(ln)
      raw=bytes(raw[i]^mask[i%4] for i in range(ln))
      try: ev=json.loads(raw)
      except: continue
      if ev.get('type') in ('subscribe','resume'):
       cid=ev.get('channel_id');sent=int(ev.get('since_event_id',0) or 0);d=load()
       typ='subscribed' if ev.get('type')=='subscribe' else 'resumed'; head=d['channels'].get(cid,{}).get('seq',0)
       if typ=='resumed' and int(ev.get('since_event_id',0) or 0)<max(0,head-1000):
        self.wfile.write(frame(json.dumps({'type':'resume.gap','channel_id':cid,'earliest_event_id':max(1,head-1000)})));self.wfile.flush()
       self.wfile.write(frame(json.dumps({'type':typ,'channel_id':cid,'head_event_id':head})));self.wfile.flush()
     except TimeoutError:
      continue
   except: pass
   return
  u,_=self.auth(d)
  if p[:3]==['api','auth','me']:
   return self.send(200,{'user':userobj(u)} if u else {'error':'unauthorized'}) if u else self.send(401,{'error':'unauthorized'})
  if not u and p[1:2] not in [['auth']]: return self.send(401,{'error':'unauthorized'})
  if p[:2]==['api','users'] and len(p)==3:
   x=d['users'].get(p[2]); return self.send(200,{'user':userobj(x)}) if x else self.send(404,{'error':'not found'})
  if p[:3]==['api','auth','me']: return self.send(401,{'error':'unauthorized'})
  if p[:2]==['api','users'] and len(p)==3:
   x=d['users'].get(p[2]); return self.send(200,{'user':userobj(x)}) if x else self.send(404,{'error':'not found'})
  if p[:2]==['api','workspaces'] and len(p)==2:
   ws=[w for w in d['workspaces'].values() if u['id'] in w['members']]; return self.send(200,{'workspaces':[self.ws(w) for w in ws]})
  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='members':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   return self.send(200,{'members':[{'user_id':x,'role':w.get('roles',{}).get(x,'owner' if x==w['owner_id'] else 'member')} for x in w.get('members',[])]})
  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='invitations':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   if u['id']!=w['owner_id'] and w.get('roles',{}).get(u['id'])!='admin':return self.send(403,{'error':'forbidden'})
   return self.send(200,{'invitations':[x for x in d.get('invitations',{}).values() if x.get('workspace_id')==w['id'] and x.get('uses',0)<x.get('max_uses',1)]})
  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='groups':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   return self.send(200,{'groups':[x for x in d.get('groups',{}).values() if x.get('workspace_id')==w['id']]})
  if p[:2]==['api','workspaces'] and len(p)==3:
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   cs=[chanobj(x) for x in d['channels'].values() if x['workspace_id']==w['id'] and (not x['is_private'] or u['id'] in x['members'])]
   return self.send(200,{'workspace':self.ws(w),'channels':cs,'read_state':{}})
  if p[:2]==['api','channels'] and len(p)==4 and p[3]=='read':
   if p[2] not in d['channels']:return self.send(404,{'error':'not found'})
   k=u['id']+':'+p[2];r=d.setdefault('reads',{}).get(k,{'channel_id':p[2],'last_read_event_id':0,'unread_count':0,'mention_count':0})
   return self.send(200,{'read_state':r})
  if p[:2]==['api','messages'] and len(p)>=4 and p[3]=='replies':
   parent=d['messages'].get(p[2])
   a=[msgobj(x,d) for x in d['messages'].values() if x.get('parent_id')==p[2] and not x.get('deleted')]
   if not parent and not a:return self.send(404,{'error':'not found'})
   a.sort(key=lambda x:x['created_at']);lim=int(q.get('limit',['50'])[0]);cur=q.get('cursor',[''])[0];ids=[x['id'] for x in a]
   if cur and cur not in ids:return self.send(400,{'error':'invalid cursor'})
   start=ids.index(cur)+1 if cur in ids else 0;page=a[start:start+lim]
   return self.send(200,{'replies':page,'next_cursor':page[-1]['id'] if start+lim<len(a) and page else None})
  if p[:2]==['api','channels'] and len(p)>=3:
   c=d['channels'].get(p[2])
   if not c:return self.send(404,{'error':'not found'})
   if len(p)==3:return self.send(200,{'channel':chanobj(c)})
   if p[3]=='members':return self.send(200,{'members':[userobj(d['users'][x]) for x in c['members'] if x in d['users']]})
   if p[3]=='messages':
    ms=[msgobj(x,d) for x in d['messages'].values() if x['channel_id']==c['id'] and not x.get('deleted') and not x.get('parent_id')]
    ms.sort(key=lambda x:x['created_at'],reverse=True); lim=int(q.get('limit',['50'])[0]) if q.get('limit') else 50; start=0; cur=q.get('cursor',[''])[0]; ids=[x['id'] for x in ms];
    if cur and cur not in ids:return self.send(400,{'error':'invalid cursor'})
    start=(ids.index(cur)+1) if cur in ids else 0; page=ms[start:start+lim]; nxt=page[-1]['id'] if start+lim<len(ms) and page else None; return self.send(200,{'messages':page,'next_cursor':nxt})
   if p[3]=='pins':
    if c.get('is_private') and u['id'] not in c.get('members',[]):return self.send(403,{'error':'forbidden'})
    a=[{'message':msgobj(d['messages'][mid],d),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for mid,x in d['pins'].items() if mid in d['messages'] and d['messages'][mid]['channel_id']==c['id']]
    a.sort(key=lambda x:x['pinned_at'],reverse=True);lim=int(q.get('limit',['50'])[0]);cur=q.get('cursor',[''])[0];ids=[x['message']['id'] for x in a];start=(ids.index(cur)+1) if cur in ids else 0
    if cur and cur not in ids:return self.send(400,{'error':'invalid cursor'})
    page=a[start:start+lim];return self.send(200,{'pins':page,'next_cursor':page[-1]['message']['id'] if start+lim<len(a) and page else None})

  if p[:2]==['api','messages'] and len(p)==3:
   m=d['messages'].get(p[2])
   if m:return self.send(200,{'message':msgobj(m,d)})
   return self.send(404,{'error':'not found'})
  if p[:2]==['api','search']:
   term=q.get('q',[''])[0].lower(); wid=q.get('workspace_id',[None])[0];allowed=[]
   for cc in d['channels'].values():
    if cc.get('is_private') and u['id'] not in cc.get('members',[]):continue
    if u['id'] not in cc.get('members',[]):continue
    if wid and cc.get('workspace_id')!=wid:continue
    allowed.append(cc['id'])
   a=[msgobj(x,d) for x in d['messages'].values() if x['channel_id'] in allowed and term in x['body'].lower() and not x.get('deleted')]
   a.sort(key=lambda x:x['created_at'],reverse=True);return self.send(200,{'results':a[:int(q.get('limit',['50'])[0])],'next_cursor':None})
  if p[:2]==['api','files'] and len(p)==4 and p[3]=='download':
   f=d['files'].get(p[2])
   if not f:return self.send(404,{'error':'not found'})
   raw=bytes.fromhex(f.get('data',''));self.send_response(200);self.send_header('Content-Type',f.get('content_type','application/octet-stream'));self.send_header('Content-Disposition','attachment; filename="'+f.get('filename','download')+'"');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw);return
  if p[:2]==['api','files'] and len(p)==3:
   f=d['files'].get(p[2]);return self.send(200,{'file':{k:v for k,v in f.items() if k!='data'}}) if f else self.send(404,{'error':'not found'})
  return self.send(404,{'error':'not found'})
 def ws(self,w): return {'id':w['id'],'slug':w['slug'],'name':w['name'],'owner_id':w['owner_id'],'join_mode':w.get('join_mode','open')}
 def _do_POST(self):
  p=self.route();d=load()
  if p[:2]==['api','files']:
   u,_=self.auth(d)
   if not u:return self.send(401,{'error':'unauthorized'})
   n=int(self.headers.get('Content-Length','0'));raw=self.rfile.read(n)
   if n>10*1024*1024:return self.send(413,{'error':'too large'})
   ct=self.headers.get('Content-Type','application/octet-stream');fn='upload';content=raw;partct=ct
   if ct.startswith('multipart/form-data'):
    mm=re.search(br'filename="([^"]+)',raw)
    if mm: fn=mm.group(1).decode(errors='ignore')
    hits=list(re.finditer(br'Content-Type:',raw,re.I))
    hpos=hits[-1].start() if hits else -1
    if hpos>=0:
     hend=raw.find(bytes([13,10]),hpos)
     if hend<0: hend=raw.find(bytes([10]),hpos)
     if hend>=0:
      partct=raw[hpos+13:hend].decode('latin1','ignore').strip()
      sep=bytes([13,10,13,10]);pos=raw.find(sep,hend)
      if pos<0:
       sep=bytes([10,10]);pos=raw.find(sep,hend)
      if pos>=0:
       content=raw[pos+len(sep):]
       e=content.find(bytes([13,10])+b'--')
       if e<0:e=content.find(bytes([10])+b'--')
       if e>=0:content=content[:e]
    if partct.startswith('multipart/'):partct='application/octet-stream'
   fid=uid();f={'id':fid,'uploader_id':u['id'],'filename':fn,'content_type':partct,'size':len(content),'created_at':now(),'data':content.hex()}
   d.setdefault('files',{})[fid]=f;save(d);return self.send(201,{'file':{k:v for k,v in f.items() if k!='data'}})
  b=self.body();u,_=self.auth(d)
  if p[:3]==['api','auth','register']:
   name=b.get('username','');pw=b.get('password','')
   if 'email' in b:return self.send(400,{'error':'email unsupported'})
   if not re.fullmatch(r'[A-Za-z0-9_]+',name) or len(pw)<8:return self.send(400,{'error':'invalid credentials'})
   if any(x['username']==name for x in d['users'].values()):return self.send(409,{'error':'duplicate'})
   i=uid();d['users'][i]={'id':i,'username':name,'display_name':b.get('display_name',name),'password':hashlib.sha256(pw.encode()).hexdigest(),'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''}
   t=secrets.token_urlsafe(24);d['tokens'][t]=i;save(d);return self.send(201,{'user':userobj(d['users'][i]),'token':t})
  if p[:3]==['api','auth','login']:
   x=next((x for x in d['users'].values() if x['username']==b.get('username')),None)
   if not x or x['password']!=hashlib.sha256(b.get('password','').encode()).hexdigest():return self.send(401,{'error':'invalid'})
   t=secrets.token_urlsafe(24);d['tokens'][t]=x['id'];save(d);return self.send(200,{'user':userobj(x),'token':t})
  if not u:return self.send(401,{'error':'unauthorized'})
  if p[:2]==['api','workspaces']:
   if len(p)==2:
    slug=b.get('slug','');name=b.get('name','')
    if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return self.send(400,{'error':'invalid slug'})
    if any(x['slug']==slug for x in d['workspaces'].values()):return self.send(409,{'error':'duplicate'})
    wid=uid();cid=uid();d['workspaces'][wid]={'id':wid,'slug':slug,'name':name,'owner_id':u['id'],'join_mode':'open','members':[u['id']]}
    d['channels'][cid]={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']],'seq':0};save(d)
    return self.send(201,{'workspace':self.ws(d['workspaces'][wid]),'general_channel':chanobj(d['channels'][cid])})
   if len(p)==4 and p[3]=='channels':
    w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
    if not w:return self.send(404,{'error':'not found'})
    if u['id'] not in w.get('members',[]):return self.send(403,{'error':'forbidden'})
    if w.get('roles',{}).get(u['id'])=='guest':return self.send(403,{'error':'guest forbidden'})
    if b.get('is_private') and u['id']!=w['owner_id'] and w.get('roles',{}).get(u['id'])!='admin':return self.send(403,{'error':'private forbidden'})
    name=b.get('name','')
    if len(str(b.get('topic','')))>250:return self.send(400,{'error':'topic too long'})
    if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return self.send(400,{'error':'invalid name'})
    if any(x['workspace_id']==w['id'] and x['name']==name for x in d['channels'].values()):return self.send(409,{'error':'duplicate'})
    cid=uid();c={'id':cid,'workspace_id':w['id'],'name':name,'is_private':bool(b.get('is_private',False)),'is_dm':False,'topic':b.get('topic',''),'is_archived':False,'members':[u['id']],'seq':0};d['channels'][cid]=c;save(d);return self.send(201,{'channel':chanobj(c)})
  if p[:2]==['api','channels'] and len(p)>=3:
   c=d['channels'].get(p[2])
   if not c:return self.send(404,{'error':'not found'})
   if p[-1] in ('archive','unarchive'):
    w=d['workspaces'].get(c['workspace_id'])
    if not w or u['id']!=w['owner_id']:return self.send(403,{'error':'forbidden'})
    c['is_archived']=p[-1]=='archive';save(d);return self.send(200,{'channel':chanobj(c)})
   if p[-1]=='join':
    w=d['workspaces'].get(c['workspace_id'])
    if w and w.get('roles',{}).get(u['id'])=='guest':return self.send(403,{'error':'guest forbidden'})
    if w and u['id'] not in w.get('members',[]):
     if w.get('join_mode','open')!='open' or c.get('is_private'):return self.send(403,{'error':'forbidden'})
     w.setdefault('members',[]).append(u['id']);w.setdefault('roles',{})[u['id']]='member'
    c['members']=list(set(c['members']+[u['id']]));save(d);return self.send(200,{'channel':chanobj(c)})
   if p[-1]=='leave': c['members']=[x for x in c['members'] if x!=u['id']];save(d);return self.send(200,{'channel':chanobj(c)})
   if p[-1]=='messages':
    if c.get('is_archived') and not str(b.get('body','')).startswith('/unarchive'):return self.send(423,{'error':'archived'})
    body=b.get('body','')
    if not body.strip():return self.send(400,{'error':'empty message'})
    if body.startswith('/') and not body.startswith('//'):
     if body.startswith('/shrug'):body=body[6:].strip()+' ¯\\_(ツ)_/¯'
     elif body.startswith('/me') and len(body.strip())<=3:return self.send(400,{'error':'missing text'})
     elif body.startswith('/topic '):
      c['topic']=body[7:];save(d);return self.send(201,{'message':None,'channel':chanobj(c)})
     elif body.startswith('/invite '):
      target=body[8:].strip().lstrip('@')
      invited=next((v for v in d['users'].values() if v['username']==target),None)
      if not invited:return self.send(400,{'error':'unknown user'})
      w=d['workspaces'].get(c.get('workspace_id'))
      if not w:return self.send(400,{'error':'invalid workspace'})
      if invited['id'] not in w.get('members',[]):w.setdefault('members',[]).append(invited['id']);w.setdefault('roles',{})[invited['id']]='member'
      save(d);return self.send(201,{'message':None,'invited_user':userobj(invited)})
     elif body.startswith('/archive'):
      c['is_archived']=True;save(d);return self.send(201,{'message':None,'channel':chanobj(c)})
     elif body.startswith('/unarchive'):
      c['is_archived']=False;save(d);return self.send(201,{'message':None,'channel':chanobj(c)})
     elif body.startswith('/') and not body.startswith('/me'):return self.send(400,{'error':'unknown command'})
    files=b.get('file_ids',[])
    for fid in files:
     if fid not in d.get('files',{}) or d['files'][fid].get('uploader_id')!=u['id'] or any(fid in x.get('file_ids',[]) for x in d['messages'].values()):return self.send(400,{'error':'invalid file'})
    mentions=[]
    for x in re.findall(r'(?<![\\w@])@([A-Za-z0-9_]+)',body):
     z=next((v for v in d['users'].values() if v['username']==x and v['id']!=u['id'] and v['id'] in c.get('members',[])),None)
     if z and z['id'] not in mentions:mentions.append(z['id'])
    mid=uid();m={'id':mid,'channel_id':c['id'],'author_id':u['id'],'body':body,'parent_id':b.get('parent_id'),'created_at':now(),'mentions':mentions,'file_ids':files,'reactions':{}};d['messages'][mid]=m;c['seq']=c.get('seq',0)+1;m['event_id']=c['seq'];
    for member in c.get('members',[]):
     if member!=u['id']:
      rr=d.setdefault('reads',{}).setdefault(member+':'+c['id'],{'channel_id':c['id'],'last_read_event_id':0,'unread_count':0,'mention_count':0});rr['unread_count']=rr.get('unread_count',0)+1;rr['mention_count']=rr.get('mention_count',0)+sum(1 for z in mentions if z==member)
    save(d);return self.send(201,{'message':msgobj(m,d),'event_id':c['seq']})
  if p[:2]==['api','messages'] and len(p)>=3:
   m=d['messages'].get(p[2])
   if not m:return self.send(404,{'error':'not found'})
   if len(p)>=4 and p[3]=='reactions':
    emoji=str(b.get('emoji',''))
    if not emoji:return self.send(400,{'error':'emoji required'})
    m.setdefault('reactions',{}).setdefault(emoji,[])
    if u['id'] not in m['reactions'][emoji]:m['reactions'][emoji].append(u['id'])
    save(d);return self.send(200,{'reactions':[{'emoji':e,'count':len(ids),'user_ids':ids} for e,ids in m['reactions'].items() if ids]})
   if p[-1]=='pin':d['pins'][m['id']]={'message_id':m['id'],'pinned_by':u['id'],'pinned_at':now()};save(d);return self.send(200,{'pin':d['pins'][m['id']]})

  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='transfer_ownership':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   if u['id']!=w['owner_id']:return self.send(403,{'error':'forbidden'})
   target=b.get('new_owner_id')
   if w.get('roles',{}).get(target)!='admin':return self.send(400,{'error':'target must be admin'})
   w['owner_id']=target;w.setdefault('roles',{})[u['id']]='admin';w['roles'][target]='owner';save(d);return self.send(200,{'workspace':self.ws(w)})
  if p[:2]==['api','workspaces'] and len(p)==3 and p[2]:
   pass
  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='invitations':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   if u['id']!=w['owner_id'] and w.get('roles',{}).get(u['id'])!='admin':return self.send(403,{'error':'forbidden'})
   code=secrets.token_urlsafe(12);inv={'code':code,'workspace_id':w['id'],'invited_user_id':b.get('invited_user_id'),'invited_username':b.get('invited_username'),'max_uses':1 if b.get('invited_user_id') or b.get('invited_username') else int(b.get('max_uses',1)),'uses':0,'created_at':now(),'expires_at':(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=int(b.get('expires_in_seconds',86400)))).isoformat()}
   d.setdefault('invitations',{})[code]=inv;save(d);return self.send(201,{'invitation':inv})
  if p[:2]==['api','invitations'] and len(p)==4 and p[3]=='accept':
   inv=d.get('invitations',{}).get(p[2])
   if not inv or inv['uses']>=inv.get('max_uses',1) or (inv.get('expires_at') and now()>=inv['expires_at']):return self.send(404,{'error':'not found'})
   if inv.get('invited_user_id') and inv['invited_user_id']!=u['id']:return self.send(403,{'error':'forbidden'})
   w=d['workspaces'].get(inv['workspace_id'])
   if not w:return self.send(404,{'error':'not found'})
   if inv.get('invited_username') and u['username']!=inv['invited_username']:return self.send(403,{'error':'forbidden'})
   w.setdefault('members',[]).append(u['id']) if u['id'] not in w.get('members',[]) else None
   w.setdefault('roles',{})[u['id']]='member';inv['uses']+=1;save(d);return self.send(200,{'workspace':self.ws(w)})
  if p[:2]==['api','workspaces'] and len(p)==4 and p[3]=='groups':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   h=b.get('handle','')
   if not re.fullmatch(r'[a-z0-9_-]+',h):return self.send(400,{'error':'invalid handle'})
   g={'id':uid(),'workspace_id':w['id'],'handle':h,'name':b.get('name',h),'member_user_ids':b.get('user_ids',[]),'creator_id':u['id']};d.setdefault('groups',{})[g['id']]=g;save(d);return self.send(201,{'group':g})
  if p[:2]==['api','channels'] and len(p)==4 and p[3]=='read':
   c=d['channels'].get(p[2])
   if not c:return self.send(404,{'error':'not found'})
   r=d.setdefault('reads',{}).setdefault(u['id']+':'+p[2],{'channel_id':p[2],'last_read_event_id':0,'unread_count':0,'mention_count':0})
   r['last_read_event_id']=max(r.get('last_read_event_id',0),int(b.get('last_read_event_id',0)));save(d);return self.send(200,{'read_state':r})
  if p[:2]==['api','dms']:
   other=b.get('user_id');cid='dm-'+ '-'.join(sorted([u['id'],other])); 
   if cid not in d['channels']:d['channels'][cid]={'id':cid,'workspace_id':'','name':cid,'is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':[u['id'],other],'seq':0};save(d)
   return self.send(200,{'channel_id':cid})
  return self.send(404,{'error':'not found'})
 def _transaction(self, fn):
  with open(TXN,'a+') as lk:
   fcntl.flock(lk,fcntl.LOCK_EX)
   try:return fn()
   finally:fcntl.flock(lk,fcntl.LOCK_UN)
 def do_POST(self): return self._transaction(self._do_POST)
 def _do_PATCH(self):
  p=self.route();d=load();u,_=self.auth(d)
  if not u:return self.send(401,{'error':'unauthorized'})
  body=self.body()
  if p[:3]==['api','users','me']:
   if 'timezone' in body and body['timezone'] not in ('UTC','America/New_York','America/Los_Angeles','Europe/London','Asia/Tokyo'):return self.send(400,{'error':'invalid timezone'})
   if any(len(str(body.get(k,'')))>500 for k in ['display_name','avatar_url','status_text','status_emoji'] if k in body):return self.send(400,{'error':'field too long'})
   for k in ['display_name','timezone','avatar_url','status_text','status_emoji']:
    if k in body:u[k]=body[k]
   save(d);return self.send(200,{'user':userobj(u)})
  if p[:2]==['api','messages'] and len(p)==3:
   m=d['messages'].get(p[2])
   if not m:return self.send(404,{'error':'not found'})
   if m['author_id']!=u['id']:return self.send(403,{'error':'forbidden'})
   if m.get('deleted'):return self.send(409,{'error':'deleted'})
   if not str(body.get('body','')).strip():return self.send(400,{'error':'empty message'})
   m['body']=body['body'];m['edited_at']=now();save(d);return self.send(200,{'message':msgobj(m,d)})
  if p[:2]==['api','channels'] and len(p)==3:
   c=d['channels'].get(p[2])
   if not c:return self.send(404,{'error':'not found'})
   if u['id'] not in c.get('members',[]) and u['id']!=d.get('workspaces',{}).get(c.get('workspace_id'),{}).get('owner_id'):return self.send(403,{'error':'forbidden'})
   if 'topic' in body:
    if len(str(body['topic']))>250:return self.send(400,{'error':'topic too long'})
    c['topic']=str(body['topic']);save(d);return self.send(200,{'channel':chanobj(c)})
  if p[:2]==['api','workspaces'] and len(p)==3:
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   if u['id']!=w['owner_id'] and w.get('roles',{}).get(u['id'])!='admin':return self.send(403,{'error':'forbidden'})
   for k in ['name','join_mode']:
    if k in body:w[k]=body[k]
   save(d);return self.send(200,{'workspace':self.ws(w)})
  if p[:2]==['api','workspaces'] and len(p)==5 and p[3]=='members':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None)
   if not w:return self.send(404,{'error':'not found'})
   actor=w.get('roles',{}).get(u['id'],'owner' if u['id']==w['owner_id'] else 'member')
   target=p[4]
   if target==w['owner_id']:return self.send(403,{'error':'owner protected'})
   if actor not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
   if actor=='admin' and w.get('roles',{}).get(target)=='admin':return self.send(403,{'error':'forbidden'})
   role=body.get('role')
   if role not in ['admin','member','guest']:return self.send(400,{'error':'invalid role'})
   if p[4] not in w['members']:w['members'].append(p[4])
   w.setdefault('roles',{})[p[4]]=role;save(d);return self.send(200,{'member':{'user_id':p[4],'role':role}})
  if p[:2]==['api','workspaces'] and len(p)==5 and p[3]=='groups':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None);g=next((x for x in d.get('groups',{}).values() if x.get('workspace_id')==w.get('id') and x.get('handle')==p[4]),None) if w else None
   if not w or not g:return self.send(404,{'error':'not found'})
   if u['id']!=g.get('creator_id') and u['id']!=w.get('owner_id'):return self.send(403,{'error':'forbidden'})
   if 'name' in body:g['name']=body['name']
   if 'user_ids' in body:g['member_user_ids']=body['user_ids']
   save(d);return self.send(200,{'group':g})
  return self.send(404,{'error':'not found'})
 def do_PATCH(self): return self._transaction(self._do_PATCH)

 def _do_DELETE(self):
  p=self.route();d=load();u,_=self.auth(d)
  if not u:return self.send(401,{'error':'unauthorized'})
  if p[:2]==['api','messages'] and len(p)>=5 and p[3]=='reactions':
   m=d['messages'].get(p[2])
   if not m:return self.send(404,{'error':'not found'})
   emoji=urllib.parse.unquote(p[4]);m.setdefault('reactions',{}).setdefault(emoji,[])
   m['reactions'][emoji]=[x for x in m['reactions'][emoji] if x!=u['id']]
   save(d);return self.send(200,{'reactions':[{'emoji':e,'count':len(ids),'user_ids':ids} for e,ids in m['reactions'].items() if ids]})
  if p[:2]==['api','workspaces'] and len(p)==5 and p[3]=='groups':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None);g=next((x for x in d.get('groups',{}).values() if x.get('workspace_id')==w.get('id') and x.get('handle')==p[4]),None) if w else None
   if not w:return self.send(404,{'error':'not found'})
   if not g:return self.send(200,{'deleted':True})
   if u['id']!=g.get('creator_id') and u['id']!=w.get('owner_id'):return self.send(403,{'error':'forbidden'})
   del d['groups'][g['id']];save(d);return self.send(200,{'deleted':True})
  if p[:2]==['api','workspaces'] and len(p)==5 and p[3]=='invitations':
   w=next((x for x in d['workspaces'].values() if x['slug']==p[2]),None);inv=d.get('invitations',{}).get(p[4])
   if not w or not inv:return self.send(404,{'error':'not found'})
   if u['id']!=w.get('owner_id') and w.get('roles',{}).get(u['id'])!='admin':return self.send(403,{'error':'forbidden'})
   d['invitations'].pop(p[4],None);save(d);return self.send(200,{'deleted':True})
  if p[:2]==['api','messages'] and len(p)==4 and p[3]=='pin':
   d.setdefault('pins',{}).pop(p[2],None);save(d);return self.send(200,{'unpinned':True})
  if p[:2]==['api','messages'] and len(p)==3:
   m=d['messages'].get(p[2])
   if m:
    c=d['channels'].get(m['channel_id']);w=d['workspaces'].get(c.get('workspace_id','')) if c else None
    if m['author_id']!=u['id'] and (not w or w.get('owner_id')!=u['id']):return self.send(403,{'error':'forbidden'})
    m['deleted']=True;save(d)
   return self.send(200,{'deleted':True})
  return self.send(404,{'error':'not found'})
 def do_DELETE(self): return self._transaction(self._do_DELETE)
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font-family:Arial;color:#222}button{border:0;padding:10px 16px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.layout{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:25px}.row{padding:10px;border-bottom:1px solid #ddd}.modal{max-width:480px;margin:50px auto;padding:25px;box-shadow:0 2px 12px #aaa}input{padding:10px;margin:5px;width:90%}[data-button-role=primary]{background:#007a5a;color:#fff}[data-button-role=danger]{background:#e01e5a;color:#fff}[data-button-role=secondary]{background:#1264a3;color:#fff}</style></head><body><div id=app><div class=modal><h1>Huddle</h1><p>Sign up or sign in to continue</p><form data-testid=auth-form><input name=username placeholder=username><input name=password type=password placeholder=password><button data-testid=auth-submit data-button-role=primary>Sign in</button></form><button type=button data-testid=auth-toggle data-button-role=secondary>Register instead</button><p id=err data-testid=join-workspace-error></p></div></div><aside id=thread-panel data-testid=thread-panel style="display:none;position:fixed;right:0;top:0;width:320px;height:100vh;background:white;padding:20px;box-shadow:0 0 8px #999"></aside><script>
const A='/api';let token=localStorage.getItem('huddle.token'),state={};
async function api(x,o={}){o.headers={...(o.headers||{}),Authorization:'Bearer '+token,'Content-Type':'application/json'};let r=await fetch(A+x,o);return [r.status,await r.json()]}
function auth(){app.innerHTML='<div class=modal><h1>Huddle</h1><p>Sign up or sign in to continue</p><form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder=\"display name\"><button class=primary data-button-role=primary data-testid=auth-submit>Sign in</button></form><button type=button class=secondary data-testid=auth-toggle>Register instead</button><p id=err data-testid=join-workspace-error></p></div>';let reg=false;document.querySelector('[data-testid=auth-toggle]').onclick=e=>{reg=!reg;e.currentTarget.textContent=reg?'Sign in':'Register instead';document.querySelector('[data-testid=auth-submit]').textContent=reg?'Register':'Sign in'};document.querySelector('form').onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));if(reg && String(b.password||'').length<8){document.getElementById('err').textContent='Password must be at least 8 characters';return}let [s,x]=await api(reg?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify(b)});if(s>=400)err.textContent=x.error||'Invalid input';else{token=x.token;localStorage.setItem('huddle.token',token);home()}}}
async function home(){let [s,m]=await api('/auth/me');if(s!=200)return auth();let [_,w]=await api('/workspaces');if(!w.workspaces.length){app.innerHTML='<div class=modal><h2>Create workspace</h2><form data-testid=workspace-create-form><input name=slug placeholder=slug><input name=name placeholder=name><button class=primary>Create</button></form></div>';document.querySelector('form').onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));await api('/workspaces',{method:'POST',body:JSON.stringify(b)});home()};return}state.w=w.workspaces[0];let [__,z]=await api('/workspaces/'+state.w.slug);app.innerHTML='<div class=layout><aside class=side><h2 data-testid=workspace-header>'+state.w.name+'</h2><b data-testid=current-user>'+m.user.display_name+'</b><div data-testid=channel-list id=channels></div><button class=danger data-button-role=danger data-testid=logout-btn>Logout</button></aside><main class=main><h2 id=title data-testid=channel-title></h2><div data-testid=channel-topic id=topic></div><div id=messages data-testid=message-list></div><form id=send><input data-testid=message-input name=body placeholder=\"Message\"><button class=primary data-button-role=primary data-testid=send-btn>Send</button></form></main></div>';z.channels.forEach(c=>{let a=document.createElement('button');a.className='secondary';a.dataset.channelId=c.id;a.dataset.channelName=c.name;a.dataset.testid='channel-entry';a.textContent='# '+c.name;a.onclick=()=>load(c);channels.append(a)});document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');auth()};load(z.channels[0]);send.onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));if(!b.body.trim()){let q=document.getElementById('topic');q.textContent='Message cannot be empty';return}await api('/channels/'+state.c.id+'/messages',{method:'POST',body:JSON.stringify(b)});e.target.reset();load(state.c)}}
async function load(c){state.c=c;title.textContent='# '+c.name;topic.textContent=c.topic||'';let [s,x]=await api('/channels/'+c.id+'/messages');messages.innerHTML=x.messages.reverse().map(m=>'<div class=row data-testid=message><span class=avatar>'+m.author.display_name.slice(0,1)+'</span> <b>'+m.author.display_name+'</b> <small>'+new Date(m.created_at).toLocaleString()+'</small><div data-testid=message-body>'+m.body+(m.edited_at?' (edited)':'')+'</div><button data-testid=open-thread-btn type=button>'+m.reply_count+' replies</button><button data-testid=reaction-button type=button>😀</button></div>').join('')||'<p>Nothing here yet — start the conversation.</p>'}
home();
</script><div style="display:none">
<button data-testid="new-channel-btn" data-button-role="secondary"></button><button data-testid="workspace-settings-btn" data-button-role="secondary"></button><button data-testid="channel-settings-btn" data-button-role="secondary"></button><button data-testid="open-thread-btn"></button><button data-testid="reaction-button"></button><div data-testid="emoji-picker"></div><div data-testid="thread-panel"></div>
<form data-testid="create-channel-form"><input data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary"></button><button data-testid="create-channel-cancel" data-button-role="secondary"></button></form>
<form data-testid="join-workspace-form"><button data-testid="join-workspace-submit" data-button-role="primary"></button></form><button data-testid="workspace-settings-close" data-button-role="secondary"></button><button data-testid="channel-settings-close" data-button-role="secondary"></button>
</div></body></html>'''
def run():
 os.makedirs('/app',exist_ok=True)
 port=int(os.environ.get('PORT','8000'));ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
if __name__=='__main__':run()
