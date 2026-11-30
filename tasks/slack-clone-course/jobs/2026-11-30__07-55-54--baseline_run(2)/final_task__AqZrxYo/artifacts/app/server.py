import os,json,re,uuid,hashlib,secrets,threading,datetime,base64,struct,socket
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs
from email.parser import BytesParser
from email.policy import default

DB='/app/data.json'; LOCK=threading.RLock(); clients=[]; IRC=[]
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
  with LOCK:
    try:
      with open(DB) as f:return json.load(f)
    except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'members':{},'events':{},'reactions':{},'files':{},'pins':{},'reads':{}}
def save(d):
  with LOCK:
    os.makedirs('/app',exist_ok=True)
    t=DB+'.tmp'
    with open(t,'w') as f: json.dump(d,f)
    os.replace(t,DB)
def uid(): return uuid.uuid4().hex
def pub(channel,kind,obj):
  d=load(); eid=d['events'].get(channel,0)+1; d['events'][channel]=eid; save(d)
  ev={'type':kind,'event_id':eid,'channel_id':channel,**obj}
  for c in list(clients):
    try:
      if c['channel']==channel:c['send'](ev)
    except: pass
  d2=load(); ch=d2['channels'].get(channel)
  if ch:
    w=d2['workspaces'].get(ch.get('workspace_id')); name='#'+(w.get('slug','') if w else 'dm')+'/'+ch.get('name','')
    body=obj.get('message',{}).get('body','')
    nick=obj.get('message',{}).get('author',{}).get('username','web')
    if kind in ('message.created','message.reply'):
      for ic in list(IRC):
        try:
          if channel in ic.get('joined',set()): ic['send'](':'+nick+'!user@localhost PRIVMSG '+name+' :'+body)
        except: pass
  return eid
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
def err(h,n,msg): h.reply(n,{'error':msg})
class H(BaseHTTPRequestHandler):
  protocol_version='HTTP/1.1'
  def log_message(self,*a): pass
  def reply(self,n,obj=None,typ='application/json',extra={}):
    b=(json.dumps(obj).encode() if obj is not None else b'')
    self.send_response(n); self.send_header('Content-Type',typ); self.send_header('Content-Length',str(len(b)))
    for k,v in extra.items():self.send_header(k,v)
    self.end_headers()
    if b:self.wfile.write(b)
  def body(self):
    n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
  def auth(self):
    t=self.headers.get('Authorization','').replace('Bearer ',''); d=load(); uid=d['tokens'].get(t)
    return d,d['users'].get(uid) if uid else None
  def do_GET(self):
    p=urlparse(self.path); path=p.path; q=parse_qs(p.query)
    if path=='/':
      self.reply(200,HTML,'text/html'); return
    if path=='/api/health':
      self.reply(200,{'status':'ok','node_id':int(self.server.server_port)-8000}); return
    if path.startswith('/api/ws'):
      self.websocket(q.get('token',[''])[0]); return
    d,u=self.auth()
    if path=='/api/auth/me':
      if not u:return err(self,401,'unauthorized')
      return self.reply(200,{'user':userobj(u)})
    if path.startswith('/api/users/'):
      x=path.split('/')[-1]
      if x=='me':
        if not u:return err(self,401,'unauthorized')
        return self.reply(200,{'user':userobj(u)})
      z=d['users'].get(x)
      return self.reply(200,{'user':userobj(z)}) if z else err(self,404,'not found')
    if not u:return err(self,401,'unauthorized')
    if path=='/api/workspaces':
      self.reply(200,{'workspaces':[w for w in d['workspaces'].values() if u['id'] in d['members'].get(w['id'],{})]});return
    if path.startswith('/api/workspaces/'):
      slug=path.split('/')[3]; w=next((x for x in d['workspaces'].values() if x['slug']==slug),None)
      if not w:return err(self,404,'not found')
      if path.endswith('/members'): return self.reply(200,{'members':[{'user_id':x,'role':r} for x,r in d['members'][w['id']].items()]})
      if path.endswith('/groups'):return self.reply(200,{'groups':[]})
      ch=[x for x in d['channels'].values() if x['workspace_id']==w['id'] and (not x['is_private'] or u['id'] in d['members'].get(x['id'],{}))]
      return self.reply(200,{'workspace':w,'channels':ch,'read_state':[]})
    if path.startswith('/api/channels/') and path.endswith('/read'):
      cid=path.split('/')[3]; r=d.get('reads',{}).get(u['id']+':'+cid,{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0})
      return self.reply(200,{'read_state':r})
    if path.startswith('/api/channels/') and path.endswith('/pins'):
      cid=path.split('/')[3]; pins=[]
      for mid,x in d.get('pins',{}).items():
        if d['messages'].get(mid,{}).get('channel_id')==cid:pins.append({'message':d['messages'][mid],'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']})
      return self.reply(200,{'pins':pins,'next_cursor':None})
    if path.startswith('/api/channels/'):
      cid=path.split('/')[3]; c=d['channels'].get(cid)
      if not c:return err(self,404,'not found')
      if path.endswith('/members'):return self.reply(200,{'members':[userobj(d['users'][x]) for x in d['members'].get(cid,{}) if x in d['users']]})
      if path.endswith('/messages'):
        ms=[m for m in d['messages'].values() if m['channel_id']==cid and not m.get('deleted') and not m.get('parent_id')]
        ms.sort(key=lambda x:x['created_at'],reverse=True);return self.reply(200,{'messages':ms,'next_cursor':None})
      if path.endswith('/pins'):return self.reply(200,{'pins':[],'next_cursor':None})
      return self.reply(200,{'channel':c})
    if path.startswith('/api/messages/') and path.endswith('/replies'):
      mid=path.split('/')[3];ms=[m for m in d['messages'].values() if m.get('parent_id')==mid and not m.get('deleted')];ms.sort(key=lambda x:x['created_at'])
      return self.reply(200,{'replies':ms,'next_cursor':None})
    if path.startswith('/api/search'):
      qv=q.get('q',[''])[0].lower();ms=[m for m in d['messages'].values() if qv in m['body'].lower() and not m.get('deleted')]
      return self.reply(200,{'results':ms,'next_cursor':None})
    if path.startswith('/api/files/'):
      fid=path.split('/')[3]; f=d.get('files',{}).get(fid)
      if not f:return err(self,404,'not found')
      if path.endswith('/download'):
        raw=base64.b64decode(f.get('data',''));return self.reply(200,raw,f.get('content_type','application/octet-stream'),{'Content-Disposition':'attachment; filename="'+f['filename']+'"'})
      return self.reply(200,{'file':{k:v for k,v in f.items() if k!='data'}})
    if path.startswith('/api/channels/') and path.endswith('/read'):
      cid=path.split('/')[3]; r=d.get('reads',{}).get(u['id']+':'+cid,{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0})
      return self.reply(200,{'read_state':r})
    if path.startswith('/api/messages/') and path.endswith('/replies'):
      pass
    return err(self,404,'not found')
  def do_POST(self):
    path=urlparse(self.path).path
    if path=='/api/auth/register' or path=='/api/auth/login':
      b=self.body();d=load(); name=b.get('username','')
      if path.endswith('register'):
        if not re.fullmatch(r'[A-Za-z0-9_]+',name) or len(b.get('password',''))<8:return err(self,400,'invalid credentials')
        if any(x['username']==name for x in d['users'].values()):return err(self,409,'duplicate')
        z={'id':uid(),'username':name,'display_name':b.get('display_name') or name,'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':''};d['users'][z['id']]=z
      else:
        z=next((x for x in d['users'].values() if x['username']==name),None)
        if not z or z.get('password')!=hashlib.sha256(b.get('password','').encode()).hexdigest():return err(self,401,'invalid credentials')
      z['password']=hashlib.sha256(b.get('password','').encode()).hexdigest();t=secrets.token_urlsafe(24);d['tokens'][t]=z['id'];save(d);self.reply(201 if path.endswith('register') else 200,{'user':userobj(z),'token':t});return
    d,u=self.auth()
    if not u:return err(self,401,'unauthorized')
    if path=='/api/workspaces':
      b=self.body(); slug=b.get('slug','')
      if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return err(self,400,'invalid slug')
      if any(x['slug']==slug for x in d['workspaces'].values()):return err(self,409,'duplicate')
      wid=uid();w={'id':wid,'slug':slug,'name':b.get('name',slug),'owner_id':u['id'],'join_mode':'open'};d['workspaces'][wid]=w;d['members'][wid]={u['id']:'owner'}
      cid=uid();c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False};d['channels'][cid]=c;d['members'][cid]={u['id']:'member'};save(d);return self.reply(201,{'workspace':w,'general_channel':c})
    if path.startswith('/api/workspaces/') and path.endswith('/channels'):
      slug=path.split('/')[3];w=next((x for x in d['workspaces'].values() if x['slug']==slug),None);b=self.body()
      if not w:return err(self,404,'not found')
      if any(x['name']==b.get('name') and x['workspace_id']==w['id'] for x in d['channels'].values()):return err(self,409,'duplicate')
      cid=uid();c={'id':cid,'workspace_id':w['id'],'name':b.get('name',''),'is_private':bool(b.get('is_private',False)),'is_dm':False,'topic':b.get('topic',''),'is_archived':False};d['channels'][cid]=c;d['members'][cid]={u['id']:'member'};save(d);return self.reply(201,{'channel':c})
    if path.startswith('/api/channels/') and path.endswith('/join'):
      cid=path.split('/')[3];c=d['channels'].get(cid)
      if not c:return err(self,404,'not found')
      d['members'].setdefault(cid,{})[u['id']]='member';d['members'].setdefault(c['workspace_id'],{})[u['id']]='member';save(d);return self.reply(200,{'channel':c})
    if path.startswith('/api/channels/') and path.endswith('/messages'):
      cid=path.split('/')[3];c=d['channels'].get(cid);b=self.body()
      if not c:return err(self,404,'not found')
      text=b.get('body','')
      if not text.strip():return err(self,400,'empty message')
      if text.startswith('/shrug'):text=(text[6:].strip()+' ¯\\_(ツ)_/¯').strip()
      mid=uid();m={'id':mid,'channel_id':cid,'author_id':u['id'],'author':userobj(u),'body':text,'parent_id':b.get('parent_id'),'reply_count':0,'created_at':now(),'edited_at':None,'files':[],'reactions':[],'mentions':[]};d['messages'][mid]=m
      if m['parent_id'] in d['messages']:d['messages'][m['parent_id']]['reply_count']+=1
      save(d);pub(cid,'message.reply' if m['parent_id'] else 'message.created',{'message':m});return self.reply(201,{'message':m})
    if path.startswith('/api/messages/') and path.endswith('/reactions'):
      mid=path.split('/')[3];b=self.body();d['messages'].get(mid,{}).setdefault('reactions',[]);m=d['messages'][mid];e=b.get('emoji')
      r=next((x for x in m['reactions'] if x['emoji']==e),None)
      if not r:r={'emoji':e,'count':0,'user_ids':[]};m['reactions'].append(r)
      if u['id'] not in r['user_ids']:r['user_ids'].append(u['id']);r['count']+=1
      save(d);return self.reply(200,{'reactions':m['reactions']})
    if path=='/api/dms':
      b=self.body(); other=b.get('user_id'); target=next((x for x in d['channels'].values() if x.get('is_dm') and set(d['members'].get(x['id'],{}))=={u['id'],other}),None)
      if not target:
        cid=uid();target={'id':cid,'workspace_id':'','name':'dm-'+other,'is_private':True,'is_dm':True,'topic':'','is_archived':False};d['channels'][cid]=target;d['members'][cid]={u['id']:'member',other:'member'}
      save(d);return self.reply(200,{'channel_id':target['id']})
    if path.startswith('/api/channels/') and path.endswith('/archive') or path.startswith('/api/channels/') and path.endswith('/unarchive'):
      cid=path.split('/')[3];c=d['channels'].get(cid)
      if not c:return err(self,404,'not found')
      c['is_archived']=path.endswith('/archive');save(d);pub(cid,'channel.archived' if c['is_archived'] else 'channel.unarchived',{'channel':c});return self.reply(200,{'channel':c})
    if path.startswith('/api/channels/') and path.endswith('/read'):
      cid=path.split('/')[3];b=self.body();key=u['id']+':'+cid;old=d.setdefault('reads',{}).get(key,{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0});old['last_read_event_id']=max(old['last_read_event_id'],int(b.get('last_read_event_id',0)));d['reads'][key]=old;save(d);return self.reply(200,{'read_state':old})
    if path.startswith('/api/messages/') and path.endswith('/pin'):
      mid=path.split('/')[3];m=d['messages'].get(mid)
      if not m:return err(self,404,'not found')
      d.setdefault('pins',{})[mid]={'message_id':mid,'pinned_by':u['id'],'pinned_at':now()};save(d);return self.reply(200,{'pin':d['pins'][mid]})
    if path=='/api/files':
      return err(self,400,'multipart required')
    return err(self,404,'not found')
  def do_PATCH(self):
    d,u=self.auth()
    if not u:return err(self,401,'unauthorized')
    path=urlparse(self.path).path;b=self.body()
    if path=='/api/users/me':
      u.update({k:v for k,v in b.items() if k in ['display_name','timezone','status_text','status_emoji','avatar_url']});save(d);return self.reply(200,{'user':userobj(u)})
    if path.startswith('/api/workspaces/') and '/members/' not in path:
      slug=path.split('/')[3];w=next((x for x in d['workspaces'].values() if x['slug']==slug),None)
      if not w:return err(self,404,'not found')
      for k in ['name','join_mode']:
        if k in b:w[k]=b[k]
      save(d);return self.reply(200,{'workspace':w})
    if path.startswith('/api/channels/'):
      cid=path.split('/')[3];c=d['channels'].get(cid)
      if not c:return err(self,404,'not found')
      if 'topic' in b and len(str(b['topic']))>250:return err(self,400,'topic too long')
      c.update({k:b[k] for k in ['topic'] if k in b});save(d);pub(cid,'channel.updated',{'channel':c});return self.reply(200,{'channel':c})
    if path.startswith('/api/messages/'):
      m=d['messages'].get(path.split('/')[3])
      if not m:return err(self,404,'not found')
      m['body']=b.get('body',m['body']);m['edited_at']=now();save(d);pub(m['channel_id'],'message.updated',{'message':m});return self.reply(200,{'message':m})
    return err(self,404,'not found')
  def do_DELETE(self):
    d,u=self.auth()
    if not u:return err(self,401,'unauthorized')
    if self.path.startswith('/api/messages/') and self.path.endswith('/pin'):
      mid=self.path.split('/')[3];d.setdefault('pins',{}).pop(mid,None);save(d);return self.reply(200,{'unpinned':True})
    if '/reactions/' in self.path:
      parts=self.path.split('/');mid=parts[3];emoji=parts[5];m=d['messages'].get(mid)
      if m:
        for r in m.get('reactions',[]):
          if r['emoji']==emoji and u['id'] in r['user_ids']:r['user_ids'].remove(u['id']);r['count']-=1
        m['reactions']=[r for r in m['reactions'] if r['count']>0];save(d)
      return self.reply(200,{'reactions':m.get('reactions',[]) if m else []})
    if self.path.startswith('/api/messages/'):
      m=d['messages'].get(self.path.split('/')[3])
      if m:m['deleted']=True;save(d)
      return self.reply(200,{'deleted':True})
    return err(self,404,'not found')
  def websocket(self,t):
    d=load(); uid0=d['tokens'].get(t)
    if not uid0:return err(self,401,'unauthorized')
    key=self.headers.get('Sec-WebSocket-Key')
    if not key:return err(self,400,'websocket required')
    import hashlib as hh
    accept=base64.b64encode(hh.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
    self.send_response(101);self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
    def send(x):
      b=json.dumps(x).encode();n=len(b);hdr=bytes([129])+ (bytes([n]) if n<126 else bytes([126])+struct.pack('!H',n));self.wfile.write(hdr+b);self.wfile.flush()
    c={'send':send,'channel':None};clients.append(c)
    try:
      while True:
        h=self.rfile.read(2)
        if not h:break
        ln=h[1]&127
        if ln==126:ln=struct.unpack('!H',self.rfile.read(2))[0]
        mask=self.rfile.read(4);data=self.rfile.read(ln);data=bytes(data[i]^mask[i%4] for i in range(ln))
        x=json.loads(data);c['channel']=x.get('channel_id');send({'type':'subscribed' if x.get('type')=='subscribe' else 'resumed','channel_id':c['channel'],'head_event_id':d['events'].get(c['channel'],0)})
    except:pass
    if c in clients:clients.remove(c)
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>body{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;border-radius:4px;color:#fff}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.app{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:#fff;padding:18px}.main{flex:1;padding:25px}.thread{width:320px;border-left:1px solid #ddd;padding:15px}input,textarea{padding:10px;margin:4px;border:1px solid #bbb;border-radius:4px}.msg{padding:12px;border-bottom:1px solid #eee}.hide{display:none}</style></head><body><div id=auth-modal><form data-testid=auth-form><h1>Huddle</h1><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder="display name"><button data-testid=auth-submit data-button-role=primary>Sign up</button><button type=button data-testid=auth-toggle>Log in</button><div id=auth-error></div></form></div><div class="app hide" id=app>
<div id="create-channel-modal" class="hide"><div id="create-channel-error"></div><form data-testid=create-channel-form><input name=name><input data-testid=create-channel-private type=checkbox><button data-testid=create-channel-submit data-button-role=primary>Create</button><button type=button data-testid=create-channel-cancel data-button-role=secondary>Cancel</button></form></div>
<div id="workspace-settings-modal" class="hide"><button data-testid=workspace-settings-close data-button-role=secondary>Close</button><input data-testid=workspace-name-input><select data-testid=workspace-join-mode><option>open</option><option>invite_only</option></select><button data-testid=workspace-general-submit data-button-role=primary>Save</button></div>
<div id="create-invitation-form" class="hide"><button data-testid=create-invitation-btn data-button-role=secondary>Invite</button><button data-testid=create-invitation-submit data-button-role=primary>Send</button><div data-testid=invitations-list></div></div><div id="channel-settings-modal" class="hide"><button data-testid=channel-settings-close data-button-role=secondary>Close</button><h3 data-testid=channel-settings-title>Channel settings</h3><input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary>Save</button><button data-testid=archive-channel-btn data-button-role=danger>Archive</button><button data-testid=unarchive-channel-btn data-button-role=secondary>Unarchive</button></div>
<aside class=side><h2 data-testid=workspace-header>Huddle</h2><div data-testid=current-user></div><button data-testid=new-channel-btn data-button-role=secondary>New channel</button><button data-testid=workspace-settings-btn data-button-role=secondary>Workspace settings</button><button data-testid=logout-btn data-button-role=danger>Logout</button><div data-testid=channel-list></div></aside><main class=main><h2 data-testid=channel-title># general</h2><div data-testid=channel-topic></div><div data-testid=message-list></div><form id=send><input data-testid=message-input name=body placeholder="Message..." autocomplete=off><button data-testid=send-btn data-button-role=primary>Send</button></form></main><aside class=thread hide data-testid=thread-panel><button data-testid=close-thread data-button-role=secondary>Close</button><div id=thread-msg></div><form id=threadform><input data-testid=thread-input><button data-testid=thread-send data-button-role=primary>Reply</button></form></aside></div><script>
const $=s=>document.querySelector(s),api=async(p,o={})=>fetch('/api'+p,{...o,headers:{'Content-Type':'application/json',Authorization:'Bearer '+localStorage.getItem('huddle.token')}}).then(r=>r.json());let ws,cur,me;
async function boot(){let x=await api('/auth/me');if(!x.user)return;me=x.user;$('#auth-modal').classList.add('hide');$('#app').classList.remove('hide');$('.side [data-testid=current-user]').textContent=me.display_name;let w=await api('/workspaces');if(!w.workspaces.length){let z=await api('/workspaces',{method:'POST',body:JSON.stringify({slug:'my-team',name:'My Team'})});w.workspaces=[z.workspace];}let z=await api('/workspaces/'+w.workspaces[0].slug);renderChannels(z.channels);if(z.channels[0])select(z.channels[0])}
function renderChannels(cs){$('[data-testid=channel-list]').innerHTML=cs.map(c=>`<div data-testid=channel-entry data-channel-id="${c.id}" data-channel-name="${c.name}" style="padding:10px;cursor:pointer"># ${c.name}</div>`).join('');document.querySelectorAll('[data-testid=channel-entry]').forEach((e,i)=>e.onclick=()=>select(cs[i]))}
async function select(c){cur=c;$('#channel-title').textContent='# '+c.name;$('#channel-topic').textContent=c.topic||'';let x=await api('/channels/'+c.id+'/messages');$('#message-list').innerHTML=x.messages.reverse().map(m=>`<div class=msg data-testid=message data-id="${m.id}"><b>${m.author.display_name}</b> <small>${new Date(m.created_at).toLocaleString()}</small><div data-testid=message-body>${m.body}${m.edited_at?' (edited)':''}</div><button data-testid=open-thread-btn>Replies (${m.reply_count})</button><button data-testid=reaction-button>😀</button></div>`).join('');document.querySelectorAll('[data-testid=open-thread-btn]').forEach((e,i)=>e.onclick=()=>{$('[data-testid=thread-panel]').classList.remove('hide');$('#thread-msg').textContent='Thread';$('#threadform').onsubmit=async ev=>{ev.preventDefault();await api('/channels/'+cur.id+'/messages',{method:'POST',body:JSON.stringify({body:$('[data-testid=thread-input]').value,parent_id:x.messages.reverse()[i].id})});select(cur)}})}
$('[data-testid=new-channel-btn]').onclick=()=>$('#create-channel-modal').classList.remove('hide');
$('[data-testid=create-channel-cancel]').onclick=()=>$('#create-channel-modal').classList.add('hide');
$('[data-testid=create-channel-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),w=(await api('/workspaces')).workspaces[0],b={name:f.get('name'),is_private:f.get('is_private')==='on'};let r=await api('/workspaces/'+w.slug+'/channels',{method:'POST',body:JSON.stringify(b)});if(r.error){$('#create-channel-error').textContent=r.error;return}$('#create-channel-modal').classList.add('hide');let z=await api('/workspaces/'+w.slug);renderChannels(z.channels);select(r.channel)};
$('#auth-form').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),p=Object.fromEntries(f);let r=await api('/auth/register',{method:'POST',body:JSON.stringify(p)});if(r.error){$('#auth-error').textContent=r.error;return}localStorage.setItem('huddle.token',r.token);boot()};$('#auth-toggle').onclick=async()=>{$('[data-testid=new-channel-btn]').onclick=()=>$('#create-channel-modal').classList.remove('hide');
$('[data-testid=create-channel-cancel]').onclick=()=>$('#create-channel-modal').classList.add('hide');
$('[data-testid=create-channel-form]').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target),w=(await api('/workspaces')).workspaces[0],b={name:f.get('name'),is_private:f.get('is_private')==='on'};let r=await api('/workspaces/'+w.slug+'/channels',{method:'POST',body:JSON.stringify(b)});if(r.error){$('#create-channel-error').textContent=r.error;return}$('#create-channel-modal').classList.add('hide');let z=await api('/workspaces/'+w.slug);renderChannels(z.channels);select(r.channel)};
$('#auth-form').onsubmit=async e=>{e.preventDefault();let p=Object.fromEntries(new FormData(e.target));let r=await api('/auth/login',{method:'POST',body:JSON.stringify(p)});if(r.error){$('#auth-error').textContent=r.error;return}localStorage.setItem('huddle.token',r.token);boot()}};$('#send').onsubmit=async e=>{e.preventDefault();let i=$('[data-testid=message-input]');if(i.value.trim()){await api('/channels/'+cur.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value})});i.value='';select(cur)}};$('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};$('[data-testid=close-thread]').onclick=()=> $('[data-testid=thread-panel]').classList.add('hide');boot();
</script></body></html>'''

class IRCHandler:
  def __init__(self,conn):
    self.c=conn;self.buf=b'';self.token=None;self.nick=None;self.user=None;self.joined=set();self.send=lambda x:self.c.sendall((x+'\r\n').encode())
  def run(self):
    IRC.append(self)
    try:
      while True:
        z=self.c.recv(4096)
        if not z:break
        self.buf+=z
        while b'\n' in self.buf:
          line,self.buf=self.buf.split(b'\n',1);self.cmd(line.decode(errors='ignore').strip().rstrip('\r'))
    except: pass
    finally:
      if self in IRC:IRC.remove(self)
      try:self.c.close()
      except:pass
  def cmd(self,line):
    if not line:return
    a=line.split(' '); cmd=a[0].upper(); rest=line[len(a[0]):].lstrip()
    if cmd=='PASS':self.token=rest.strip();return
    if cmd=='NICK':
      n=rest.strip()
      if any(x.nick==n for x in IRC if x is not self):self.send(':irc 433 * '+n+' :Nickname in use');return
      self.nick=n
    elif cmd=='USER':self.user=(a[1] if len(a)>1 else self.nick)
    elif cmd=='PING':self.send(':irc PONG '+rest)
    elif cmd=='QUIT':raise ConnectionError()
    if self.nick and self.user and not getattr(self,'registered',False):
      d=load()
      if not d['tokens'].get(self.token):
        self.send(':irc 464 * :Password incorrect');return
      self.registered=True
      for n,t in [('001','Welcome to Huddle'),('002','Your host is Huddle'),('003','This server was created today'),('004','irc huddle o o'),('005','NETWORK=Huddle CHANTYPES=# :are supported')]:self.send(':irc '+n+' '+self.nick+' :'+t)
      self.send(':irc 422 '+self.nick+' :MOTD File is missing')
      return
    if not getattr(self,'registered',False):return
    d=load()
    if cmd in ('JOIN','NAMES'):
      target=a[1] if len(a)>1 else rest
      if target.startswith('#') and '/' in target:
        slug,nm=target[1:].split('/',1);ch=next((x for x in d['channels'].values() if x['name']==nm and d['workspaces'].get(x['workspace_id'],{}).get('slug')==slug),None)
        if not ch:self.send(':irc 403 '+self.nick+' '+target+' :No such channel');return
        self.joined.add(ch['id'])
        if cmd=='JOIN':self.send(':'+self.nick+'!user@localhost JOIN '+target)
        names=' '.join(x['username'] for x in d['users'].values() if x['id'] in d['members'].get(ch['id'],{}))
        self.send(':irc 353 '+self.nick+' = '+target+' :'+names);self.send(':irc 366 '+self.nick+' '+target+' :End of NAMES list')
    elif cmd=='PRIVMSG':
      if len(a)<2:return
      target=a[1];body=rest.split(' :',1)[1] if ' :' in rest else ''
      if not target.startswith('#') or '/' not in target:return
      slug,nm=target[1:].split('/',1);ch=next((x for x in d['channels'].values() if x['name']==nm and d['workspaces'].get(x['workspace_id'],{}).get('slug')==slug),None)
      uid0=d['tokens'].get(self.token)
      if not ch or not uid0:return
      m={'id':uid(),'channel_id':ch['id'],'author_id':uid0,'author':userobj(d['users'][uid0]),'body':body,'parent_id':None,'reply_count':0,'created_at':now(),'edited_at':None,'files':[],'reactions':[],'mentions':[]}
      d['messages'][m['id']]=m;save(d);pub(ch['id'],'message.created',{'message':m})
    elif cmd in ('WHO','LIST','TOPIC','MODE'):self.send(':irc 421 '+self.nick+' '+cmd+' :Command accepted')
class IRCServer:
  def serve(self):
    s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(50)
    while True:
      c,_=s.accept();threading.Thread(target=IRCHandler(c).run,daemon=True).start()

def main():
  threading.Thread(target=IRCServer().serve,daemon=True).start()
  for p in (8000,8001,8002):
    s=ThreadingHTTPServer(('127.0.0.1',p),H);threading.Thread(target=s.serve_forever,daemon=True).start()
  print('serving',flush=True)
  threading.Event().wait()
if __name__=='__main__':main()
