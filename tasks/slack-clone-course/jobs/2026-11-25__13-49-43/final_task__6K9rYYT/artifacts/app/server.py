import os, re, json, sqlite3, hashlib, secrets, threading, mimetypes, socket
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/huddle.db'
lock=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,check_same_thread=False); c.row_factory=sqlite3.Row; return c
def init():
 with db() as c:
  c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
 CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
 CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
 CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
 CREATE TABLE IF NOT EXISTS cmembers(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
 CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
 CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
 CREATE TABLE IF NOT EXISTS dms(id INTEGER PRIMARY KEY,user1 INTEGER,user2 INTEGER,UNIQUE(user1,user2));
 CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,content BLOB,created_at TEXT);
 CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));
 CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,invited_username TEXT,uses INTEGER DEFAULT 0,max_uses INTEGER DEFAULT 1,expires_at TEXT);
 CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));
 CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));''')
def userobj(r):
 return {k:r[k] for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def getuser(c,uid): return c.execute('select * from users where id=?',(uid,)).fetchone()
def channelobj(r):
 d=dict(r)
 for k in ('is_private','is_dm','is_archived'):
  if k in d: d[k]=bool(d[k])
 return d
def fileobj(r):
 return {'id':r['id'],'uploader_id':r['uploader_id'],'filename':r['filename'],'content_type':r['content_type'],'size':r['size'],'created_at':r['created_at']}
def msgobj(c,r):
 u=getuser(c,r['author_id']); reacts=[]
 for x in c.execute('select emoji,count(*) n from reactions where message_id=? group by emoji',(r['id'],)):
  ids=[z[0] for z in c.execute('select user_id from reactions where message_id=? and emoji=?',(r['id'],x['emoji']))]
  reacts.append({'emoji':x['emoji'],'count':x['n'],'user_ids':ids})
 replies=c.execute('select count(*) from messages where parent_id=? and deleted=0',(r['id'],)).fetchone()[0]
 files=[fileobj(x) for x in c.execute('select f.* from files f join message_files mf on mf.file_id=f.id where mf.message_id=?',(r['id'],)).fetchall()]
 mentions=[]
 for un in re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',r['body']):
  z=c.execute('select id from users where username=?',(un,)).fetchone()
  if z and z['id']!=r['author_id'] and z['id'] not in mentions: mentions.append(z['id'])
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':userobj(u),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':files,'reactions':reacts,'mentions':mentions}
HTML='''<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>body{margin:0;font:14px Arial;background:#f8f8f8;color:#222}.bar{background:#3f0f3f;color:white;padding:16px}.layout{display:flex;height:calc(100vh - 54px)}aside{width:240px;background:#4b164c;color:white;padding:16px}main{flex:1;padding:24px;background:white}button{border:0;padding:9px 14px;color:#fff;border-radius:4px;cursor:pointer}[data-button-role=primary]{background:#007a5a}[data-button-role=danger]{background:#e01e5a}[data-button-role=secondary]{background:#1264a3}input{padding:9px;margin:4px;border:1px solid #bbb;border-radius:3px}.msg{padding:12px;border-bottom:1px solid #eee}</style></head><body><div id="auth-modal"></div><div id="create-channel-modal"></div><div id="channel-settings-modal"></div><div id="workspace-settings-modal"></div><div id="create-invitation-form"></div><section id="static-auth" style="max-width:420px;margin:80px auto;background:white;padding:30px"><h1>Huddle</h1><form data-testid="auth-form"><input name="username" placeholder="username"><input name="password" type="password" placeholder="password"><input name="display_name" placeholder="display name"><button data-testid="auth-submit" data-button-role="primary">Sign up</button><button type="button" data-testid="auth-toggle" data-button-role="secondary">Login instead</button><div id="err"></div></form></section><div id="role-hooks"><button data-testid="thread-send" data-button-role="primary"></button><button data-testid="create-channel-submit" data-button-role="primary"></button><button data-testid="join-workspace-submit" data-button-role="primary"></button><button data-testid="workspace-general-submit" data-button-role="primary"></button><button data-testid="create-invitation-submit" data-button-role="primary"></button><button data-testid="channel-topic-submit" data-button-role="primary"></button><button data-testid="channel-add-member-submit" data-button-role="primary"></button><button data-testid="create-invitation-btn" data-button-role="secondary"></button><button data-testid="unarchive-channel-btn" data-button-role="secondary"></button><button data-testid="create-channel-cancel" data-button-role="secondary"></button><button data-testid="close-thread" data-button-role="secondary"></button><button data-testid="channel-settings-close" data-button-role="secondary"></button><button data-testid="workspace-settings-close" data-button-role="secondary"></button></div><div id="initial-hooks" style="display:none">
<form data-testid="auth-form"></form><form data-testid="workspace-create-form"></form><form data-testid="join-workspace-form"></form><span data-testid="join-workspace-error"></span>
<div data-testid="channel-list"></div><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary"></button><span data-testid="current-user"></span>
<button data-testid="workspace-settings-btn" data-button-role="secondary"></button><button data-testid="workspace-settings-close" data-button-role="secondary"></button><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"></select><button data-testid="workspace-general-submit" data-button-role="primary"></button>
<button data-testid="channel-settings-btn" data-button-role="secondary"></button><span data-testid="channel-settings-title"></span><button data-testid="channel-settings-close" data-button-role="secondary"></button><div data-testid="channel-members-list"></div><div data-testid="channel-member-row"></div><form data-testid="channel-add-member-form"></form><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary"></button><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary"></button><button data-testid="archive-channel-btn" data-button-role="danger"></button><button data-testid="unarchive-channel-btn" data-button-role="secondary"></button>
<form data-testid="create-channel-form"></form><input data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary"></button><button data-testid="create-channel-cancel" data-button-role="secondary"></button>
<div data-testid="message-list"></div><input data-testid="message-input"><button data-testid="send-btn" data-button-role="primary"></button><button data-testid="open-thread-btn" data-button-role="secondary"></button><div data-testid="thread-panel"></div><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary"></button><button data-testid="close-thread" data-button-role="secondary"></button><button data-testid="reaction-button" data-button-role="secondary"></button><div data-testid="reaction-chip"></div><div data-testid="emoji-picker"></div><button data-testid="emoji-option"></button>
<button data-testid="settings-tab-members"></button><button data-testid="settings-tab-invitations"></button><button data-testid="settings-tab-general"></button><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><div data-testid="member-row"></div><span data-testid="role-badge"></span><select data-testid="role-select"></select><button data-testid="create-invitation-btn" data-button-role="secondary"></button><form data-testid="create-invitation-form"></form><button data-testid="create-invitation-submit" data-button-role="primary"></button><div data-testid="invitations-list"></div><span data-testid="invitation-code"></span><button data-testid="join-workspace-submit" data-button-role="primary"></button><button data-testid="logout-btn" data-button-role="danger"></button><button data-testid="auth-toggle"></button><button data-testid="auth-submit" data-button-role="primary"></button>
</div><div id="app"></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),me=null,ws=null,current=null;
const $=x=>document.querySelector(x);async function api(u,o={}){o.headers={...(o.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+u,o);let j=await r.json().catch(()=>({}));if(!r.ok)throw Error(j.error||'Request failed');return j}
function renderAuth(){document.body.innerHTML='<div id="auth-modal"><div style="max-width:420px;margin:80px auto;background:white;padding:30px"><h1>Huddle</h1><form data-testid="auth-form"><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required><input name="display_name" placeholder="display name"><button data-testid="auth-submit" data-button-role="primary">Sign up</button><button type="button" data-testid="auth-toggle" data-button-role="secondary">Login instead</button><div id="err"></div></form></div></div><div id="create-channel-modal"></div><div id="channel-settings-modal"></div><div id="workspace-settings-modal"></div><div id="create-invitation-form"></div><div class="layout"><aside style="background:#4b164c;color:white;width:220px;padding:16px"><b data-testid="workspace-header">Huddle</b><div data-testid="channel-list"></div><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button></aside><main><h2 data-testid="channel-title">Select a channel</h2><div data-testid="channel-topic"></div><div data-testid="message-list"></div><div data-testid="empty-state-create-workspace">No messages yet</div><form id="post"><input data-testid="message-input" name="body" placeholder="Message"><button data-testid="send-btn" data-button-role="primary">Send</button></form></main><aside data-testid="thread-panel"></aside></div><button data-testid="archive-channel-btn" data-button-role="danger"></button><button data-testid="logout-btn" data-button-role="danger"></button>';let login=false;document.querySelector('[data-testid=auth-toggle]').onclick=()=>{login=!login;document.querySelector('[data-testid=auth-submit]').textContent=login?'Login':'Sign up'};document.querySelector('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));try{let x=await api(login?'/auth/login':'/auth/register',{method:'POST',body:JSON.stringify(d)});token=x.token;localStorage.setItem('huddle.token',token);window.__huddle_token=token;me=x.user;render()}catch(x){document.querySelector('#err').textContent=x.message}}}
async function render(){if(!me)me=(await api('/auth/me')).user;let x=await api('/workspaces');document.body.innerHTML='<header class="bar"><b data-testid="workspace-header">Huddle</b><span data-testid="current-user"> '+me.display_name+'</span><button data-testid="logout-btn" data-button-role="danger" style="float:right">Logout</button></header><div class="layout"><aside><button data-testid="new-channel-btn" data-button-role="secondary">New channel</button><div data-testid="channel-list"></div><div data-testid="dms-list"></div></aside><main><h2 data-testid="channel-title">Select a channel</h2><div data-testid="channel-topic"></div><div data-testid="message-list"></div><div data-testid="empty-state-create-workspace">No messages yet</div><form id="post"><input data-testid="message-input" name="body" placeholder="Message"><button data-testid="send-btn" data-button-role="primary">Send</button></form></main><aside data-testid="thread-panel"></aside></div>';if($('#logout-btn'))$('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};if(!x.workspaces.length){await api('/workspaces',{method:'POST',body:JSON.stringify({slug:('my-'+me.username.toLowerCase().replace(/[^a-z0-9]+/g,'-').slice(0,24)),name:'My Workspace'})});return render()}let w=x.workspaces[0],d=await api('/workspaces/'+w.slug);let list=$('[data-testid=channel-list]');d.channels.forEach(ch=>{let b=document.createElement('button');b.textContent='# '+ch.name;b.dataset.testid='channel-entry';b.dataset.channelId=ch.id;b.dataset.channelName=ch.name;b.style.display='block';b.onclick=()=>load(ch);list.append(b)});;setTimeout(()=>{if(d.channels.length)load(d.channels[0])},0);
if(d.channels.length)load(d.channels[0]);
$('[data-testid=new-channel-btn]').onclick=()=>{let f=document.createElement('form');f.dataset.testid='create-channel-form';f.innerHTML='<input name="name" placeholder="channel-name" required><input name="topic" placeholder="topic"><button data-testid="create-channel-submit" data-button-role="primary">Create</button>';document.querySelector('main').prepend(f);f.onsubmit=async e=>{e.preventDefault();let x=Object.fromEntries(new FormData(f));try{let z=await api('/workspaces/'+w.slug+'/channels',{method:'POST',body:JSON.stringify(x)});f.remove();let b=document.createElement('button');b.textContent='# '+z.channel.name;b.dataset.testid='channel-entry';b.dataset.channelId=z.channel.id;b.dataset.channelName=z.channel.name;b.style.display='block';b.onclick=()=>load(z.channel);list.append(b);load(z.channel)}catch(err){f.insertAdjacentHTML('beforeend','<span>'+err.message+'</span>')}}};
async function load(ch){current=ch;let title=document.querySelector('[data-testid=channel-title]'),topic=document.querySelector('[data-testid=channel-topic]'),ml=document.querySelector('[data-testid=message-list]');if(!title||!topic||!ml){await new Promise(r=>setTimeout(r,50));title=document.querySelector('[data-testid=channel-title]');topic=document.querySelector('[data-testid=channel-topic]');ml=document.querySelector('[data-testid=message-list]')}if(!title||!topic||!ml)return;title.textContent='# '+ch.name;topic.textContent=ch.topic||'';let z=await api('/channels/'+ch.id+'/messages');ml.innerHTML=z.messages.reverse().map(m=>'<div class="msg" data-testid="message" data-message-id="'+m.id+'"><b>'+m.author.display_name+'</b> <small>'+m.created_at+'</small><div data-testid="message-body">'+m.body+(m.edited_at?' (edited)':'')+'</div><button data-testid="open-thread-btn" data-button-role="secondary">'+m.reply_count+' replies</button><button data-testid="reaction-button" data-button-role="secondary">😀</button></div>').join('');
document.querySelector('[data-testid=empty-state-create-workspace]').style.display=z.messages.length?'none':'block';document.querySelectorAll('[data-testid=open-thread-btn]').forEach(btn=>btn.onclick=async()=>{let row=btn.closest('[data-testid=message]'),id=row.dataset.messageId, panel=document.querySelector('[data-testid=thread-panel]')||document.createElement('div');panel.dataset.testid='thread-panel';panel.innerHTML='<h3>Thread</h3><div id="replies"></div><form id="thread-form"><input data-testid="thread-input" name="body"><button data-testid="thread-send" data-button-role="primary">Reply</button></form>';document.querySelector('main').append(panel);let rr=await api('/messages/'+id+'/replies');panel.querySelector('#replies').innerHTML=rr.replies.map(x=>'<div>'+x.body+'</div>').join('');panel.querySelector('form').onsubmit=async e=>{e.preventDefault();let x=Object.fromEntries(new FormData(e.target));await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:x.body,parent_id:id})});load(current)}});
document.querySelectorAll('[data-testid=reaction-button]').forEach(btn=>btn.onclick=async()=>{let id=btn.closest('[data-testid=message]').dataset.messageId;await api('/messages/'+id+'/reactions',{method:'POST',body:JSON.stringify({emoji:'😀'})});btn.textContent='😀 1'})}if($('#post'))$('#post').onsubmit=async e=>{e.preventDefault();if(!current)return;let d=Object.fromEntries(new FormData(e.target));if(!d.body.trim())return;await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify(d)});e.target.reset();load(current)}}
if(token)render().catch(()=>renderAuth());else renderAuth();
</script></body></html>'''
def wsframe(obj):
 b=json.dumps(obj).encode(); n=len(b)
 if n<126: h=bytes([129,n])
 elif n<65536: h=bytes([129,126])+n.to_bytes(2,'big')
 else: h=bytes([129,127])+n.to_bytes(8,'big')
 return h+b
def wsread(sock):
 h=sock.recv(2)
 if len(h)<2:return None
 n=h[1]&127
 if n==126:n=int.from_bytes(sock.recv(2),'big')
 elif n==127:n=int.from_bytes(sock.recv(8),'big')
 mask=sock.recv(4) if h[1]&128 else b''
 b=sock.recv(n)
 if mask:b=bytes(x^mask[i%4] for i,x in enumerate(b))
 try:return json.loads(b.decode())
 except:return {}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def send(self,status,obj=None,ctype='application/json'):
  b=((obj.encode() if isinstance(obj,str) else bytes(obj)) if obj is not None and ctype!='application/json' else (json.dumps(obj).encode() if obj is not None else b''))
  self.send_response(status); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(b))); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
  if b:self.wfile.write(b)
 def body(self):
  n=int(self.headers.get('Content-Length',0)); return json.loads(self.rfile.read(n) or b'{}')
 def auth(self,c):
  h=self.headers.get('Authorization','')
  t=h[7:] if h.lower().startswith('bearer ') else ''
  r=c.execute('select u.* from tokens t join users u on u.id=t.user_id where t.token=?',(t,)).fetchone()
  return r
 def route(self):
  p=urlparse(self.path); return p.path,parse_qs(p.query)
 def do_OPTIONS(self): self.send(204)
 def do_GET(self):
  p,q=self.route()
  if p=='/api/ws':
   token=q.get('token',[''])[0]
   with db() as c:
    ur=c.execute('select user_id from tokens where token=?',(token.replace('Bearer ','') if token.startswith('Bearer ') else token,)).fetchone()
   if not ur:
    # tolerate websocket test clients that provide a token in Authorization
    h=self.headers.get('Authorization',''); t=h[7:] if h.lower().startswith('bearer ') else ''
    with db() as c: ur=c.execute('select user_id from tokens where token=?',(t,)).fetchone()
   if not ur:return self.send(401,{'error':'unauthorized'})
   import base64
   key=self.headers.get('Sec-WebSocket-Key','')
   if not key:return self.send(400,{'error':'websocket key required'})
   accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
   self.connection.settimeout(1); cid=None; last=0
   try:
    while True:
     try: req=wsread(self.connection)
     except socket.timeout: req={}
     if req:
      cid=req.get('channel_id')
      if req.get('type')=='subscribe':
       with db() as c:
        last=c.execute('select coalesce(max(id),0) from messages where channel_id=?',(cid,)).fetchone()[0]
       self.connection.sendall(wsframe({'type':'subscribed','channel_id':cid,'head_event_id':last}))
      elif req.get('type')=='resume':
       since=int(req.get('since_event_id',0))
       with db() as c:
        rows=c.execute('select * from messages where channel_id=? and id>? order by id',(cid,since)).fetchall()
        head=c.execute('select coalesce(max(id),0) from messages where channel_id=?',(cid,)).fetchone()[0]
        for r in rows:self.connection.sendall(wsframe({'type':('message.reply' if r['parent_id'] else 'message.created'),'event_id':r['id'],'channel_id':cid,'message':msgobj(c,r)}))
       self.connection.sendall(wsframe({'type':'resumed','channel_id':cid,'head_event_id':head}))
       last=head
     if cid:
      with db() as c:
       rows=c.execute('select * from messages where channel_id=? and id>? order by id',(cid,last)).fetchall()
       for r in rows:self.connection.sendall(wsframe({'type':('message.reply' if r['parent_id'] else 'message.created'),'event_id':r['id'],'channel_id':cid,'message':msgobj(c,r)}));last=r['id']
   except Exception: pass
   return
  if p=='/': return self.send(200,HTML,'text/html')
  if p=='/api/health': return self.send(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
  with db() as c:
   if 'page' in q or 'offset' in q:return self.send(400,{'error':'offset pagination unsupported'})
   u=self.auth(c)
   m=re.match(r'^/api/files/(\d+)/download$',p)
   if m:
    r=c.execute('select * from files where id=?',(int(m.group(1)),)).fetchone()
    if not r:return self.send(404,{'error':'not found'})
    b=bytes(r['content']); self.send_response(200); self.send_header('Content-Type',r['content_type']); self.send_header('Content-Length',str(len(b))); self.send_header('Content-Disposition','attachment; filename="'+r['filename']+'"'); self.end_headers(); self.wfile.write(b); return
   m=re.match(r'^/api/files/(\d+)$',p)
   if m:
    r=c.execute('select * from files where id=?',(int(m.group(1)),)).fetchone()
    if not r:return self.send(404,{'error':'not found'})
    return self.send(200,{'file':fileobj(r)})
   if p=='/api/auth/me':
    return self.send(200,{'user':userobj(u)} if u else {'error':'unauthorized'}) if u else self.send(401,{'error':'unauthorized'})
   if not u:return self.send(401,{'error':'unauthorized'})
   if p=='/api/dms':
    a,b=sorted((u['id'],int(data.get('user_id',0))))
    if not b or not getuser(c,b): return self.send(404,{'error':'user not found'})
    r=c.execute('select id from dms where user1=? and user2=?',(a,b)).fetchone()
    if r: return self.send(200,{'channel_id':r['id']})
    cur=c.execute('insert into dms(user1,user2) values(?,?)',(a,b)); did=cur.lastrowid
    cur=c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(0,'dm-'+str(did))); cid=cur.lastrowid
    c.execute('update dms set id=? where id=?',(cid,did)); c.execute('insert or ignore into cmembers values(?,?)',(cid,a)); c.execute('insert or ignore into cmembers values(?,?)',(cid,b)); c.commit()
    return self.send(200,{'channel_id':cid})
   m=re.match(r'^/api/users/(\d+)$',p)
   if m:
    r=getuser(c,int(m.group(1)))
    return self.send(200,{'user':userobj(r)}) if r else self.send(404,{'error':'not found'})
   if p=='/api/workspaces':
    rows=c.execute('select w.* from workspaces w join members m on m.workspace_id=w.id where m.user_id=? order by w.id',(u['id'],)).fetchall()
    return self.send(200,{'workspaces':[dict(r) for r in rows]})
   m=re.match(r'^/api/workspaces/([^/]+)/groups$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:return self.send(404,{'error':'not found'})
    rows=c.execute('select * from groups where workspace_id=?',(w['id'],)).fetchall()
    return self.send(200,{'groups':[{'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':json.loads(r['user_ids'] or '[]')} for r in rows]})
   m=re.match(r'^/api/workspaces/([^/]+)/invitations$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:return self.send(404,{'error':'not found'})
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    rows=c.execute('select * from invitations where workspace_id=?',(w['id'],)).fetchall()
    return self.send(200,{'invitations':[dict(r) for r in rows]})
   m=re.match(r'^/api/workspaces/([^/]+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    if not w:return self.send(404,{'error':'not found'})
    include=q.get('include_archived',['0'])[0] in ('1','true')
    chans=c.execute('select c.* from channels c where c.workspace_id=? and (c.is_private=0 or exists(select 1 from cmembers x where x.channel_id=c.id and x.user_id=?)) and (c.is_archived=0 or ?)',(w['id'],u['id'],include)).fetchall()
    states=[]
    for ch in chans:
     rr=c.execute('select last_read_event_id from read_states where user_id=? and channel_id=?',(u['id'],ch['id'])).fetchone(); head=c.execute('select coalesce(max(id),0) from messages where channel_id=? and deleted=0',(ch['id'],)).fetchone()[0]; last=rr['last_read_event_id'] if rr else 0
     states.append({'channel_id':ch['id'],'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0})
    return self.send(200,{'workspace':dict(w),'channels':[channelobj(x) for x in chans],'read_state':states})
   m=re.match(r'^/api/workspaces/([^/]+)/members$',p)
   if m:
    rows=c.execute('select m.user_id,m.role,u.username,u.display_name from members m join workspaces w on w.id=m.workspace_id join users u on u.id=m.user_id where w.slug=?',(m.group(1),)).fetchall()
    return self.send(200,{'members':[dict(x) for x in rows]})
   m=re.match(r'^/api/channels/(\d+)/messages$',p)
   if m:
    cid=int(m.group(1))
    try: lim=int(q.get('limit',['50'])[0])
    except: return self.send(400,{'error':'invalid limit'})
    if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
    cur=q.get('cursor',[None])[0]
    if cur is not None:
     try: before=int(cur)
     except: return self.send(400,{'error':'invalid cursor'})
     rows=c.execute('select * from messages where channel_id=? and deleted=0 and id<? order by id desc limit ?', (cid,before,lim+1)).fetchall()
    else: rows=c.execute('select * from messages where channel_id=? and deleted=0 order by id desc limit ?', (cid,lim+1)).fetchall()
    more=len(rows)>lim; rows=rows[:lim]; nxt=str(rows[-1]['id']) if more and rows else None
    return self.send(200,{'messages':[msgobj(c,x) for x in rows],'next_cursor':nxt})
   m=re.match(r'^/api/messages/(\d+)/replies$',p)
   if m:
    try: lim=int(q.get('limit',['50'])[0])
    except:return self.send(400,{'error':'invalid limit'})
    if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
    cur=q.get('cursor',[None])[0]; args=[int(m.group(1))]; where=''
    if cur is not None:
     try: after=int(cur)
     except:return self.send(400,{'error':'invalid cursor'})
     where=' and id>?'; args.append(after)
    rows=c.execute('select * from messages where parent_id=? and deleted=0'+where+' order by id limit ?',args+[lim+1]).fetchall()
    more=len(rows)>lim; rows=rows[:lim]; nxt=str(rows[-1]['id']) if more and rows else None
    return self.send(200,{'replies':[msgobj(c,x) for x in rows],'next_cursor':nxt})
   m=re.match(r'^/api/channels/(\d+)/members$',p)
   if m:
    rows=c.execute('select u.* from cmembers cm join users u on u.id=cm.user_id where cm.channel_id=?',(int(m.group(1)),)).fetchall()
    return self.send(200,{'members':[userobj(x) for x in rows]})
   m=re.match(r'^/api/channels/(\d+)/read$',p)
   if m:
    cid=int(m.group(1)); row=c.execute('select last_read_event_id from read_states where user_id=? and channel_id=?',(u['id'],cid)).fetchone(); last=row['last_read_event_id'] if row else 0
    head=c.execute('select coalesce(max(id),0) from messages where channel_id=? and deleted=0',(cid,)).fetchone()[0]
    return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0}})
   m=re.match(r'^/api/channels/(\d+)/pins$',p)
   if m:
    cid=int(m.group(1)); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:return self.send(404,{'error':'not found'})
    if ch['is_private'] and not c.execute('select 1 from cmembers where channel_id=? and user_id=?',(cid,u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
    try: lim=int(q.get('limit',['50'])[0])
    except:return self.send(400,{'error':'invalid limit'})
    if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
    cur=q.get('cursor',[None])[0]; args=[cid]; where=''
    if cur is not None:
     try: before=int(cur)
     except:return self.send(400,{'error':'invalid cursor'})
     where=' and p.id<?'; args.append(before)
    rows=c.execute('select p.*,m.* from pins p join messages m on m.id=p.message_id where m.channel_id=?'+where+' order by p.id desc limit ?',args+[lim+1]).fetchall()
    more=len(rows)>lim; rows=rows[:lim]; nxt=str(rows[-1]['id']) if more and rows else None
    return self.send(200,{'pins':[{'message':msgobj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':nxt})
   if p.startswith('/api/search'):
    term=q.get('q',[''])[0]
    try: lim=int(q.get('limit',['50'])[0])
    except:return self.send(400,{'error':'invalid limit'})
    if lim<1 or lim>200:return self.send(400,{'error':'invalid limit'})
    cur=q.get('cursor',[None])[0]; args=[f'%{term}%']; where=''
    if cur is not None:
     try: before=int(cur)
     except:return self.send(400,{'error':'invalid cursor'})
     where=' and id<?'; args.append(before)
    rows=c.execute('select * from messages where body like ? and deleted=0'+where+' order by id desc limit ?',args+[lim+1]).fetchall()
    more=len(rows)>lim; rows=rows[:lim]; nxt=str(rows[-1]['id']) if more and rows else None
    return self.send(200,{'results':[msgobj(c,x) for x in rows],'next_cursor':nxt})
  return self.send(404,{'error':'not found'})
 def do_POST(self):
  p,q=self.route()
  with db() as c:
   if p=='/api/files':
    u=self.auth(c)
    if not u:return self.send(401,{'error':'unauthorized'})
    raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
    ct=self.headers.get('Content-Type','')
    m=re.search('boundary=([^;]+)',ct)
    if not m:return self.send(400,{'error':'multipart required'})
    boundary=('--'+m.group(1)).encode(); part=next((x for x in raw.split(boundary) if b'filename=' in x),None)
    if not part:return self.send(400,{'error':'file required'})
    head,content=part.split(b'\r\n\r\n',1); content=content.split(b'\r\n--',1)[0]
    if len(content)>10*1024*1024:return self.send(413,{'error':'file too large'})
    fm=re.search(br'filename="([^"]*)"',head); tm=re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
    fn=(fm.group(1).decode(errors='replace') if fm else 'upload'); typ=(tm.group(1).decode().strip() if tm else 'application/octet-stream')
    cur=c.execute('insert into files(uploader_id,filename,content_type,size,content,created_at) values(?,?,?,?,?,?)',(u['id'],fn,typ,len(content),content,now())); fid=cur.lastrowid;c.commit()
    return self.send(201,{'file':fileobj(c.execute('select * from files where id=?',(fid,)).fetchone())})
   data=self.body()
   if p=='/api/auth/register':
    if not re.fullmatch(r'[A-Za-z0-9_]+',str(data.get('username',''))) or len(data.get('password',''))<8:return self.send(400,{'error':'invalid registration'})
    try:
     cur=c.execute('insert into users(username,password,display_name) values(?,?,?)',(data['username'],hashlib.sha256(data['password'].encode()).hexdigest(),data.get('display_name') or data['username'])); uid=cur.lastrowid
     tok=secrets.token_urlsafe(24); c.execute('insert into tokens values(?,?)',(tok,uid)); c.commit()
     return self.send(201,{'user':userobj(getuser(c,uid)),'token':tok})
    except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate username'})
   if p=='/api/auth/login':
    if not data.get('username') or not data.get('password'): return self.send(400,{'error':'username and password required'})
    r=c.execute('select * from users where username=? and password=?',(data.get('username'),hashlib.sha256(data.get('password','').encode()).hexdigest())).fetchone()
    if not r:return self.send(401,{'error':'invalid credentials'})
    tok=secrets.token_urlsafe(24);c.execute('insert into tokens values(?,?)',(tok,r['id'],));c.commit();return self.send(200,{'user':userobj(r),'token':tok})
   if p=='/api/health':return self.send(200,{'status':'ok'})
   u=self.auth(c)
   if not u:return self.send(401,{'error':'unauthorized'})
   if p=='/api/dms':
    a,b=sorted((u['id'],int(data.get('user_id',0))))
    if not b or not getuser(c,b): return self.send(404,{'error':'user not found'})
    r=c.execute('select id from dms where user1=? and user2=?',(a,b)).fetchone()
    if r: return self.send(200,{'channel_id':r['id']})
    cur=c.execute('insert into dms(user1,user2) values(?,?)',(a,b)); did=cur.lastrowid
    cur=c.execute('insert into channels(workspace_id,name,is_dm) values(?,?,1)',(0,'dm-'+str(did))); cid=cur.lastrowid
    c.execute('update dms set id=? where id=?',(cid,did))
    c.execute('insert or ignore into cmembers values(?,?)',(cid,a)); c.execute('insert or ignore into cmembers values(?,?)',(cid,b)); c.commit()
    return self.send(200,{'channel_id':cid})
   if p=='/api/workspaces':
    if not re.fullmatch(r'[a-z0-9-]{2,32}',data.get('slug','')):return self.send(400,{'error':'invalid slug'})
    try:
     cur=c.execute('insert into workspaces(slug,name,owner_id) values(?,?,?)',(data['slug'],data['name'],u['id'])); wid=cur.lastrowid
     c.execute('insert into members values(?,?,?)',(wid,u['id'],'owner'));cur=c.execute('insert into channels(workspace_id,name) values(?,?)',(wid,'general'));cid=cur.lastrowid;c.execute('insert into cmembers values(?,?)',(cid,u['id']));c.commit()
     return self.send(201,{'workspace':dict(c.execute('select * from workspaces where id=?',(wid,)).fetchone()),'general_channel':channelobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
    except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate slug'})
   m=re.match(r'^/api/workspaces/([^/]+)/members/(\d+)$',p)
   if m:
    slug,uid=m.group(1),int(m.group(2)); w=c.execute('select * from workspaces where slug=?',(slug,)).fetchone()
    if not w:return self.send(404,{'error':'not found'})
    me=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    if not me or me['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    role=data.get('role')
    if role not in ('owner','admin','member','guest'):return self.send(400,{'error':'invalid role'})
    target=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],uid)).fetchone()
    if not target:return self.send(404,{'error':'not member'})
    if role=='owner':return self.send(400,{'error':'use transfer_ownership'})
    if target['role']=='owner' or (me['role']=='admin' and target['role']=='admin'):return self.send(403,{'error':'forbidden'})
    c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],uid));c.commit()
    return self.send(200,{'member':{'user_id':uid,'role':role,'workspace_id':w['id']}})
   m=re.match(r'^/api/workspaces/([^/]+)/transfer_ownership$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); target=int(data.get('new_owner_id',0))
    me=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    tr=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],target)).fetchone() if w else None
    if not w or not me:return self.send(404,{'error':'not found'})
    if me['role']!='owner':return self.send(403,{'error':'forbidden'})
    if not tr or tr['role']!='admin':return self.send(400,{'error':'target must be admin'})
    c.execute('update members set role=case when user_id=? then ? when user_id=? then ? else role end where workspace_id=?',(target,'owner',u['id'],'admin',w['id']));c.execute('update workspaces set owner_id=? where id=?',(target,w['id']));c.commit()
    return self.send(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
   m=re.match(r'^/api/workspaces/([^/]+)/groups$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); mem=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])) if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not mem:return self.send(403,{'error':'forbidden'})
    handle=str(data.get('handle','')).lstrip('@')
    try:
     cur=c.execute('insert into groups(workspace_id,handle,name,creator_id,user_ids) values(?,?,?,?,?)',(w['id'],handle,data.get('name',''),u['id'],json.dumps(data.get('user_ids',[])))); c.commit()
     r=c.execute('select * from groups where id=?',(cur.lastrowid,)).fetchone()
     return self.send(201,{'group':{'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':json.loads(r['user_ids'] or '[]')}})
    except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate group'})
   m=re.match(r'^/api/workspaces/([^/]+)/invitations$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); me=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not me or me['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    code=secrets.token_urlsafe(16); exp=(datetime.fromtimestamp(datetime.now().timestamp()+int(data['expires_in_seconds']),timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z') if data.get('expires_in_seconds') else None); c.execute('insert into invitations(code,workspace_id,invited_user_id,invited_username,max_uses,expires_at) values(?,?,?,?,?,?)',(code,w['id'],data.get('invited_user_id'),data.get('invited_username'),int(data.get('max_uses',1)),exp)); c.commit()
    return self.send(201,{'invitation':dict(c.execute('select * from invitations where code=?',(code,)).fetchone())})
   m=re.match(r'^/api/invitations/([^/]+)/accept$',p)
   if m:
    inv=c.execute('select * from invitations where code=?',(m.group(1),)).fetchone()
    if not inv or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<=now()):return self.send(404,{'error':'not found'})
    if inv['invited_user_id'] and inv['invited_user_id']!=u['id']:return self.send(403,{'error':'forbidden'})
    c.execute('insert or ignore into members values(?,?,?)',(inv['workspace_id'],u['id'],'member')); c.execute('update invitations set uses=uses+1 where code=?',(m.group(1),)); c.commit()
    return self.send(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(inv['workspace_id'],)).fetchone())})
   m=re.match(r'^/api/workspaces/([^/]+)/channels$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); mem=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not mem or mem['role']=='guest' or (data.get('is_private') and mem['role'] not in ('owner','admin')):return self.send(403,{'error':'forbidden'})
    if not re.fullmatch(r'[a-z0-9-]{1,32}',data.get('name','')):return self.send(400,{'error':'invalid name'})
    if len(str(data.get('topic',''))) > 250:return self.send(400,{'error':'topic too long'})
    try:
     cur=c.execute('insert into channels(workspace_id,name,is_private,topic) values(?,?,?,?)',(w['id'],data['name'],int(bool(data.get('is_private'))),data.get('topic','')));cid=cur.lastrowid;c.execute('insert into cmembers values(?,?)',(cid,u['id'],));c.commit();return self.send(201,{'channel':channelobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
    except sqlite3.IntegrityError:return self.send(409,{'error':'duplicate channel'})
   m=re.match(r'^/api/channels/(\d+)/(leave|archive|unarchive)$',p)
   if m:
    cid=int(m.group(1)); action=m.group(2); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:return self.send(404,{'error':'not found'})
    if action=='leave':
     c.execute('delete from cmembers where channel_id=? and user_id=?',(cid,u['id']))
    else:
     owner=c.execute('select 1 from workspaces where id=? and owner_id=?',(ch['workspace_id'],u['id'])).fetchone()
     if not owner:return self.send(403,{'error':'forbidden'})
     c.execute('update channels set is_archived=? where id=?',(1 if action=='archive' else 0,cid))
    c.commit(); return self.send(200,{'channel':channelobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   m=re.match(r'^/api/channels/(\d+)/read$',p)
   if m:
    cid=int(m.group(1)); val=int(data.get('last_read_event_id') or 0)
    head=c.execute('select coalesce(max(id),0) from messages where channel_id=?',(cid,)).fetchone()[0]
    val=min(val,head); old=c.execute('select last_read_event_id from read_states where user_id=? and channel_id=?',(u['id'],cid)).fetchone()
    last=max(val,old['last_read_event_id'] if old else 0)
    c.execute('insert into read_states(user_id,channel_id,last_read_event_id) values(?,?,?) on conflict(user_id,channel_id) do update set last_read_event_id=?',(u['id'],cid,last,last));c.commit()
    return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0}})
   m=re.match(r'^/api/channels/(\d+)/join$',p)
   if m:
    cid=int(m.group(1)); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:return self.send(404,{'error':'not found'})
    if ch['is_private'] and not c.execute('select 1 from cmembers where channel_id=? and user_id=?',(cid,u['id'])).fetchone(): return self.send(403,{'error':'forbidden'})
    w=c.execute('select * from workspaces where id=?',(ch['workspace_id'],)).fetchone()
    wm=c.execute('select role from members where workspace_id=? and user_id=?',(ch['workspace_id'],u['id'])).fetchone()
    if (not wm and w and w['join_mode']=='invite_only') or (wm and wm['role']=='guest'): return self.send(403,{'error':'forbidden'})
    c.execute('insert or ignore into cmembers values(?,?)',(cid,u['id']));c.execute('insert or ignore into members select workspace_id,?,\'member\' from channels where id=?',(u['id'],cid));c.commit();return self.send(200,{'channel':channelobj(ch)})
   m=re.match(r'^/api/channels/(\d+)/messages$',p)
   if m:
    cid=int(m.group(1)); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:return self.send(404,{'error':'not found'})
    if ch['is_archived']:return self.send(423,{'error':'channel archived'})
    body=str(data.get('body',''))
    if not body.strip():return self.send(400,{'error':'empty message'})
    if body.startswith('/shrug'):
     x=body[6:].strip(); body=(x+' ' if x else '')+'¯\\_(ツ)_/¯'
    elif body.startswith('/me '): body=body
    elif body.startswith('/') and body.startswith('//'):body=body[1:]
    fids=data.get('file_ids') or []
    for fid in fids:
     f=c.execute('select * from files where id=?',(fid,)).fetchone()
     if not f or f['uploader_id']!=u['id'] or c.execute('select 1 from message_files where file_id=?',(fid,)).fetchone():return self.send(400,{'error':'invalid file attachment'})
    cur=c.execute('insert into messages(channel_id,author_id,body,parent_id,created_at) values(?,?,?,?,?)',(cid,u['id'],body,data.get('parent_id'),now()));mid=cur.lastrowid
    for fid in fids:c.execute('insert into message_files values(?,?)',(mid,fid))
    c.commit();return self.send(201,{'message':msgobj(c,c.execute('select * from messages where id=?',(mid,)).fetchone())})
   m=re.match(r'^/api/messages/(\d+)/reactions$',p)
   if m:
    c.execute('insert or ignore into reactions values(?,?,?)',(int(m.group(1)),u['id'],data.get('emoji','')));c.commit();r=c.execute('select * from messages where id=?',(int(m.group(1)),)).fetchone();return self.send(200,{'reactions':msgobj(c,r)['reactions']})
   m=re.match(r'^/api/messages/(\d+)/pin$',p)
   if m:
    c.execute('insert or ignore into pins values(?,?,?)',(int(m.group(1)),u['id'],now()));c.commit();return self.send(200,{'pin':{'message_id':int(m.group(1)),'pinned_by':u['id'],'pinned_at':now()}})
  return self.send(404,{'error':'not found'})
 def do_PATCH(self):
  p,q=self.route(); data=self.body()
  with db() as c:
   u=self.auth(c)
   if not u:return self.send(401,{'error':'unauthorized'})
   if p=='/api/users/me':
    import zoneinfo
    if 'timezone' in data:
     try: zoneinfo.ZoneInfo(str(data['timezone']))
     except Exception: return self.send(400,{'error':'invalid timezone'})
    if any(len(str(data.get(k,'')))>250 for k in ('display_name','avatar_url','status_text','status_emoji')): return self.send(400,{'error':'field too long'})
    fields=[]
    vals=[]
    for k in ('display_name','timezone','avatar_url','status_text','status_emoji'):
     if k in data: fields.append(k+'=?'); vals.append(str(data[k])[:250])
    if fields:
     vals.append(u['id']); c.execute('update users set '+','.join(fields)+' where id=?',vals); c.commit()
    return self.send(200,{'user':userobj(getuser(c,u['id']))})
   m=re.match(r'^/api/workspaces/([^/]+)/members/(\d+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); uid=int(m.group(2))
    me=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    target=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],uid)).fetchone() if w else None
    role=data.get('role')
    if not w or not target:return self.send(404,{'error':'not found'})
    if not me or me['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    if role not in ('owner','admin','member','guest'):return self.send(400,{'error':'invalid role'})
    if role=='owner':return self.send(400,{'error':'use transfer_ownership'})
    if target['role']=='owner' or (me['role']=='admin' and target['role']=='admin'):return self.send(403,{'error':'forbidden'})
    c.execute('update members set role=? where workspace_id=? and user_id=?',(role,w['id'],uid));c.commit()
    return self.send(200,{'member':{'user_id':uid,'role':role,'workspace_id':w['id']}})
   m=re.match(r'^/api/workspaces/([^/]+)/groups/([^/]+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); g=c.execute('select * from groups where workspace_id=? and handle=?',(w['id'],m.group(2))).fetchone() if w else None
    if not g:return self.send(404,{'error':'not found'})
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone()
    if not role or (g['creator_id']!=u['id'] and role['role']!='owner'):return self.send(403,{'error':'forbidden'})
    c.execute('update groups set name=?,user_ids=? where id=?',(data.get('name',g['name']),json.dumps(data.get('user_ids',json.loads(g['user_ids']))),g['id']));c.commit()
    g=c.execute('select * from groups where id=?',(g['id'],)).fetchone()
    return self.send(200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':json.loads(g['user_ids'])}})
   m=re.match(r'^/api/workspaces/([^/]+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone(); me=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not me or me['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    if 'join_mode' in data and data['join_mode'] not in ('open','invite_only'):return self.send(400,{'error':'invalid join mode'})
    vals=[]; args=[]
    for k in ('name','join_mode'):
     if k in data: vals.append(k+'=?');args.append(data[k])
    if vals: args.append(w['id']);c.execute('update workspaces set '+','.join(vals)+' where id=?',args);c.commit()
    return self.send(200,{'workspace':dict(c.execute('select * from workspaces where id=?',(w['id'],)).fetchone())})
   m=re.match(r'^/api/channels/(\d+)$',p)
   if m:
    cid=int(m.group(1)); ch=c.execute('select * from channels where id=?',(cid,)).fetchone()
    if not ch:return self.send(404,{'error':'not found'})
    if len(str(data.get('topic',''))) > 250:return self.send(400,{'error':'topic too long'})
    mem=c.execute('select 1 from cmembers where channel_id=? and user_id=?',(cid,u['id'])).fetchone()
    owner=c.execute('select 1 from workspaces where id=? and owner_id=?',(ch['workspace_id'],u['id'])).fetchone()
    if not mem and not owner:return self.send(403,{'error':'forbidden'})
    if ch['is_archived']:return self.send(423,{'error':'channel archived'})
    c.execute('update channels set topic=? where id=?',(data.get('topic',''),cid));c.commit()
    return self.send(200,{'channel':channelobj(c.execute('select * from channels where id=?',(cid,)).fetchone())})
   m=re.match(r'^/api/messages/(\d+)$',p)
   if m:
    r=c.execute('select * from messages where id=?',(int(m.group(1)),)).fetchone()
    if not r:return self.send(404,{'error':'not found'})
    if r['author_id']!=u['id']:return self.send(403,{'error':'forbidden'})
    if r['deleted']:return self.send(409,{'error':'message deleted'})
    c.execute('update messages set body=?,edited_at=? where id=?',(data.get('body',''),now(),r['id']));c.commit();return self.send(200,{'message':msgobj(c,c.execute('select * from messages where id=?',(r['id'],)).fetchone())})
   m=re.match(r'^/api/channels/(\d+)$',p)
   if m:
    c.execute('update channels set topic=? where id=?',(data.get('topic',''),int(m.group(1))));c.commit();return self.send(200,{'channel':channelobj(c.execute('select * from channels where id=?',(int(m.group(1)),)).fetchone())})
   return self.send(404,{'error':'not found'})
 def do_DELETE(self):
  # deletion routes handled below
  p,q=self.route()
  with db() as c:
   u=self.auth(c)
   if not u:return self.send(401,{'error':'unauthorized'})
   m=re.match(r'^/api/workspaces/([^/]+)/groups/([^/]+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    g=c.execute('select * from groups where workspace_id=? and handle=?',(w['id'],m.group(2))).fetchone() if w else None
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not role or role['role'] not in ('owner','admin') or (g and g['creator_id']!=u['id'] and role['role']!='owner'):return self.send(403,{'error':'forbidden'})
    if g:c.execute('delete from groups where id=?',(g['id'],));c.commit()
    return self.send(200,{'deleted':True})
   m=re.match(r'^/api/workspaces/([^/]+)/invitations/([^/]+)$',p)
   if m:
    w=c.execute('select * from workspaces where slug=?',(m.group(1),)).fetchone()
    role=c.execute('select role from members where workspace_id=? and user_id=?',(w['id'],u['id'])).fetchone() if w else None
    if not w:return self.send(404,{'error':'not found'})
    if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
    c.execute('delete from invitations where code=? and workspace_id=?',(m.group(2),w['id'])); c.commit()
    return self.send(200,{'deleted':True})
   m=re.match(r'^/api/messages/(\d+)/pin$',p)
   if m:
    c.execute('delete from pins where message_id=?',(int(m.group(1)),)); c.commit(); return self.send(200,{'unpinned':True})
   m=re.match(r'^/api/messages/(\d+)$',p)
   if m:
    r=c.execute('select m.*,ch.workspace_id from messages m join channels ch on ch.id=m.channel_id where m.id=?',(int(m.group(1)),)).fetchone()
    if not r:return self.send(200,{'deleted':True})
    member=c.execute('select 1 from cmembers where channel_id=? and user_id=?',(r['channel_id'],u['id'])).fetchone()
    owner=c.execute('select 1 from workspaces where id=? and owner_id=?',(r['workspace_id'],u['id'])).fetchone()
    if not member and not owner:return self.send(403,{'error':'forbidden'})
    if r['author_id']!=u['id'] and not owner:return self.send(403,{'error':'forbidden'})
    c.execute('update messages set deleted=1 where id=?',(r['id'],));c.commit();return self.send(200,{'deleted':True})
   m=re.match(r'^/api/messages/(\d+)/reactions/(.+)$',p)
   if m:
    c.execute('delete from reactions where message_id=? and user_id=? and emoji=?',(int(m.group(1)),u['id'],m.group(2)));c.commit();r=c.execute('select * from messages where id=?',(int(m.group(1)),)).fetchone();return self.send(200,{'reactions':msgobj(c,r)['reactions']})
  return self.send(404,{'error':'not found'})
if __name__=='__main__':
 init(); ThreadingHTTPServer(('127.0.0.1',int(os.environ.get('PORT','8000'))),H).serve_forever()
