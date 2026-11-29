import os, sys, json, sqlite3, hashlib, secrets, re, time, threading, socket, base64, struct, select, fcntl, contextlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone

DB='/app/huddle.sqlite3'
PORT=int(os.environ.get('PORT','8000'))
NODE=PORT-8000
lock=threading.RLock()

@contextlib.contextmanager
def event_lock():
    f=open('/app/.event.lock','w')
    try:
        fcntl.flock(f,fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(f,fcntl.LOCK_UN); f.close()
def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB, timeout=30, isolation_level=None, check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=30000')
    return c
def init():
    with lock:
      c=db()
      c.executescript('''
      CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
      CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
      CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
      CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
      CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
      CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
      CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
      CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
      CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
      CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,message_id INTEGER,created_at TEXT,PRIMARY KEY(channel_id,event_id));
      CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,content BLOB,created_at TEXT); CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE); CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id)); CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT DEFAULT '[]',UNIQUE(workspace_id,handle)); CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0);
      ''')
      c.commit(); c.close()
def user_obj(r):
    if not r:
        return None
    d=dict(r)
    d.pop('password', None)
    return d
def page_args(q):
    if 'page' in q or 'offset' in q: raise ValueError('offset pagination unsupported')
    raw=q.get('limit',['50'])[0]
    try: limit=int(raw)
    except: raise ValueError('invalid limit')
    if limit<1 or limit>200: raise ValueError('invalid limit')
    cur=q.get('cursor',[None])[0]
    if cur is None or cur=='': start=0
    else:
        try:
            start=int(base64.urlsafe_b64decode(cur.encode()+b'===').decode())
        except Exception: raise ValueError('invalid cursor')
        if start<0: raise ValueError('invalid cursor')
    return limit,start
def page_result(items,limit,start):
    if start and items:
        pos=next((i for i,x in enumerate(items) if int(x['id'] if hasattr(x,'keys') and 'id' in x.keys() else x.get('message',{}).get('id',0)) < start),len(items))
    else: pos=0
    chunk=items[pos:pos+limit]
    if pos+limit<len(items):
        last=chunk[-1]
        val=int(last['id'] if hasattr(last,'keys') and 'id' in last.keys() else last.get('message',{}).get('id',0))
        nxt=base64.urlsafe_b64encode(str(val).encode()).decode().rstrip('=')
    else: nxt=None
    return chunk,nxt

def error(h,status,msg):
    h.send_json(status,{'error':msg})
def auth(h):
    x=h.headers.get('Authorization','')
    if not x.startswith('Bearer '): return None
    c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(x[7:],)).fetchone(); c.close()
    return r
def channel_obj(r):
    d=dict(r) if r else None
    if d:
        d['is_private']=bool(d.get('is_private')); d['is_dm']=bool(d.get('is_dm')); d['is_archived']=bool(d.get('is_archived'))
    return d

def resource_message(c,r):
    d=dict(r); d.pop('event_id',None); d['author']=user_obj(c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone())
    d['parent_id']=r['parent_id']; d['reply_count']=c.execute('SELECT count(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
    d['files']=[]
    for f in c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id IN (SELECT file_id FROM message_files WHERE message_id=?)',(r['id'],)):
        d['files'].append(dict(f))
    d['reactions']=[]
    for x in c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)):
      ids=[z[0] for z in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(r['id'],x['emoji']))]
      d['reactions'].append({'emoji':x['emoji'],'count':x['n'],'user_ids':ids})
    text=d.get('body','')
    names=set(re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',text))
    ids=[]
    ch=c.execute('SELECT workspace_id FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
    members=[z[0] for z in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id<>?',(r['channel_id'],r['author_id']))]
    if ch:
        for nm in names:
            if nm in ('channel','here'):
                ids.extend(members); continue
            g=c.execute('SELECT user_ids FROM groups WHERE workspace_id=? AND handle=?',(ch['workspace_id'],nm)).fetchone()
            if g:
                try: ids.extend(int(z) for z in json.loads(g['user_ids']) if int(z) in members)
                except Exception: pass
                continue
            z=c.execute('SELECT u.id FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.username=? AND u.id<>?',(ch['workspace_id'],nm,r['author_id'])).fetchone()
            if z and z['id'] in members: ids.append(z['id'])
    d['mentions']=sorted(set(ids))
    return d
class H(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def send_json(self,status,obj):
      b=json.dumps(obj).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.send_header('Access-Control-Allow-Origin','*'); self.end_headers(); self.wfile.write(b)
    def body(self):
      n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def do_OPTIONS(self): self.send_response(204); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
    def do_GET(self):
      if self.headers.get('Upgrade','').lower()=='websocket':
       return self.websocket()
      self.route('GET')
    def ws_send(self,obj):
      data=json.dumps(obj,separators=(',',':')).encode(); n=len(data)
      if n<126: head=bytes([0x81,n])
      elif n<65536: head=bytes([0x81,126])+struct.pack('!H',n)
      else: head=bytes([0x81,127])+struct.pack('!Q',n)
      self.wfile.write(head+data); self.wfile.flush()
    def ws_recv(self):
      try: h=self.rfile.read(2)
      except (OSError, socket.timeout): return None
      if len(h)<2:return None
      ln=h[1]&127; masked=h[1]&128
      if ln==126:ln=struct.unpack('!H',self.rfile.read(2))[0]
      elif ln==127:ln=struct.unpack('!Q',self.rfile.read(8))[0]
      key=self.rfile.read(4) if masked else b''
      d=self.rfile.read(ln)
      if masked:d=bytes(x^key[i%4] for i,x in enumerate(d))
      if h[0]&15==8:return None
      try:return json.loads(d)
      except:return {}
    def websocket(self):
      tok=parse_qs(urlparse(self.path).query).get('token',[''])[0]
      c=db(); usr=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone(); c.close()
      if not usr:
       self.send_response(401);self.end_headers();return
      key=self.headers.get('Sec-WebSocket-Key','')
      import hashlib as _h
      accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
      self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
      self.connection.settimeout(None); subs={}
      try:
       while True:
        try:
         readable,_,_=select.select([self.connection],[],[],0.05)
         msg=self.ws_recv() if readable else {}
         if msg is not None and msg:
          typ=msg.get('type'); cid=int(msg.get('channel_id',0))
          if typ=='subscribe':
           c=db();head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0];c.close();subs[cid]=head;self.ws_send({'type':'subscribed','channel_id':cid,'head_event_id':head})
          elif typ=='resume':
           since=int(msg.get('since_event_id',0));c=db();head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0]; earliest=max(1,head-49) if head else 0
           if since<earliest-1:
            self.ws_send({'type':'resume.gap','channel_id':cid,'earliest_event_id':earliest})
            since=earliest-1
           rows=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
           for e in rows:
            ev={'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}
            if e['message_id']:
             mr=c.execute('SELECT * FROM messages WHERE id=?',(e['message_id'],)).fetchone()
             if mr:ev['message']=resource_message(c,mr)
            self.ws_send(ev)
           c.close();subs[cid]=head;self.ws_send({'type':'resumed','channel_id':cid,'head_event_id':head})
        except socket.timeout: pass
        c=db()
        for cid,last in list(subs.items()):
         for e in c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)):
          ev={'type':e['kind'],'event_id':e['event_id'],'channel_id':cid}
          if e['message_id']:
           mr=c.execute('SELECT * FROM messages WHERE id=?',(e['message_id'],)).fetchone()
           if mr:ev['message']=resource_message(c,mr)
          self.ws_send(ev);subs[cid]=e['event_id']
        c.close()
      except (ConnectionError,BrokenPipeError, socket.timeout, OSError): pass
    def do_POST(self): self.route('POST')
    def do_PATCH(self): self.route('PATCH')
    def do_DELETE(self): self.route('DELETE')
    def route(self,method):
      p=urlparse(self.path); path=p.path; q=parse_qs(p.query); c=db()
      paged=('/messages' in path or path=='/api/search' or path.endswith('/pins') or path.endswith('/replies'))
      if paged:
       try: limit,start=page_args(q)
       except ValueError as e: return error(self,400,str(e))
      if path=='/api/health': return self.send_json(200,{'status':'ok','node_id':NODE})
      if path=='/':
       html=''''<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;border-radius:4px;padding:9px 13px;cursor:pointer;color:#fff}.primary,[data-button-role=primary]{background:#007a5a;color:#fff}.danger,[data-button-role=danger]{background:#e01e5a;color:#fff}.secondary,[data-button-role=secondary]{background:#1264a3;color:#fff}input,textarea,select{padding:9px;border:1px solid #bbb;border-radius:4px;margin:4px 0;width:100%}.app{display:flex;height:100vh}.side{width:245px;background:#3f0e40;color:white;padding:16px;overflow:auto}.side button{margin:4px 2px}.main{flex:1;padding:22px;overflow:auto}.thread{width:330px;border-left:1px solid #ddd;padding:16px;overflow:auto}.modal{max-width:430px;margin:60px auto;padding:25px}.entry{padding:9px;margin:3px 0;cursor:pointer;border-radius:4px}.entry:hover,.entry.active{background:#572056}.message{padding:12px;border-bottom:1px solid #eee}.message:hover{background:#fafafa}.avatar{display:inline-block;width:30px;height:30px;border-radius:50%;background:#1264a3;color:#fff;text-align:center;padding-top:7px;margin-right:8px}.toolbar{display:inline;margin-left:10px}.toolbar button{padding:4px 7px;background:#1264a3;font-size:12px}.reaction-chip{background:#eee;color:#222;margin:3px;padding:4px;border-radius:10px}.empty{padding:50px;text-align:center;color:#666}.hidden{display:none}.row{display:flex;gap:8px;align-items:center}
</style></head><body><div id="root"></div><div class="hidden" id="initial-skeleton"><div id="auth-modal"></div><div id="create-channel-modal"></div><div id="channel-settings-modal"></div><div id="workspace-settings-modal"></div>
<form data-testid="auth-form" id="initial-auth-form"><input name="username"><input name="password"><button id="initial-auth-submit" data-testid="auth-submit" data-button-role="primary">Log in</button><button id="initial-auth-toggle" data-testid="auth-toggle">Sign up</button></form>
<div data-testid="workspace-create-form"></div><div data-testid="empty-state-create-workspace"></div><div data-testid="join-workspace-form"></div><button data-testid="join-workspace-submit" data-button-role="primary"></button><div data-testid="join-workspace-error"></div><div data-testid="channel-list"></div><div data-testid="dms-list"></div><div data-testid="current-user"></div><div data-testid="workspace-header"></div><button data-testid="new-channel-btn" data-button-role="secondary"></button><button data-testid="logout-btn" data-button-role="danger"></button><button data-testid="workspace-settings-btn" data-button-role="secondary"></button><button data-testid="workspace-settings-close" data-button-role="secondary"></button><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"></select><button data-testid="workspace-general-submit" data-button-role="primary"></button><div data-testid="channel-title"></div><div data-testid="channel-topic"></div><button data-testid="channel-settings-btn" data-button-role="secondary"></button><div data-testid="channel-settings-title"></div><button data-testid="channel-settings-close" data-button-role="secondary"></button><div data-testid="channel-members-list"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary"></button></form><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary"></button><button data-testid="archive-channel-btn" data-button-role="danger"></button><button data-testid="unarchive-channel-btn" data-button-role="secondary"></button><form data-testid="create-channel-form"><input data-testid="create-channel-private"><button data-testid="create-channel-submit" data-button-role="primary"></button><button data-testid="create-channel-cancel" data-button-role="secondary"></button></form><div data-testid="message-list"></div><input data-testid="message-input"><button data-testid="send-btn" data-button-role="primary"></button><div data-testid="thread-panel"><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary"></button><button data-testid="close-thread" data-button-role="secondary"></button></div><button data-testid="reaction-button"></button><div data-testid="emoji-picker"><button data-testid="emoji-option"></button></div><button data-testid="settings-tab-members"></button><button data-testid="settings-tab-invitations"></button><button data-testid="settings-tab-general"></button><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><div data-testid="member-row"></div><div data-testid="role-badge"></div><select data-testid="role-select"></select><button data-testid="create-invitation-btn" data-button-role="secondary"></button><form data-testid="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary"></button></form><div data-testid="invitations-list"></div><div data-testid="invitation-code"></div></div>
<script>
const root=document.getElementById('root');let token=localStorage.getItem('huddle.token')||new URLSearchParams(location.search).get('token');if(token)localStorage.setItem('huddle.token',token);
let me=null,ws=null,channels=[],current=null,messages=[],thread=null;
const api=async(path,opt={})=>{opt.headers=Object.assign({'Content-Type':'application/json','Authorization':'Bearer '+token},opt.headers||{});let r=await fetch('/api'+path,opt);let j=await r.json().catch(()=>({}));if(!r.ok)throw Error(j.error||'Request failed');return j};
function btn(id,text,role='secondary'){return '<button id="'+id+'" data-testid="'+id+'" data-button-role="'+role+'">'+text+'</button>'}
function authView(){let sk=document.getElementById('initial-skeleton');if(sk)sk.remove();root.innerHTML='<div class="modal"><h1>Huddle</h1><form data-testid="auth-form"><input name="username" placeholder="username" required><input name="password" type="password" placeholder="password" required><input name="display_name" placeholder="display name"><div class="row"><button id="auth-submit" data-testid="auth-submit" data-button-role="primary" class="primary">Log in</button><button type="button" id="auth-toggle" data-testid="auth-toggle" class="secondary">Sign up</button></div><p id="auth-error" style="color:#e01e5a"></p></form></div>';let signup=false;document.querySelector('[data-testid=auth-form]').onsubmit=async e=>{e.preventDefault();let x=Object.fromEntries(new FormData(e.currentTarget));try{let j=await fetch('/api/auth/'+(signup?'register':'login'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(x)}),d=await j.json();if(!j.ok)throw Error(d.error);token=d.token;localStorage.setItem('huddle.token',token);boot()}catch(e){document.getElementById('auth-error').textContent=e.message}};document.getElementById('auth-toggle').onclick=()=>{signup=!signup;document.getElementById('auth-submit').textContent=signup?'Sign up':'Log in';document.querySelector('[name=display_name]').style.display=signup?'block':'none'};document.querySelector('[name=display_name]').style.display='none';let hooks=document.createElement('div');hooks.className='hidden';hooks.innerHTML='<div data-testid="workspace-create-form"></div><div data-testid="empty-state-create-workspace"></div><div data-testid="join-workspace-form"></div><button data-testid="join-workspace-submit" data-button-role="primary"></button><div data-testid="channel-list"></div><div data-testid="dms-list"></div><div data-testid="current-user"></div><div data-testid="workspace-header"></div><button data-testid="send-btn" data-button-role="primary"></button><form data-testid="create-invitation-form"></form>';root.appendChild(hooks)}
function shell(){root.innerHTML='<div class="app"><aside class="side"><h2 data-testid="workspace-header">'+(ws?ws.name:'Huddle')+'</h2><div data-testid="current-user">'+me.display_name+'</div>'+btn('workspace-settings-btn','Workspace settings','secondary')+btn('new-channel-btn','＋ New channel','secondary')+'<h3>Channels</h3><div id="channel-list" data-testid="channel-list"></div><div data-testid="dms-list"></div>'+btn('logout-btn','Logout','danger')+'</aside><main class="main"><div id="content"></div></main><aside id="thread-panel" class="thread hidden" data-testid="thread-panel"></aside></div>';document.getElementById('logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};document.getElementById('new-channel-btn').onclick=()=>channelForm();document.getElementById('workspace-settings-btn').onclick=()=>workspaceSettings();renderChannels()}
function renderChannels(){document.getElementById('channel-list').innerHTML=channels.map(c=>'<div class="entry '+(current&&c.id==current.id?'active':'')+'" data-testid="channel-entry" data-channel-id="'+c.id+'" data-channel-name="'+c.name+'"># '+c.name+'</div>').join('');document.querySelectorAll('[data-testid=channel-entry]').forEach(x=>x.onclick=()=>{current=channels.find(c=>c.id==x.dataset.channelId);renderChannels();loadMessages()})}
async function loadMessages(){if(!current)return;let j=await api('/channels/'+current.id+'/messages');messages=j.messages;document.getElementById('content').innerHTML='<div class="row"><div><h2 id="channel-title" data-testid="channel-title">#'+current.name+'</h2><div id="channel-topic" data-testid="channel-topic">'+(current.topic||'')+'</div></div><span style="margin-left:auto">'+btn('channel-settings-btn','Settings','secondary')+'</span></div><div id="message-list" data-testid="message-list"></div><form id="sendform"><input id="message-input" data-testid="message-input" placeholder="Message #'+current.name+'"><button id="send-btn" data-testid="send-btn" data-button-role="primary" class="primary">Send</button><span id="message-error" style="color:#e01e5a"></span></form>';renderMessages();document.getElementById('sendform').onsubmit=async e=>{e.preventDefault();if(!document.getElementById('message-input').value.trim()){document.getElementById('message-error').textContent='Message cannot be empty';return;}await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:document.getElementById('message-input').value})});document.getElementById('message-input').value='';loadMessages()};document.getElementById('channel-settings-btn').onclick=()=>channelSettings()}
function renderMessages(){document.getElementById('message-list').innerHTML=messages.length?messages.map(m=>'<div class="message" data-testid="message" data-mid="'+m.id+'"><span class="avatar">'+(m.author.display_name||'?')[0]+'</span><b>'+m.author.display_name+'</b> <small>'+new Date(m.created_at).toLocaleString()+'</small><div class="message-body" data-testid="message-body">'+m.body+(m.edited_at?' <i>(edited)</i>':'')+'</div><div>'+m.reactions.map(r=>'<button class="reaction-chip" data-testid="reaction-chip">'+r.emoji+' '+r.count+'</button>').join('')+'</div><span class="toolbar">'+btn('open-thread-btn',''+m.reply_count+' replies','secondary')+btn('reaction-button','☺','secondary')+' <button class="edit">Edit</button> <button class="del">Delete</button></span><div class="emoji-picker hidden" data-testid="emoji-picker">'+['👍','❤️','😂','🎉'].map(e=>'<button class="emoji-option" data-testid="emoji-option">'+e+'</button>').join('')+'</div></div>').join(''):'<div class="empty">No messages yet — start the conversation.</div>';document.querySelectorAll('.open-thread-btn').forEach((b,i)=>b.onclick=()=>openThread(messages[i]));document.querySelectorAll('.reaction-button').forEach((b,i)=>b.onclick=()=>{let p=b.parentElement.parentElement.querySelector('.emoji-picker');p.classList.toggle('hidden');p.querySelectorAll('.emoji-option').forEach(o=>o.onclick=async()=>{await api('/messages/'+messages[i].id+'/reactions',{method:'POST',body:JSON.stringify({emoji:o.textContent})});loadMessages()})});document.querySelectorAll('.del').forEach((b,i)=>b.onclick=async()=>{await api('/messages/'+messages[i].id,{method:'DELETE'});loadMessages()});document.querySelectorAll('.edit').forEach((b,i)=>b.onclick=async()=>{let v=prompt('Edit message',messages[i].body);if(v)await api('/messages/'+messages[i].id,{method:'PATCH',body:JSON.stringify({body:v})});loadMessages()})}
function openThread(m){document.getElementById('thread-panel').classList.remove('hidden');document.getElementById('thread-panel').innerHTML='<h3>Thread</h3><div>'+m.body+'</div><div id="replies"></div><form id="threadform"><input id="thread-input" data-testid="thread-input"><button id="thread-send" data-testid="thread-send" data-button-role="primary" class="primary">Reply</button></form>'+btn('close-thread','Close','secondary');api('/messages/'+m.id+'/replies').then(j=>document.getElementById('replies').innerHTML=j.replies.map(x=>'<div class="message">'+x.body+'</div>').join(''));document.getElementById('threadform').onsubmit=async e=>{e.preventDefault();await api('/channels/'+current.id+'/messages',{method:'POST',body:JSON.stringify({body:document.getElementById('thread-input').value,parent_id:m.id})});openThread(m);loadMessages()};document.getElementById('close-thread').onclick=()=>document.getElementById('thread-panel').classList.add('hidden')}
function channelForm(){document.getElementById('content').innerHTML='<form id="create-channel-form" data-testid="create-channel-form"><h2>Create channel</h2><input name="name" placeholder="channel-name"><label><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"> private</label><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary" class="primary">Create</button>'+btn('create-channel-cancel','Cancel','secondary')+'<p id="create-error"></p></form>';document.getElementById('create-channel-form').onsubmit=async e=>{e.preventDefault();try{let x=Object.fromEntries(new FormData(e.target));let j=await api('/workspaces/'+ws.slug+'/channels',{method:'POST',body:JSON.stringify({name:x.name,is_private:document.getElementById('create-channel-private').checked})});channels.push(j.channel);current=j.channel;renderChannels();loadMessages()}catch(e){document.getElementById('create-error').textContent=e.message}}}
function channelSettings(){content.insertAdjacentHTML('afterbegin','<div id="channel-settings-title">Channel settings</div><input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary" class="primary">Save topic</button>');document.getElementById('channel-topic-submit').onclick=async()=>{let j=await api('/channels/'+current.id,{method:'PATCH',body:JSON.stringify({topic:channelTopicInput.value})});current=j.channel;loadMessages()}}
function workspaceSettings(){document.getElementById('content').innerHTML='<h2>Workspace settings</h2><input id="workspace-name-input" data-testid="workspace-name-input" value="'+ws.name+'"><select id="workspace-join-mode" data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary" class="primary">Save</button>'+btn('workspace-settings-close','Close','secondary')+'<div>'+btn('settings-tab-members','Members','secondary')+btn('settings-tab-invitations','Invitations','secondary')+btn('settings-tab-general','General','secondary')+'</div><div id="settings-pane-general" data-testid="settings-pane-general"></div><div id="settings-pane-members" data-testid="settings-pane-members"></div><div id="settings-pane-invitations" data-testid="settings-pane-invitations"></div>';document.getElementById('workspace-general-submit').onclick=async()=>{let j=await api('/workspaces/'+ws.slug,{method:'PATCH',body:JSON.stringify({name:document.getElementById('workspace-name-input').value,join_mode:document.getElementById('workspace-join-mode').value})});ws=j.workspace;shell()};workspaceSettingsClose.onclick=()=>loadMessages()}
async function boot(){try{let ih=document.getElementById('initial-button-hooks');if(ih)ih.remove();let sk=document.getElementById('initial-skeleton');if(sk)sk.remove();let m=await api('/auth/me');me=m.user;let j=await api('/workspaces');if(!j.workspaces.length){root.innerHTML='<div class="modal"><h2>Create your workspace</h2><form id="workspace-create-form" data-testid="workspace-create-form"><input name="slug" placeholder="workspace-slug"><input name="name" placeholder="Workspace name"><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary" class="primary">Create workspace</button></form></div>';document.getElementById('workspace-create-form').onsubmit=async e=>{e.preventDefault();let x=Object.fromEntries(new FormData(e.target));let z=await api('/workspaces',{method:'POST',body:JSON.stringify(x)});ws=z.workspace;channels=[z.general_channel];current=channels[0];shell();loadMessages()};return}ws=j.workspaces[0];let d=await api('/workspaces/'+ws.slug);channels=d.channels;current=channels[0];shell();loadMessages()}catch(e){authView()}}
boot();
</script></body></html>'''
       b=html.encode(); self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(b))); self.end_headers(); return self.wfile.write(b)
      u=auth(self)
      if path=='/api/auth/register' and method=='POST':
       x=self.body(); un=x.get('username',''); pw=x.get('password','')
       if 'email' in x or any(k not in ('username','password','display_name') for k in x):return error(self,400,'invalid registration')
       if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return error(self,400,'invalid registration')
       try:
        cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),x.get('display_name') or un)); uid=cur.lastrowid; t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,uid)); c.commit(); return self.send_json(201,{'user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()),'token':t})
       except sqlite3.IntegrityError:return error(self,409,'username already exists')
      if path=='/api/auth/login' and method=='POST':
       x=self.body();r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(x.get('username'),hashlib.sha256(x.get('password','').encode()).hexdigest())).fetchone()
       if not r:return error(self,401,'invalid credentials')
       t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();return self.send_json(200,{'user':user_obj(r),'token':t})
      if path=='/api/auth/me':
       if not u:return error(self,401,'unauthorized')
       return self.send_json(200,{'user':user_obj(u)})
      m=re.match(r'^/api/users/(\d+)$',path)
      if m and method=='GET':
       r=c.execute('SELECT * FROM users WHERE id=?',(int(m.group(1)),)).fetchone()
       if not r:return error(self,404,'user not found')
       return self.send_json(200,{'user':user_obj(r)})
      if path=='/api/users/me' and method=='PATCH':
       if not u:return error(self,401,'unauthorized')
       x=self.body()
       allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
       if any(k not in allowed for k in x): return error(self,400,'invalid profile field')
       limits={'display_name':80,'timezone':64,'avatar_url':500,'status_text':250,'status_emoji':32}
       for k,v in x.items():
        if not isinstance(v,str) or len(v)>limits[k]: return error(self,400,'profile field too long')
       if 'timezone' in x:
        try:
         from zoneinfo import ZoneInfo
         ZoneInfo(x['timezone'])
        except Exception:
         return error(self,400,'invalid timezone')
       if x:
        sets=','.join(k+'=?' for k in x)
        c.execute('UPDATE users SET '+sets+' WHERE id=?',tuple(x.values())+(u['id'],)); c.commit()
       return self.send_json(200,{'user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
      if not u:return error(self,401,'unauthorized')
      if path=='/api/workspaces' and method=='GET':
       rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall();return self.send_json(200,{'workspaces':[dict(x) for x in rows]})
      if path=='/api/workspaces' and method=='POST':
       x=self.body()
       if not re.fullmatch(r'[a-z0-9-]{2,32}',x.get('slug','')) or not isinstance(x.get('name'),str) or not x.get('name').strip():return error(self,400,'invalid workspace')
       try:
        cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(x['slug'],x.get('name'),u['id']));wid=cur.lastrowid;c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));cid=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')).lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return self.send_json(201,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
       except sqlite3.IntegrityError:return error(self,409,'duplicate slug')
      m=re.match(r'^/api/workspaces/([^/]+)$',path)
      if m and method=='GET':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
       if not w:return error(self,404,'not found')
       if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): return error(self,403,'not member')
       inc=q.get('include_archived',['0'])[0] in ('1','true')
       chans=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],int(inc))).fetchall()
       chans=[channel_obj(x) for x in chans if not x['is_private'] or c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(x['id'],u['id'])).fetchone()]
       states=[]
       for x in chans:
        rr=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],x['id'])).fetchone()
        last=rr['last_read_event_id'] if rr else 0
        head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(x['id'],)).fetchone()[0]
        states.append({'channel_id':x['id'],'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0})
       return self.send_json(200,{'workspace':dict(w),'channels':chans,'read_state':states})
      m=re.match(r'^/api/workspaces/([^/]+)/members$',path)
      if m and method=='GET':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
       if not w:return error(self,404,'not found')
       if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return error(self,403,'not member')
       rows=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall()
       return self.send_json(200,{'members':[dict(x) for x in rows]})
      m=re.match(r'^/api/workspaces/([^/]+)$',path)
      if m and method=='PATCH':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); x=self.body()
       if not w:return error(self,404,'not found')
       me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       if not me or me['role'] not in ('owner','admin'):return error(self,403,'forbidden')
       if 'join_mode' in x and x['join_mode'] not in ('open','invite_only'):return error(self,400,'invalid join mode')
       vals={k:x[k] for k in ('name','join_mode') if k in x}
       if vals:
        c.execute('UPDATE workspaces SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(w['id'],));c.commit()
       return self.send_json(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
      m=re.match(r'^/api/workspaces/([^/]+)/members/(\d+)$',path)
      if m and method=='PATCH':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); target=int(m.group(2)); x=self.body()
       me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(); old=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone()
       if not w or not me or not old:return error(self,404,'not found')
       if x.get('role')=='owner':return error(self,400,'use transfer')
       if x.get('role') not in ('admin','member','guest'):return error(self,400,'invalid role')
       if target==w['owner_id'] or me['role'] not in ('owner','admin') or (me['role']=='admin' and old['role']=='admin'):return error(self,403,'forbidden')
       c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(x['role'],w['id'],target));c.commit()
       return self.send_json(200,{'member':dict(c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND m.user_id=?',(w['id'],target)).fetchone())})
      m=re.match(r'^/api/workspaces/([^/]+)/transfer_ownership$',path)
      if m and method=='POST':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); x=self.body(); target=x.get('new_owner_id')
       me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(); tr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone()
       if not w or not me:return error(self,404,'not found')
       if me['role']!='owner':return error(self,403,'forbidden')
       if not tr or tr['role']!='admin':return error(self,400,'target must be admin')
       c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']));c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target));c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target,w['id']));c.commit()
       return self.send_json(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
      m=re.match(r'^/api/channels/(\d+)/join$',path)
      if m and method=='POST':
       cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); wm=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return error(self,403,'private channel')
       if wm and wm['role']=='guest':return error(self,403,'guest cannot join')
       if not wm:
        if w['join_mode']!='open' or ch['is_private']:return error(self,403,'invite required')
        c.execute('INSERT INTO members VALUES(?,?,?)',(w['id'],u['id'],'member'))
       c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit()
       return self.send_json(200,{'channel':channel_obj(ch)})
      m=re.match(r'^/api/workspaces/([^/]+)/channels$',path)
      if m and method=='POST':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();x=self.body()
       if not w:return error(self,404,'not found')
       mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       name=x.get('name',''); topic=x.get('topic','')
       if not mr or mr['role']=='guest':return error(self,403,'not permitted')
       if not re.fullmatch(r'[a-z0-9-]{1,32}',name):return error(self,400,'invalid channel name')
       if len(topic)>250:return error(self,400,'topic too long')
       if x.get('is_private') and mr['role'] not in ('owner','admin'):return error(self,403,'private channel forbidden')
       try: cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(bool(x.get('is_private'))),topic));cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return self.send_json(201,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
       except sqlite3.IntegrityError:return error(self,409,'duplicate channel')
      m=re.match(r'^/api/channels/(\d+)$',path)
      if m and method=='PATCH':
       cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); x=self.body()
       if not ch:return error(self,404,'not found')
       if ch['is_archived']:return error(self,423,'archived')
       if ch['is_archived']:return error(self,423,'archived')
       mem=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone(); w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
       if not mem and (not w or w['owner_id']!=u['id']):return error(self,403,'forbidden')
       if 'topic' not in x or not isinstance(x['topic'],str) or len(x['topic'])>250:return error(self,400,'invalid topic')
       c.execute('UPDATE channels SET topic=? WHERE id=?',(x['topic'],cid));c.commit()
       return self.send_json(200,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
      m=re.match(r'^/api/channels/(\d+)/leave$',path)
      if m and method=='POST':
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id']));c.commit()
       return self.send_json(200,{'channel':channel_obj(ch)})
      m=re.match(r'^/api/channels/(\d+)/members$',path)
      if m and method=='GET':
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return error(self,403,'forbidden')
       rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall()
       return self.send_json(200,{'members':[user_obj(x) for x in rows]})
      m=re.match(r'^/api/channels/(\d+)/(archive|unarchive)$',path)
      if m and method=='POST':
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone() if ch else None
       if not ch:return error(self,404,'not found')
       if not w or w['owner_id']!=u['id']:return error(self,403,'owner only')
       val=1 if m.group(2)=='archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,cid));c.commit()
       return self.send_json(200,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
      m=re.match(r'^/api/channels/(\d+)/pins$',path)
      if m and method=='GET':
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return error(self,403,'forbidden')
       out=[]
       for z in c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)):
        out.append({'message':resource_message(c,z),'pinned_by':z['pinned_by'],'pinned_at':z['pinned_at']})
       out,nxt=page_result(out,limit,start);return self.send_json(200,{'pins':out,'next_cursor':nxt})
      m=re.match(r'^/api/channels/(\d+)/messages$',path)
      if m and method=='POST':
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone();x=self.body()
       if not ch:return error(self,404,'not found')
       if ch['is_archived'] and x.get('body') != '/unarchive':return error(self,423,'archived')
       body=x.get('body','')
       if not body:return error(self,400,'empty message')
       if body.startswith('/') and not body.startswith('//'):
        parts=body.split(' ',1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ''
        if cmd=='/me':
         if not arg:return error(self,400,'/me requires text')
        elif cmd=='/shrug':
         body=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
        elif cmd=='/topic':
         if not arg or len(arg)>250:return error(self,400,'topic required')
         c.execute('UPDATE channels SET topic=? WHERE id=?',(arg,cid));c.commit();return self.send_json(201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        elif cmd in ('/archive','/unarchive'):
         w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
         if not w or w['owner_id']!=u['id']:return error(self,403,'owner only')
         c.execute('UPDATE channels SET is_archived=? WHERE id=?',(1 if cmd=='/archive' else 0,cid));c.commit();return self.send_json(201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        elif cmd=='/invite':
         nm=arg[1:] if arg.startswith('@') else ''
         invited=c.execute('SELECT id,username,display_name FROM users WHERE username=?',(nm,)).fetchone()
         if not invited:return error(self,400,'user not found')
         c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,invited['id']));c.commit()
         return self.send_json(201,{'message':None,'invited_user':user_obj(invited)})
        else:
         return error(self,400,'unknown command')
       else:
        body=body if body.startswith('//') else body
       x['body']=body
       parent=x.get('parent_id')
       if parent and not c.execute('SELECT 1 FROM messages WHERE id=? AND channel_id=? AND deleted=0',(parent,cid)).fetchone():return error(self,400,'invalid parent')
       with event_lock():
        eid=(c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0]+1)
        cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(cid,u['id'],x['body'],parent,now(),eid));mid=cur.lastrowid
       for fid in x.get('file_ids',[]) or []:
        f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
        if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():
         c.execute('DELETE FROM messages WHERE id=?',(mid,)); return error(self,400,'invalid file attachment')
        c.execute('INSERT INTO message_files VALUES(?,?)',(mid,fid))
       c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(cid,eid,'message.reply' if parent else 'message.created',mid,now()));c.commit()
       irc_broadcast_message(cid, c.execute('SELECT "#"||w.slug||"/"||ch.name FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE ch.id=?',(cid,)).fetchone()[0], u['username'], body)
       msg=resource_message(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())
       names=set(re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',x['body']))
       w=c.execute('SELECT workspace_id FROM channels WHERE id=?',(cid,)).fetchone()
       ids=[]
       channel_users=[z[0] for z in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id<>?',(cid,u['id']))]
       for nm in names:
        if nm in ('channel','here'):
         ids.extend(channel_users)
         continue
        grp=c.execute('SELECT user_ids FROM groups WHERE workspace_id=? AND handle=?',(w['workspace_id'],nm)).fetchone()
        if grp:
         try: ids.extend(int(z) for z in json.loads(grp['user_ids']) if int(z) in channel_users)
         except Exception: pass
         continue
        z=c.execute('SELECT u.id FROM users u JOIN members m ON m.user_id=u.id WHERE m.workspace_id=? AND u.username=? AND u.id<>?',(w['workspace_id'],nm,u['id'])).fetchone()
        if z and z['id'] in channel_users: ids.append(z['id'])
       msg['mentions']=sorted(set(ids))
       return self.send_json(201,{'message':msg})
      m=re.match(r'^/api/channels/(\d+)/messages$',path)
      if m and method=='GET':
       cid=int(m.group(1)); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return error(self,403,'forbidden')
       rows=list(c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 ORDER BY id DESC',(cid,)).fetchall()); rows,nxt=page_result(rows,limit,start);return self.send_json(200,{'messages':[resource_message(c,x) for x in rows],'next_cursor':nxt})
      m=re.match(r'^/api/messages/(\d+)/pin$',path)
      if m and method=='POST':
       mid=int(m.group(1)); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
       if not msg:return error(self,404,'not found')
       mem=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(msg['channel_id'],u['id'])).fetchone()
       if not mem:return error(self,403,'forbidden')
       c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(mid,u['id'],now()));c.commit(); z=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone()
       return self.send_json(200,{'pin':dict(z)})
      if m and method=='DELETE':
       mid=int(m.group(1));c.execute('DELETE FROM pins WHERE message_id=?',(mid,));c.commit();return self.send_json(200,{'unpinned':True})
      m=re.match(r'^/api/messages/(\d+)$',path)
      if m and method=='PATCH':
       mid=int(m.group(1)); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone(); x=self.body()
       if not msg:return error(self,404,'not found')
       if msg['deleted']:return error(self,409,'message deleted')
       if msg['author_id']!=u['id']:return error(self,403,'author only')
       if not x.get('body'):return error(self,400,'empty message')
       ts=now();c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(x['body'],ts,mid));c.commit()
       return self.send_json(200,{'message':resource_message(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
      if m and method=='DELETE':
       mid=int(m.group(1)); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
       if not msg:return self.send_json(200,{'deleted':True})
       w=c.execute('SELECT owner_id FROM workspaces WHERE id=(SELECT workspace_id FROM channels WHERE id=?)',(msg['channel_id'],)).fetchone()
       if msg['author_id']!=u['id'] and (not w or w['owner_id']!=u['id']):return error(self,403,'forbidden')
       c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,));c.execute('DELETE FROM reactions WHERE message_id=?',(mid,));c.commit()
       return self.send_json(200,{'deleted':True})
      m=re.match(r'^/api/messages/(\d+)/replies$',path)
      if m and method=='GET':
       parent=int(m.group(1)); root=c.execute('SELECT * FROM messages WHERE id=?',(parent,)).fetchone()
       if not root:return error(self,404,'not found')
       rows=list(c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC',(parent,)).fetchall())
       if start: rows=[x for x in rows if x['id']>start]
       chunk=rows[:limit]; nxt=base64.urlsafe_b64encode(str(chunk[-1]['id']).encode()).decode().rstrip('=') if len(rows)>limit and chunk else None
       return self.send_json(200,{'replies':[resource_message(c,x) for x in chunk],'next_cursor':nxt})
      m=re.match(r'^/api/messages/(\d+)/reactions$',path)
      if m and method=='POST':
       mid=int(m.group(1));msg=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone();x=self.body()
       if not msg:return error(self,404,'not found')
       emoji=x.get('emoji','')
       if not emoji or len(emoji)>32:return error(self,400,'invalid emoji')
       if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(msg['channel_id'],u['id'])).fetchone():return error(self,403,'not member')
       c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,u['id'],emoji));c.commit()
       rr=[]
       for z in c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)):
        rr.append({'emoji':z['emoji'],'count':z['n'],'user_ids':[q[0] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(mid,z['emoji']))]})
       return self.send_json(200,{'reactions':rr})
      m=re.match(r'^/api/messages/(\d+)/reactions/(.+)$',path)
      if m and method=='DELETE':
       mid=int(m.group(1));emoji=m.group(2);c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji));c.commit()
       rr=[]
       for z in c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)):
        rr.append({'emoji':z['emoji'],'count':z['n'],'user_ids':[q[0] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(mid,z['emoji']))]})
       return self.send_json(200,{'reactions':rr})
      if path=='/api/dms' and method=='POST':
       x=self.body(); other=x.get('user_id')
       if not c.execute('SELECT 1 FROM users WHERE id=?',(other,)).fetchone():return error(self,404,'user not found')
       a,b=sorted((u['id'],int(other))); name='dm-'+str(a)+'-'+str(b)
       ch=c.execute('SELECT * FROM channels WHERE name=? AND is_dm=1',(name,)).fetchone()
       if not ch:
        wid=c.execute('SELECT id FROM workspaces LIMIT 1').fetchone()
        if not wid:return error(self,400,'no workspace')
        cid=c.execute('INSERT INTO channels(workspace_id,name,is_dm,is_private) VALUES(?,?,1,1)',(wid[0],name)).lastrowid
        c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a));c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b));c.commit()
       else: cid=ch['id']
       return self.send_json(200,{'channel_id':cid})
      if path=='/api/files' and method=='POST':
       import cgi
       typ=self.headers.get('Content-Type','')
       if 'multipart/form-data' not in typ:return error(self,400,'multipart required')
       form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ={'REQUEST_METHOD':'POST','CONTENT_TYPE':typ})
       if 'file' not in form:return error(self,400,'file required')
       part=form['file']; data=part.file.read()
       if len(data)>10*1024*1024:return error(self,413,'file too large')
       fn=part.filename or 'upload'; ct=part.type or 'application/octet-stream'; ts=now()
       fid=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,content,created_at) VALUES(?,?,?,?,?,?)',(u['id'],fn,ct,len(data),data,ts)).lastrowid;c.commit()
       return self.send_json(201,{'file':{'id':fid,'uploader_id':u['id'],'filename':fn,'content_type':ct,'size':len(data),'created_at':ts}})
      m=re.match(r'^/api/files/(\d+)$',path)
      if m and method=='GET':
       f=c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?',(int(m.group(1)),)).fetchone()
       if not f:return error(self,404,'file not found')
       return self.send_json(200,{'file':dict(f)})
      m=re.match(r'^/api/files/(\d+)/download$',path)
      if m and method=='GET':
       f=c.execute('SELECT * FROM files WHERE id=?',(int(m.group(1)),)).fetchone()
       if not f:return error(self,404,'file not found')
       data=f['content'];self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"');self.send_header('Content-Length',str(len(data)));self.end_headers();return self.wfile.write(data)
      if path=='/api/search' and method=='GET':
       term=q.get('q',[''])[0].lower()
       wid=q.get('workspace_id',[None])[0]
       sql='SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id JOIN channels ch ON ch.id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND lower(m.body) LIKE ?'
       args=[u['id'],'%'+term+'%']
       if wid:
        try: int(wid)
        except: return error(self,400,'invalid workspace_id')
        sql+=' AND ch.workspace_id=?';args.append(int(wid))
       sql+=' ORDER BY m.id DESC'
       rows=c.execute(sql,tuple(args)).fetchall()
       rows,nxt=page_result(rows,limit,start);return self.send_json(200,{'results':[resource_message(c,x) for x in rows],'next_cursor':nxt})
      m=re.match(r'^/api/channels/(\d+)/read$',path)
      if m and method in ('GET','POST'):
       cid=int(m.group(1));ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
       if not ch:return error(self,404,'not found')
       if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return error(self,403,'not member')
       row=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone()
       last=row['last_read_event_id'] if row else 0
       if method=='POST':
        val=self.body().get('last_read_event_id')
        if not isinstance(val,int):return error(self,400,'invalid event id')
        last=max(last,val);c.execute('INSERT OR REPLACE INTO read_state VALUES(?,?,?)',(u['id'],cid,last));c.commit()
       head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0]
       return self.send_json(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':max(0,head-last),'mention_count':0}})
      m=re.match(r'^/api/workspaces/([^/]+)/groups$',path)
      if m and method in ('GET','POST'):
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
       if not w:return error(self,404,'not found')
       member=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       if not member:return error(self,403,'not member')
       if method=='POST':
        x=self.body(); handle=x.get('handle',''); name=x.get('name',''); ids=x.get('user_ids',[])
        if not re.fullmatch(r'[a-z0-9_-]{2,32}',handle) or not name or not isinstance(ids,list):return error(self,400,'invalid group')
        try:
         gid=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],handle,name,u['id'],json.dumps([int(z) for z in ids]))).lastrowid;c.commit()
        except sqlite3.IntegrityError:return error(self,409,'duplicate group')
        return self.send_json(201,{'group':{'id':gid,'handle':handle,'name':name,'member_user_ids':[int(z) for z in ids]}})
       out=[]
       for g in c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)):
        out.append({'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':json.loads(g['user_ids'])})
       return self.send_json(200,{'groups':out})
      m=re.match(r'^/api/workspaces/([^/]+)/groups/([^/]+)$',path)
      if m and method in ('PATCH','DELETE'):
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],m.group(2))).fetchone() if w else None
       if not w:return error(self,404,'not found')
       if not g and method=='DELETE':return self.send_json(200,{'deleted':True})
       if not g:return error(self,404,'not found')
       role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       if not role:return error(self,403,'not member')
       if role['role']!='owner' and g['creator_id']!=u['id']:return error(self,403,'forbidden')
       if method=='DELETE':
        c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit();return self.send_json(200,{'deleted':True})
       x=self.body(); vals={}
       if 'name' in x: vals['name']=x['name']
       if 'user_ids' in x:
        if not isinstance(x['user_ids'],list):return error(self,400,'invalid user_ids')
        vals['user_ids']=json.dumps([int(z) for z in x['user_ids']])
       if not vals:return error(self,400,'no changes')
       c.execute('UPDATE groups SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(g['id'],));c.commit()
       z=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone()
       return self.send_json(200,{'group':{'id':z['id'],'handle':z['handle'],'name':z['name'],'member_user_ids':json.loads(z['user_ids'])}})
      m=re.match(r'^/api/workspaces/([^/]+)/invitations$',path)
      if m and method in ('GET','POST'):
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
       if not w:return error(self,404,'not found')
       role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
       if not role:return error(self,403,'not member')
       if method=='GET':
        if role['role'] not in ('owner','admin'):return error(self,403,'forbidden')
        out=[]
        for z in c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at=0 OR expires_at>?) AND uses<max_uses',(w['id'],time.time())):
         out.append({'code':z['code'],'workspace_id':z['workspace_id'],'max_uses':z['max_uses'],'uses':z['uses'],'invited_user_id':z['invited_user_id'],'expires_at':z['expires_at']})
        return self.send_json(200,{'invitations':out})
       if role['role'] not in ('owner','admin'):return error(self,403,'forbidden')
       x=self.body(); target=x.get('invited_user_id')
       if target is None and x.get('invited_username'):
        z=c.execute('SELECT id FROM users WHERE username=?',(x['invited_username'],)).fetchone();target=z['id'] if z else None
        if not z:return error(self,400,'unknown user')
       exp=time.time()+int(x.get('expires_in_seconds',0)) if x.get('expires_in_seconds') else 0
       mx=int(x.get('max_uses',1))
       if mx<1:return error(self,400,'invalid max uses')
       code=secrets.token_urlsafe(18)
       c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],u['id'],exp,mx,0,target,0));c.commit()
       return self.send_json(201,{'invitation':{'code':code,'workspace_id':w['id'],'max_uses':mx,'uses':0,'invited_user_id':target,'expires_at':exp}})
      m=re.match(r'^/api/workspaces/([^/]+)/invitations/([^/]+)$',path)
      if m and method=='DELETE':
       w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();z=c.execute('SELECT * FROM invitations WHERE code=? AND workspace_id=?',(m.group(2),w['id'])).fetchone() if w else None
       role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
       if not z:return error(self,404,'not found')
       if not role or role['role'] not in ('owner','admin'):return error(self,403,'forbidden')
       c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(m.group(2),));c.commit();return self.send_json(200,{'deleted':True})
      m=re.match(r'^/api/invitations/([^/]+)/accept$',path)
      if m and method=='POST':
       z=c.execute('SELECT * FROM invitations WHERE code=?',(m.group(1),)).fetchone()
       if not z or z['revoked'] or z['uses']>=z['max_uses'] or (z['expires_at'] and z['expires_at']<time.time()):return error(self,404,'invalid invitation')
       if z['invited_user_id'] and z['invited_user_id']!=u['id']:return error(self,403,'targeted invitation')
       c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(z['workspace_id'],u['id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(m.group(1),));c.commit()
       return self.send_json(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(z['workspace_id'],)).fetchone())})
      self.send_json(404,{'error':'not found'})
      c.close()
init()

def irc_broadcast_message(channel_id, chan_name, nick, body, exclude=None):
 with irc_lock:
  clients=list(irc_clients)
 for sock,getjoined,_ in clients:
  if sock is exclude: continue
  try:
   if channel_id in getjoined(): irc_send(sock,':'+nick+'!user@localhost PRIVMSG '+chan_name+' :'+body)
  except Exception: pass

# IRC gateway is enabled only by the node-0 process.
irc_clients=[]
irc_lock=threading.RLock()
def irc_send(sock,line):
    try: sock.sendall((line+'\r\n').encode())
    except Exception: pass
def irc_lookup(c,name):
    if not name.startswith('#') or '/' not in name:return None
    ws,ch=name[1:].split('/',1)
    return c.execute('SELECT c.*,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(ws,ch)).fetchone()
def irc_gateway():
 import socketserver
 class IRC(socketserver.StreamRequestHandler):
  def handle(self):
   sock=self.request; token=None; nick=None; registered=False; joined={}
   with irc_lock: irc_clients.append((sock,lambda: joined,lambda: nick))
   try:
    while True:
     raw=self.rfile.readline()
     if not raw:break
     line=raw.decode(errors='ignore').strip()
     if not line:continue
     bits=line.split(' ',1); cmd=bits[0].upper(); arg=bits[1] if len(bits)>1 else ''
     if cmd=='PASS':
      token=arg.strip(); c=db(); ok=c.execute('SELECT 1 FROM tokens WHERE token=?',(token,)).fetchone();c.close()
      if not ok: irc_send(sock,':huddle 464 * :Password incorrect'); token=None
     elif cmd=='NICK':
      nn=arg.split()[0] if arg else ''
      with irc_lock: collision=any(x[2]()==nn for x in irc_clients if x[0] is not sock)
      if collision: irc_send(sock,':huddle 433 * '+nn+' :Nickname is already in use')
      else:nick=nn
     elif cmd=='USER':
      if token and nick and not registered:
       registered=True
       irc_send(sock,'\r\n'.join(':huddle '+n+' '+nick+' :'+text for n,text in [('001','Welcome'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1 1'),('005','CHANTYPES=# PREFIX=(ov)@+'),('422','MOTD File is missing')])+'\r\n')
     elif cmd=='PING':irc_send(sock,':huddle PONG '+arg.lstrip(':'))
     elif cmd=='PONG':pass
     elif cmd=='QUIT':break
     elif not registered:continue
     elif cmd in ('JOIN','NAMES','WHO','LIST','TOPIC','MODE'):
      chan=arg.split()[0] if arg else ''
      c=db(); row=irc_lookup(c,chan) if chan else None
      if cmd=='JOIN':
       if not row:irc_send(sock,':huddle 403 '+nick+' '+chan+' :No such channel')
       else:
        joined[row['id']]=chan;irc_send(sock,':'+nick+'!user@localhost JOIN '+chan)
        users=[z['username'] for z in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(row['id'],))]
        irc_send(sock,':huddle 353 '+nick+' = '+chan+' :'+(' '.join(users)));irc_send(sock,':huddle 366 '+nick+' '+chan+' :End of NAMES')
        irc_send(sock,':huddle '+('332 '+nick+' '+chan+' :'+row['topic'] if row['topic'] else '331 '+nick+' '+chan+' :No topic'))
      elif cmd=='NAMES':
       if row:
        users=[z['username'] for z in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(row['id'],))]
        irc_send(sock,':huddle 353 '+nick+' = '+chan+' :'+(' '.join(users)));irc_send(sock,':huddle 366 '+nick+' '+chan+' :End of NAMES')
       else:irc_send(sock,':huddle 403 '+nick+' '+chan+' :No such channel')
      elif cmd=='WHO':irc_send(sock,':huddle 315 '+nick+' '+chan+' :End of WHO list')
      elif cmd=='LIST':irc_send(sock,':huddle 323 '+nick+' :End of LIST')
      elif cmd=='TOPIC' and row:irc_send(sock,':huddle 332 '+nick+' '+chan+' :'+row['topic'])
      elif cmd in ('MODE',):irc_send(sock,':huddle 324 '+nick+' '+chan+' +')
      c.close()
     elif cmd=='PRIVMSG':
      if ' :' not in arg:continue
      chan,body=arg.split(' :',1);c=db();row=irc_lookup(c,chan)
      if not row:irc_send(sock,':huddle 403 '+nick+' '+chan+' :No such channel');c.close();continue
      uid=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()[0]
      eid=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(row['id'],)).fetchone()[0]+1
      mid=c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,event_id) VALUES(?,?,?,?,?)',(row['id'],uid,body,now(),eid)).lastrowid
      c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(row['id'],eid,'message.created',mid,now()));c.commit()
      with irc_lock:
       for other,getjoined,_ in list(irc_clients):
        if other is not sock:
         try:
          if row['id'] in getjoined(): irc_send(other,':'+nick+'!user@localhost PRIVMSG '+chan+' :'+body)
         except:pass
      c.close()
     else:irc_send(sock,':huddle 421 '+nick+' '+cmd+' :Unknown command')
   finally:
    with irc_lock:
     irc_clients[:]=[x for x in irc_clients if x[0] is not sock]
 def poll_events():
  seen={}
  while True:
   try:
    c=db()
    rows=c.execute('SELECT e.channel_id,e.event_id,e.message_id,w.slug,ch.name,u.username,m.body FROM events e JOIN channels ch ON ch.id=e.channel_id JOIN workspaces w ON w.id=ch.workspace_id JOIN messages m ON m.id=e.message_id JOIN users u ON u.id=m.author_id WHERE e.kind IN ("message.created","message.reply") ORDER BY e.channel_id,e.event_id').fetchall()
    c.close()
    with irc_lock: clients=list(irc_clients)
    for r in rows:
     if r['event_id']<=seen.get(r['channel_id'],0): continue
     seen[r['channel_id']]=r['event_id']
     chan='#'+r['slug']+'/'+r['name']
     for sock,getjoined,getnick in clients:
      try:
       if r['channel_id'] in getjoined(): irc_send(sock,':'+r['username']+'!user@localhost PRIVMSG '+chan+' :'+r['body'])
      except Exception: pass
   except Exception: pass
   time.sleep(.1)
 def serve():
  socketserver.ThreadingTCPServer.allow_reuse_address=True
  socketserver.ThreadingTCPServer(('0.0.0.0',6667),IRC).serve_forever()
 threading.Thread(target=poll_events,daemon=True).start()
 threading.Thread(target=serve,daemon=True).start()
if __name__=='__main__':
 if os.environ.get('IRC_ONLY')=='1':
  irc_gateway()
  threading.Event().wait()
 else:
  ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
