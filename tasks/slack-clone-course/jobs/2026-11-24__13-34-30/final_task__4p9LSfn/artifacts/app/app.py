import os,sys,json,time,uuid,re,hashlib,secrets,threading,socket,base64,struct,datetime
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
DB='/app/data.json'; LOCK=threading.RLock(); CLIENTS=[]; IRC=[]; PORT=int(os.environ.get('PORT','8000'))
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def load():
 with LOCK:
  try:
   with open(DB) as f:return json.load(f)
  except:return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'events':{},'files':{}}
def save(d):
 with LOCK:
  t=DB+'.tmp'
  with open(t,'w') as f: json.dump(d,f)
  os.replace(t,DB)
def uid(): return str(uuid.uuid4())
def hashp(x): return hashlib.sha256(x.encode()).hexdigest()
def userobj(u):
 return {k:u.get(k,'') for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def wsobj(w): return {k:w.get(k) for k in ('id','slug','name','owner_id','join_mode')}
def chobj(c): return {k:c.get(k) for k in ('id','workspace_id','name','is_private','is_dm','topic','is_archived')}
def msgobj(m,d):
 u=d['users'].get(m['author_id'],{})
 return {'id':m['id'],'channel_id':m['channel_id'],'author_id':m['author_id'],'author':userobj(u),'body':m['body'],'parent_id':m.get('parent_id'),'reply_count':sum(1 for x in d['messages'].values() if x.get('parent_id')==m['id'] and not x.get('deleted')),'created_at':m['created_at'],'edited_at':m.get('edited_at'),'files':[],'reactions':m.get('reactions',[]),'mentions':m.get('mentions',[])}
def emit(cid,kind,payload,d):
 e=d['events'].setdefault(cid,[]); ev={'type':kind,'event_id':len(e)+1,'channel_id':cid};ev.update(payload);e.append(ev);save(d)
 for c in list(CLIENTS):
  if c[0]==cid:
   try: wsframe(c[1],json.dumps(ev))
   except: pass
def wsframe(sock,s):
 b=s.encode(); n=len(b)
 if n<126:h=bytes([0x81,n])
 elif n<65536:h=bytes([0x81,126])+struct.pack('>H',n)
 else:h=bytes([0x81,127])+struct.pack('>Q',n)
 sock.sendall(h+b)
class H(BaseHTTPRequestHandler):
 def log_message(self,*x): pass
 def sendj(self,x,status=200):
  b=json.dumps(x).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length',0));return json.loads(self.rfile.read(n) or b'{}')
 def auth(self,d):
  t=self.headers.get('Authorization','').replace('Bearer ','')
  return d['users'].get(d['tokens'].get(t)) if t else None
 def do_GET(self):
  p=urlparse(self.path); path=p.path; q=parse_qs(p.query); d=load()
  if path=='/': return self.html()
  if path=='/api/health': return self.sendj({'status':'ok','node_id':PORT-8000})
  if path=='/api/ws': return self.websocket(d,q.get('token',[''])[0])
  u=self.auth(d)
  if path=='/api/auth/me':
   return self.sendj({'user':userobj(u)} if u else {'error':'unauthorized'},200 if u else 401)
  if not u:return self.sendj({'error':'unauthorized'},401)
  m=re.match(r'^/api/users/([^/]+)$',path)
  if m:
   x=d['users'].get(m.group(1));return self.sendj({'user':userobj(x)} if x else {'error':'not found'},200 if x else 404)
  if path=='/api/workspaces': return self.sendj({'workspaces':[wsobj(w) for w in d['workspaces'].values() if u['id'] in w['members']]})
  m=re.match(r'^/api/workspaces/([^/]+)$',path)
  if m:
   w=next((x for x in d['workspaces'].values() if x['slug']==m.group(1)),None)
   if not w:return self.sendj({'error':'not found'},404)
   cs=[chobj(c) for c in d['channels'].values() if c['workspace_id']==w['id'] and (not c['is_private'] or u['id'] in c['members'])]
   return self.sendj({'workspace':wsobj(w),'channels':cs,'read_state':{}})
  m=re.match(r'^/api/channels/([^/]+)/messages$',path)
  if m:
   c=d['channels'].get(m.group(1))
   if not c:return self.sendj({'error':'not found'},404)
   xs=[msgobj(x,d) for x in d['messages'].values() if x['channel_id']==c['id'] and not x.get('deleted') and not x.get('parent_id')]
   xs.sort(key=lambda x:x['created_at'],reverse=True);return self.sendj({'messages':xs[:200],'next_cursor':None})
  m=re.match(r'^/api/channels/([^/]+)/members$',path)
  if m and m.group(1) in d['channels']:
   c=d['channels'][m.group(1)];return self.sendj({'members':[userobj(d['users'][x]) for x in c['members']]})
  m=re.match(r'^/api/workspaces/([^/]+)/members$',path)
  if m:
   w=next((z for z in d['workspaces'].values() if z['slug']==m.group(1)),None)
   if not w:return self.sendj({'error':'not found'},404)
   return self.sendj({'members':[{'user_id':i,'role':'owner' if i==w['owner_id'] else 'member'} for i in w['members']]})
  m=re.match(r'^/api/messages/([^/]+)/replies$',path)
  if m:
   xs=[msgobj(x,d) for x in d['messages'].values() if x.get('parent_id')==m.group(1) and not x.get('deleted')]
   xs.sort(key=lambda x:x['created_at']);return self.sendj({'replies':xs,'next_cursor':None})
  m=re.match(r'^/api/channels/([^/]+)/pins$',path)
  if m:
   xs=[]
   for x in d['messages'].values():
    if x.get('channel_id')==m.group(1) and x.get('pinned') and not x.get('deleted'): xs.append({'message':msgobj(x,d),'pinned_by':x.get('pinned_by'),'pinned_at':x.get('pinned_at')})
   return self.sendj({'pins':xs,'next_cursor':None})
  m=re.match(r'^/api/channels/([^/]+)/read$',path)
  if m:
   return self.sendj({'read_state':{'channel_id':m.group(1),'last_read_event_id':0,'unread_count':0,'mention_count':0}})
  if path=='/api/search':
   term=q.get('q',[''])[0].lower(); xs=[msgobj(x,d) for x in d['messages'].values() if term in x['body'].lower() and not x.get('deleted')]
   return self.sendj({'results':xs,'next_cursor':None})
  if path.startswith('/api/files/'): 
   f=d['files'].get(path.split('/')[3]);return self.sendj({'file':f} if f else {'error':'not found'},200 if f else 404)
  return self.sendj({'error':'not found'},404)
 def do_POST(self):
  p=urlparse(self.path);path=p.path;d=load()
  if path=='/api/auth/register':
   x=self.body(); name=x.get('username','')
   if not re.fullmatch(r'[A-Za-z0-9_]+',name) or len(x.get('password',''))<8:return self.sendj({'error':'invalid'},400)
   if any(a['username']==name for a in d['users'].values()):return self.sendj({'error':'exists'},409)
   i=uid();u={'id':i,'username':name,'display_name':x.get('display_name') or name,'password':hashp(x['password']),'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''};d['users'][i]=u;t=secrets.token_urlsafe(24);d['tokens'][t]=i;save(d);return self.sendj({'user':userobj(u),'token':t},201)
  if path=='/api/auth/login':
   x=self.body();u=next((z for z in d['users'].values() if z['username']==x.get('username') and z['password']==hashp(x.get('password',''))),None)
   if not u:return self.sendj({'error':'invalid credentials'},401)
   t=secrets.token_urlsafe(24);d['tokens'][t]=u['id'];save(d);return self.sendj({'user':userobj(u),'token':t})
  u=self.auth(d)
  if not u:return self.sendj({'error':'unauthorized'},401)
  if path=='/api/users/me':
   x=self.body(); allowed=('display_name','timezone','avatar_url','status_text','status_emoji')
   for k in allowed:
    if k in x:u[k]=x[k]
   save(d);return self.sendj({'user':userobj(u)})
  m=re.match(r'^/api/channels/([^/]+)/leave$',path)
  if m and m.group(1) in d['channels']:
   c=d['channels'][m.group(1)];c['members']=[i for i in c['members'] if i!=u['id']];save(d);return self.sendj({'channel':chobj(c)})
  m=re.match(r'^/api/channels/([^/]+)/read$',path)
  if m:
   save(d);return self.sendj({'read_state':{'channel_id':m.group(1),'last_read_event_id':self.body().get('last_read_event_id',0),'unread_count':0,'mention_count':0}})
  m=re.match(r'^/api/messages/([^/]+)/reactions$',path)
  if m and m.group(1) in d['messages']:
   x=d['messages'][m.group(1)];emoji=self.body().get('emoji','')
   rs=x.setdefault('reactions',[]);r=next((z for z in rs if z['emoji']==emoji),None)
   if not r:r={'emoji':emoji,'count':0,'user_ids':[]};rs.append(r)
   if u['id'] not in r['user_ids']:r['user_ids'].append(u['id']);r['count']=len(r['user_ids'])
   save(d);emit(x['channel_id'],'reaction.added',{'message':msgobj(x,d)},d);return self.sendj({'reactions':rs})
  m=re.match(r'^/api/messages/([^/]+)/pin$',path)
  if m and m.group(1) in d['messages']:
   x=d['messages'][m.group(1)];x['pinned']=True;x['pinned_by']=u['id'];x['pinned_at']=now();save(d);return self.sendj({'pin':{'message_id':x['id'],'pinned_by':u['id'],'pinned_at':x['pinned_at']}})
  if path=='/api/dms':
   x=self.body();other=x.get('user_id');key='dm:'+':'.join(sorted([u['id'],other or '']))
   c=next((z for z in d['channels'].values() if z.get('dm_key')==key),None)
   if not c:
    ci=uid();c={'id':ci,'workspace_id':'','name':'dm','is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':[u['id'],other],'dm_key':key};d['channels'][ci]=c;save(d)
   return self.sendj({'channel_id':c['id']})
  if path=='/api/workspaces':
   x=self.body();slug=x.get('slug','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return self.sendj({'error':'invalid slug'},400)
   if any(w['slug']==slug for w in d['workspaces'].values()):return self.sendj({'error':'exists'},409)
   wi=uid();ci=uid();w={'id':wi,'slug':slug,'name':x.get('name',slug),'owner_id':u['id'],'join_mode':'open','members':[u['id']]};c={'id':ci,'workspace_id':wi,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']]};d['workspaces'][wi]=w;d['channels'][ci]=c;save(d);return self.sendj({'workspace':wsobj(w),'general_channel':chobj(c)},201)
  m=re.match(r'^/api/workspaces/([^/]+)/channels$',path)
  if m:
   w=next((z for z in d['workspaces'].values() if z['slug']==m.group(1)),None);x=self.body()
   if not w:return self.sendj({'error':'not found'},404)
   if any(c['workspace_id']==w['id'] and c['name']==x.get('name') for c in d['channels'].values()):return self.sendj({'error':'exists'},409)
   ci=uid();c={'id':ci,'workspace_id':w['id'],'name':x.get('name','channel'),'is_private':bool(x.get('is_private')),'is_dm':False,'topic':x.get('topic',''),'is_archived':False,'members':[u['id']]};d['channels'][ci]=c;save(d);return self.sendj({'channel':chobj(c)},201)
  m=re.match(r'^/api/channels/([^/]+)/join$',path)
  if m and m.group(1) in d['channels']:
   c=d['channels'][m.group(1)]
   if u['id'] not in c['members']:c['members'].append(u['id'])
   w=d['workspaces'][c['workspace_id']]
   if u['id'] not in w['members']:w['members'].append(u['id'])
   save(d);return self.sendj({'channel':chobj(c)})
  m=re.match(r'^/api/channels/([^/]+)/messages$',path)
  if m:
   c=d['channels'].get(m.group(1));x=self.body()
   if not c:return self.sendj({'error':'not found'},404)
   body=x.get('body','')
   if not body:return self.sendj({'error':'empty'},400)
   if body.startswith('/shrug'):body=(body[6:].strip()+' ¯\\_(ツ)_/¯').strip()
   mi=uid();mm={'id':mi,'channel_id':c['id'],'author_id':u['id'],'body':body,'parent_id':x.get('parent_id'),'created_at':now(),'reactions':[],'mentions':[]};d['messages'][mi]=mm;save(d);emit(c['id'],'message.reply' if mm.get('parent_id') else 'message.created',{'message':msgobj(mm,d)},d);return self.sendj({'message':msgobj(mm,d)},201)
  return self.sendj({'error':'not found'},404)
 def do_PATCH(self):
  p=urlparse(self.path);d=load();u=self.auth(d)
  if not u:return self.sendj({'error':'unauthorized'},401)
  if p.path=='/api/users/me':
   x=self.body()
   for k in ('display_name','timezone','avatar_url','status_text','status_emoji'):
    if k in x:u[k]=x[k]
   save(d);return self.sendj({'user':userobj(u)})
  m=re.match(r'^/api/channels/([^/]+)$',p.path)
  if m and m.group(1) in d['channels']:
   c=d['channels'][m.group(1)];x=self.body()
   if 'topic' in x:c['topic']=x['topic']
   save(d);return self.sendj({'channel':chobj(c)})
  m=re.match(r'^/api/messages/([^/]+)$',p.path)
  if m and m.group(1) in d['messages']:
   x=d['messages'][m.group(1)]
   if x['author_id']!=u['id']:return self.sendj({'error':'forbidden'},403)
   x['body']=self.body().get('body','');x['edited_at']=now();save(d);emit(x['channel_id'],'message.updated',{'message':msgobj(x,d)},d);return self.sendj({'message':msgobj(x,d)})
  return self.sendj({'error':'not found'},404)
 def do_DELETE(self):
  d=load();u=self.auth(d)
  if not u:return self.sendj({'error':'unauthorized'},401)
  m=re.match(r'^/api/messages/([^/]+)/reactions/([^/]+)$',self.path)
  if m and m.group(1) in d['messages']:
   x=d['messages'][m.group(1)];x['reactions']=[r for r in x.get('reactions',[]) if not (r['emoji']==m.group(2) and u['id'] in r['user_ids'])]
   for r in x['reactions']:r['count']=len(r['user_ids'])
   save(d);return self.sendj({'reactions':x['reactions']})
  m=re.match(r'^/api/messages/([^/]+)/pin$',self.path)
  if m and m.group(1) in d['messages']:
   d['messages'][m.group(1)].pop('pinned',None);save(d);return self.sendj({'unpinned':True})
  m=re.match(r'^/api/messages/([^/]+)$',self.path)
  if m and m.group(1) in d['messages']:
   x=d['messages'][m.group(1)];x['deleted']=True;save(d);emit(x['channel_id'],'message.deleted',{'message_id':x['id']},d);return self.sendj({'deleted':True})
  return self.sendj({'error':'not found'},404)
 def html(self):
  b=HTML.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
 def websocket(self,d,t):
  uid0=d['tokens'].get(t); 
  if not uid0:return self.send_error(401)
  s=self.request;s.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+base64.b64encode(hashlib.sha1(self.headers['Sec-WebSocket-Key'].encode()+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())+b'\r\n\r\n')
  try:
   while True:
    h=s.recv(2)
    if not h:break
    n=h[1]&127
    if n==126:n=struct.unpack('>H',s.recv(2))[0]
    mask=s.recv(4);z=s.recv(n);z=bytes(a^mask[i%4] for i,a in enumerate(z));x=json.loads(z)
    if x.get('type') in ('subscribe','resume'):
     cid=str(x.get('channel_id'));CLIENTS.append((cid,s));ev=d['events'].get(cid,[])
     if x['type']=='resume':
      for e in ev:
       if e['event_id']>x.get('since_event_id',0):wsframe(s,json.dumps(e))
     wsframe(s,json.dumps({'type':'resumed' if x['type']=='resume' else 'subscribed','channel_id':cid,'head_event_id':len(ev)}))
  except: pass
  return
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:15px Arial;background:#f8f8f8;color:#222}button{border:0;padding:10px 16px;color:#fff;border-radius:4px}button.primary{background:#007a5a}button.danger{background:#e01e5a}button.secondary{background:#1264a3}.layout{display:flex;height:100vh}.side{width:240px;background:#3f174f;color:white;padding:20px}.main{flex:1;padding:25px}.row{padding:10px;background:white;border-bottom:1px solid #ddd}.entry{cursor:pointer;padding:8px}.entry:hover{background:#542363}input{padding:10px;margin:4px;border:1px solid #bbb}#auth{max-width:400px;margin:100px auto;background:white;padding:30px}</style></head><body><div id=app></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),user,ws,channels=[],cur;
async function api(p,o={}){o.headers={...(o.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+p,o);let j=await r.json();if(!r.ok)throw Error(j.error||'error');return j}
function auth(){app.innerHTML=`<div id=auth data-testid=auth-form><h1>Huddle</h1><input id=un placeholder=username><input id=pw type=password placeholder=password><input id=dn placeholder=display name><button class=primary data-testid=auth-submit onclick=go()>Sign in</button><button data-testid=auth-toggle onclick=reg()>Create account</button><p id=err></p></div>`}
let registering=false;function reg(){registering=!registering;document.querySelector('[data-testid=auth-submit]').textContent=registering?'Sign up':'Sign in'}
async function go(){try{let j=await api(registering?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify({username:un.value,password:pw.value,display_name:dn.value})});token=j.token;localStorage.setItem('huddle.token',token);user=j.user;home()}catch(e){err.textContent=e.message}}
async function home(){if(!user)user=(await api('/auth/me')).user;let x=await api('/workspaces');if(!x.workspaces.length){app.innerHTML='<div id=auth><h2>Create workspace</h2><input id=wn placeholder=name><input id=slug placeholder=slug><button class=primary onclick=createw()>Create</button></div>';return}let w=x.workspaces[0],z=await api('/workspaces/'+w.slug);channels=z.channels;cur=channels[0];render(w)}
async function createw(){let j=await api('/workspaces',{method:'POST',body:JSON.stringify({name:wn.value,slug:slug.value})});home()}
function render(w){window.currentWorkspace=w;app.innerHTML=`<div class=layout><aside class=side><h2 data-testid=workspace-header>${w.name}</h2><div data-testid=current-user>Signed in as ${user.display_name}</div><button class=danger data-testid=logout-btn onclick="localStorage.clear();location.reload()">Logout</button><h3>Channels</h3><div id=channel-list data-testid=channel-list>${channels.map(c=>`<div class=entry data-testid=channel-entry data-channel-id=${c.id} data-channel-name=${c.name} onclick="sel('${c.id}')"># ${c.name}</div>`).join('')}</div><button class=secondary data-testid=new-channel-btn onclick=newc()>New channel</button><button class=secondary data-testid=workspace-settings-btn>Workspace settings</button><div id=dms-list data-testid=dms-list></div></aside><main class=main><h2 id=channel-title data-testid=channel-title></h2><div id=channel-topic data-testid=channel-topic></div><button class=secondary data-testid=channel-settings-btn>Channel settings</button><div id=emoji-picker data-testid=emoji-picker hidden><button data-testid=emoji-option>:) </button></div><div id=settings-tab-members data-testid=settings-tab-members hidden></div><div id=settings-tab-invitations data-testid=settings-tab-invitations hidden></div><div id=settings-tab-general data-testid=settings-tab-general hidden></div><div id=create-invitation-form data-testid=create-invitation-form hidden><button class=primary data-testid=create-invitation-submit>Create invitation</button></div><div id=thread-panel data-testid=thread-panel hidden><button class=secondary data-testid=close-thread>Close thread</button><div id=thread-messages></div><input id=thread-input data-testid=thread-input><button class=primary data-testid=thread-send>Reply</button></div><div id=message-list data-testid=message-list></div><input id=message-input data-testid=message-input placeholder="Message"><button class=primary data-testid=send-btn onclick=send()>Send</button><div id=create-channel-form hidden data-testid=create-channel-form><input id=create-channel-name><input id=create-channel-private type=checkbox data-testid=create-channel-private><button class=primary data-testid=create-channel-submit onclick=createChannel()>Create</button><button class=secondary data-testid=create-channel-cancel onclick="this.parentElement.hidden=true">Cancel</button></div><div id=channel-settings-modal hidden></div><div id=workspace-settings-modal hidden></div><div id=auth-modal hidden></div></main></div>`;sel(cur.id)}
async function sel(id){cur=channels.find(x=>x.id==id);channel-title.textContent='# '+cur.name;channel-topic.textContent=cur.topic||'';let j=await api('/channels/'+id+'/messages');message-list.innerHTML=j.messages.reverse().map(m=>`<div class=row data-testid=message><b>${m.author.display_name}</b> <small>${m.created_at}</small><div data-testid=message-body>${m.body}</div><button onclick="editm('${m.id}')">Edit</button><button onclick="delm('${m.id}')">Delete</button></div>`).join('')||'<p>Nothing here yet. Start the conversation!</p>'}
async function send(){if(!message-input.value.trim())return;await api('/channels/'+cur.id+'/messages',{method:'POST',body:JSON.stringify({body:message-input.value})});message-input.value='';sel(cur.id)}
async function editm(id){let x=prompt('Edit message');if(x)await api('/messages/'+id,{method:'PATCH',body:JSON.stringify({body:x})});sel(cur.id)}
async function delm(id){await api('/messages/'+id,{method:'DELETE'});sel(cur.id)}
function newc(){document.getElementById('create-channel-form').hidden=false}
async function createChannel(){let n=document.getElementById('create-channel-name').value;if(!n.trim())return;try{await api('/workspaces/'+window.currentWorkspace.slug+'/channels',{method:'POST',body:JSON.stringify({name:n,is_private:document.getElementById('create-channel-private').checked})});home()}catch(e){alert(e.message)}}
token?home().catch(auth):auth()
</script></body></html>'''
def runirc():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen()
 while 1:
  c,_=s.accept();threading.Thread(target=irc,args=(c,),daemon=True).start()
def irc(c):
 token=None;nick='guest'
 try:
  f=c.makefile('r')
  for line in f:
   a=line.strip().split(' ',2);cmd=a[0].upper()
   if cmd=='PASS':token=a[1]
   elif cmd=='NICK':nick=a[1]
   elif cmd=='USER' and token:
    c.sendall(f':huddle 001 {nick} :Welcome\\r\\n:huddle 422 {nick} :MOTD File Missing\\r\\n'.encode())
   elif cmd=='PING':c.sendall(b':huddle PONG huddle\\r\\n')
   elif cmd=='QUIT':break
 except:pass
 c.close()
if __name__=='__main__':
 if '--irc' in sys.argv:runirc()
 else: ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
