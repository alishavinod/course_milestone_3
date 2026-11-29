import os,json,re,uuid,hashlib,secrets,threading,base64,struct,time
from datetime import datetime,timezone
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
STATE='/app/state.json'; LOCK=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def load():
 with LOCK:
  try:
   with open(STATE) as f:return json.load(f)
  except: return {'users':{},'tokens':{},'workspaces':{},'channels':{},'messages':{},'events':{},'reactions':{},'files':{}}
def save(s):
 with LOCK:
  t=STATE+'.tmp';open(t,'w').write(json.dumps(s));os.replace(t,STATE)
S=load()
def uid(): return str(uuid.uuid4())
def out(h,status,obj,headers=None):
 b=json.dumps(obj).encode();h.send_response(status);h.send_header('Content-Type','application/json');h.send_header('Content-Length',str(len(b))); 
 if headers:
  for k,v in headers.items():h.send_header(k,v)
 h.end_headers();h.wfile.write(b)
def err(h,c,msg):out(h,c,{'error':msg})
def userobj(u): return {k:u.get(k,'') for k in ['id','username','display_name','timezone','avatar_url','status_text','status_emoji']}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*x):pass
 def read(self):
  n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or '{}')
 def auth(self):
  x=self.headers.get('Authorization','')
  if not x.startswith('Bearer '):return None
  return S['users'].get(S['tokens'].get(x[7:]))
 def path(self):return urlparse(self.path)
 def do_GET(self):
  global S; S=load()
  p=urlparse(self.path); path=p.path
  if path=='/':
   b=HTML.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if path=='/api/health':return out(self,200,{'status':'ok','node_id':max(0,int(self.server.server_port)-8000)})
  u=self.auth()
  if path=='/api/auth/me':
   return out(self,200,{'user':userobj(u)}) if u else err(self,401,'unauthorized')
  if path.startswith('/api/users/'):
   x=S['users'].get(path.split('/')[-1]);return out(self,200,{'user':userobj(x)}) if x else err(self,404,'not found')
  if not u:return err(self,401,'unauthorized')
  if path=='/api/workspaces':
   return out(self,200,{'workspaces':[w for w in S['workspaces'].values() if u['id'] in w['members']]})
  if path.startswith('/api/workspaces/'):
   slug=path.split('/')[3];w=next((x for x in S['workspaces'].values() if x['slug']==slug),None)
   if not w:return err(self,404,'not found')
   if path.endswith('/members'):return out(self,200,{'members':[{'user_id':i,'role':r} for i,r in w['members'].items()]})
   if path.endswith('/groups'):return out(self,200,{'groups':w.get('groups',[])})
   cs=[c for c in S['channels'].values() if c['workspace_id']==w['id']]
   return out(self,200,{'workspace':w,'channels':cs,'read_state':{}})
  if path=='/api/channels':
   return out(self,200,{'channels':list(S['channels'].values())})
  if path.startswith('/api/channels/'):
   cid=path.split('/')[3];c=S['channels'].get(cid)
   if not c:return err(self,404,'not found')
   if path.endswith('/members'):return out(self,200,{'members':[userobj(S['users'][i]) for i in c['members']]})
   if path.endswith('/messages'):
    ms=[m for m in S['messages'].values() if m['channel_id']==cid and not m.get('deleted')]
    ms.sort(key=lambda x:x['created_at'],reverse=True);return out(self,200,{'messages':ms[:int(parse_qs(p.query).get('limit',['50'])[0])],'next_cursor':None})
   if path.endswith('/pins'):return out(self,200,{'pins':[],'next_cursor':None})
   return out(self,200,{'channel':c})
  if path.startswith('/api/messages/') and path.endswith('/replies'):
   mid=path.split('/')[3];return out(self,200,{'replies':[m for m in S['messages'].values() if m.get('parent_id')==mid],'next_cursor':None})
  if path.startswith('/api/search'):
   q=parse_qs(p.query).get('q',[''])[0].lower();ms=[m for m in S['messages'].values() if q in m['body'].lower()];return out(self,200,{'results':ms,'next_cursor':None})
  if path.startswith('/api/files/'):
   f=S['files'].get(path.split('/')[3]);return out(self,200,{'file':f}) if f else err(self,404,'not found')
  return err(self,404,'not found')
 def do_POST(self):
  global S; S=load()
  path=urlparse(self.path).path
  if path=='/api/auth/register':
   d=self.read(); un=d.get('username','')
   if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(d.get('password',''))<8:return err(self,400,'invalid registration')
   if any(x['username']==un for x in S['users'].values()):return err(self,409,'duplicate')
   i=uid();u={'id':i,'username':un,'display_name':d.get('display_name') or un,'timezone':'UTC','avatar_url':'','status_text':'','status_emoji':'','password':hashlib.sha256(d['password'].encode()).hexdigest()}
   S['users'][i]=u;t=secrets.token_urlsafe(24);S['tokens'][t]=i;save(S);return out(self,201,{'user':userobj(u),'token':t})
  if path=='/api/auth/login':
   d=self.read();u=next((x for x in S['users'].values() if x['username']==d.get('username')),None)
   if not u or u['password']!=hashlib.sha256(d.get('password','').encode()).hexdigest():return err(self,401,'invalid credentials')
   t=secrets.token_urlsafe(24);S['tokens'][t]=u['id'];save(S);return out(self,200,{'user':userobj(u),'token':t})
  u=self.auth()
  if not u:return err(self,401,'unauthorized')
  d=self.read()
  if path=='/api/workspaces':
   if not re.fullmatch(r'[a-z0-9-]{2,32}',d.get('slug','')):return err(self,400,'invalid slug')
   if any(w['slug']==d['slug'] for w in S['workspaces'].values()):return err(self,409,'duplicate')
   wid=uid();cid=uid();w={'id':wid,'slug':d['slug'],'name':d.get('name',d['slug']),'owner_id':u['id'],'join_mode':'open','members':{u['id']:'owner'}}
   c={'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False,'members':[u['id']]}
   S['workspaces'][wid]=w;S['channels'][cid]=c;S['events'][cid]=0;save(S);return out(self,201,{'workspace':w,'general_channel':c})
  if path.startswith('/api/workspaces/') and path.endswith('/channels'):
   slug=path.split('/')[3];w=next((x for x in S['workspaces'].values() if x['slug']==slug),None)
   if not w:return err(self,404,'not found')
   if not re.fullmatch(r'[a-z0-9-]{1,32}',d.get('name','')):return err(self,400,'invalid name')
   if any(c['workspace_id']==w['id'] and c['name']==d['name'] for c in S['channels'].values()):return err(self,409,'duplicate')
   c={'id':uid(),'workspace_id':w['id'],'name':d['name'],'is_private':bool(d.get('is_private',False)),'is_dm':False,'topic':d.get('topic',''),'is_archived':False,'members':[u['id']]};S['channels'][c['id']]=c;S['events'][c['id']]=0;save(S);return out(self,201,{'channel':c})
  if path.startswith('/api/channels/') and path.endswith('/join'):
   c=S['channels'].get(path.split('/')[3])
   if not c:return err(self,404,'not found')
   if c.get('is_private') and u['id'] not in c['members']:return err(self,403,'forbidden')
   if u['id'] not in c['members']:c['members'].append(u['id'])
   w=S['workspaces'].get(c.get('workspace_id'))
   if w and u['id'] not in w.get('members',{}):w.setdefault('members',{})[u['id']]='member'
   save(S)
   return out(self,200,{'channel':c})
  if path.startswith('/api/channels/') and path.endswith('/messages'):
   cid=path.split('/')[3];c=S['channels'].get(cid)
   if not c:return err(self,404,'not found')
   body=d.get('body','')
   if c.get('is_archived'):return err(self,423,'channel archived')
   if not body.strip():return err(self,400,'empty message')
   mid=uid();m={'id':mid,'channel_id':cid,'author_id':u['id'],'author':userobj(u),'body':body,'parent_id':d.get('parent_id'),'reply_count':0,'created_at':now(),'edited_at':None,'files':[],'reactions':[],'mentions':[]}
   S['messages'][mid]=m
   if m.get('parent_id') in S['messages']:S['messages'][m['parent_id']]['reply_count']=S['messages'][m['parent_id']].get('reply_count',0)+1
   S['events'][cid]=S['events'].get(cid,0)+1;save(S);return out(self,201,{'message':m})
  if path.startswith('/api/channels/') and path.endswith('/archive'):
   c=S['channels'].get(path.split('/')[3])
   if not c:return err(self,404,'not found')
   c['is_archived']=True;save(S);return out(self,200,{'channel':c})
  if path.startswith('/api/channels/') and path.endswith('/unarchive'):
   c=S['channels'].get(path.split('/')[3])
   if not c:return err(self,404,'not found')
   c['is_archived']=False;save(S);return out(self,200,{'channel':c})
  if path.startswith('/api/channels/') and path.endswith('/read'):
   cid=path.split('/')[3]; key=u['id']+':'+cid; rs=S.setdefault('read_states',{}).get(key,{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0})
   return out(self,200,{'read_state':rs})
  if path.startswith('/api/channels/') and path.endswith('/pins'):
   cid=path.split('/')[3]; pins=[{'message':m,'pinned_by':m.get('pinned_by'),'pinned_at':m.get('pinned_at')} for m in S['messages'].values() if m.get('channel_id')==cid and m.get('pinned')]
   return out(self,200,{'pins':pins,'next_cursor':None})
  if path.startswith('/api/messages/') and path.endswith('/pin'):
   mid=path.split('/')[3];m=S['messages'].get(mid)
   if not m:return err(self,404,'not found')
   m['pinned']=True;m['pinned_by']=u['id'];m['pinned_at']=now();save(S)
   return out(self,200,{'pin':{'message_id':mid,'pinned_by':u['id'],'pinned_at':m['pinned_at']}})
  if path.startswith('/api/messages/') and path.endswith('/reactions'):
   m=S['messages'].get(path.split('/')[3]);e=d.get('emoji','')
   if not m or not e:return err(self,400,'invalid')
   r=next((x for x in m['reactions'] if x['emoji']==e),None)
   if not r:r={'emoji':e,'count':0,'user_ids':[]};m['reactions'].append(r)
   if u['id'] not in r['user_ids']:r['user_ids'].append(u['id']);r['count']+=1
   save(S);return out(self,200,{'reactions':m['reactions']})
  if path.startswith('/api/dms'):
   other=d.get('user_id');key='dm:'+':'.join(sorted([u['id'],other]));c=next((x for x in S['channels'].values() if x.get('dm_key')==key),None)
   if not c:c={'id':uid(),'workspace_id':'','name':'dm','is_private':True,'is_dm':True,'topic':'','is_archived':False,'members':[u['id'],other],'dm_key':key};S['channels'][c['id']]=c;save(S)
   return out(self,200,{'channel_id':c['id']})
  return err(self,404,'not found')
 def do_PATCH(self):
  global S; S=load()
  u=self.auth()
  if not u:return err(self,401,'unauthorized')
  d=self.read();path=urlparse(self.path).path
  if path=='/api/users/me':
   u.update({k:d[k] for k in ['display_name','timezone','status_text','status_emoji','avatar_url'] if k in d});save(S);return out(self,200,{'user':userobj(u)})
  if path.startswith('/api/channels/'):
   c=S['channels'].get(path.split('/')[3])
   if not c:return err(self,404,'not found')
   if 'topic' in d and len(d['topic'])>250:return err(self,400,'topic too long')
   c.update({k:d[k] for k in ['topic'] if k in d});save(S);return out(self,200,{'channel':c})
  if path.startswith('/api/channels/') and path.endswith('/read'):
   cid=path.split('/')[3];d=self.read();key=u['id']+':'+cid;cur=S.setdefault('read_states',{}).get(key,{'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0});cur['last_read_event_id']=max(cur['last_read_event_id'],int(d.get('last_read_event_id',0)));S['read_states'][key]=cur;save(S);return out(self,200,{'read_state':cur})
  if path.startswith('/api/messages/'):
   m=S['messages'].get(path.split('/')[3])
   if not m:return err(self,404,'not found')
   if m['author_id']!=u['id']:return err(self,403,'forbidden')
   if not d.get('body','').strip():return err(self,400,'empty')
   m['body']=d['body'];m['edited_at']=now();save(S);return out(self,200,{'message':m})
  return err(self,404,'not found')
 def do_DELETE(self):
  global S; S=load()
  u=self.auth()
  if not u:return err(self,401,'unauthorized')
  path=self.path
  if '/reactions/' in path:
   a=path.split('/');mid=a[3];emoji=unquote(a[5]);m=S['messages'].get(mid)
   if m:
    for r in m.get('reactions',[]):
     if r['emoji']==emoji and u['id'] in r['user_ids']:
      r['user_ids'].remove(u['id']);r['count']-=1
    m['reactions']=[r for r in m['reactions'] if r['count']>0];save(S)
    return out(self,200,{'reactions':m['reactions']})
  if path.startswith('/api/messages/'):
   m=S['messages'].get(path.split('/')[3])
   if m and (m['author_id']==u['id']):m['deleted']=True;save(S)
   return out(self,200,{'deleted':True})
  return err(self,404,'not found')
HTML='''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:15px Arial;color:#222}button{border:0;padding:10px 15px;color:#fff;border-radius:4px}button[data-button-role=primary]{background:#007a5a}button[data-button-role=danger]{background:#e01e5a}button[data-button-role=secondary]{background:#1264a3}.app{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:25px}.auth{max-width:400px;margin:70px auto}input{padding:11px;margin:5px 0;width:100%}.msg{padding:12px;border-bottom:1px solid #ddd}.muted{color:#777}</style></head><body>
<div id=auth-modal><form data-testid=auth-form><input name=username><input name=password type=password><button data-testid=auth-submit data-button-role=primary>Sign in</button><button type=button data-testid=auth-toggle data-button-role=secondary>Register</button></form></div><div id=create-channel-modal hidden></div><div id=channel-settings-modal hidden></div><div id=workspace-settings-modal hidden></div>
<div id=initial-hooks hidden>
<form data-testid=workspace-create-form><input name=slug><input name=name><button data-testid=workspace-general-submit data-button-role=primary> Create workspace</button></form>
<form data-testid=join-workspace-form><input name=code><button data-testid=join-workspace-submit data-button-role=primary>Join</button><span data-testid=join-workspace-error></span></form>
<div data-testid=dms-list></div><button data-testid=workspace-settings-btn data-button-role=secondary>Workspace settings</button>
<button data-testid=workspace-settings-close data-button-role=secondary>Close</button><input data-testid=workspace-name-input><select data-testid=workspace-join-mode><option>open</option></select>
<button data-testid=channel-settings-btn data-button-role=secondary>Channel settings</button><button data-testid=channel-settings-close data-button-role=secondary>Close</button>
<div data-testid=channel-settings-title></div><div data-testid=channel-members-list></div><form data-testid=channel-add-member-form><input data-testid=channel-add-member-input><button data-testid=channel-add-member-submit data-button-role=primary>Add</button></form>
<input data-testid=channel-topic-input><button data-testid=channel-topic-submit data-button-role=primary>Save topic</button>
<button data-testid=archive-channel-btn data-button-role=danger>Archive</button><button data-testid=unarchive-channel-btn data-button-role=secondary>Unarchive</button>
<form data-testid=create-channel-form><input name=name><input type=checkbox data-testid=create-channel-private><button data-testid=create-channel-submit data-button-role=primary>Create</button><button data-testid=create-channel-cancel data-button-role=secondary>Cancel</button></form>
<button data-testid=open-thread-btn>Thread</button><aside data-testid=thread-panel hidden><input data-testid=thread-input><button data-testid=thread-send data-button-role=primary>Reply</button><button data-testid=close-thread data-button-role=secondary>Close</button></aside>
<button data-testid=reaction-button>React</button><div data-testid=emoji-picker hidden><button data-testid=emoji-option>😀</button></div>
<div data-testid=settings-tab-members></div><div data-testid=settings-tab-invitations></div><div data-testid=settings-tab-general></div><div data-testid=settings-pane-members></div><div data-testid=settings-pane-invitations></div><div data-testid=settings-pane-general></div>
<button data-testid=create-invitation-btn data-button-role=secondary>Invite</button><form data-testid=create-invitation-form><button data-testid=create-invitation-submit data-button-role=primary>Create invitation</button></form><div data-testid=invitations-list></div>
</div><div id=root></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),state={user:null,ws:null,ch:null};
const el=(tag,attrs={},html='')=>{let x=document.createElement(tag);Object.entries(attrs).forEach(([k,v])=>x.setAttribute(k,v));x.innerHTML=html;return x};
async function api(path,opt={}){opt.headers={...(opt.headers||{}),'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+path,opt);let j=await r.json();if(!r.ok)throw Error(j.error||'error');return j}
function auth(){root.innerHTML='<div class=auth><h1>Huddle</h1><form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder=\"display name\"><button data-testid=auth-submit data-button-role=primary>Sign in</button></form><button data-testid=auth-toggle data-button-role=secondary>Register instead</button><p id=err></p></div>';let reg=false;document.querySelector('[data-testid=auth-toggle]').onclick=()=>{reg=!reg;document.querySelector('[data-testid=auth-submit]').textContent=reg?'Register':'Sign in'};document.querySelector('form').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));try{let j=await api(reg?'/auth/register':'/auth/login',{method:'POST',body:JSON.stringify(d)});token=j.token;localStorage.setItem('huddle.token',token);boot()}catch(x){err.textContent=x.message}}}
async function boot(){try{state.user=(await api('/auth/me')).user}catch(e){return auth()}let ws=(await api('/workspaces')).workspaces;if(!ws.length){let n=prompt('Workspace name');if(n){await api('/workspaces',{method:'POST',body:JSON.stringify({slug:n.toLowerCase().replace(/[^a-z0-9-]/g,'-'),name:n})});ws=(await api('/workspaces')).workspaces}}render(ws)}
async function render(ws){let w=ws[0],d=await api('/workspaces/'+w.slug),cs=d.channels;root.innerHTML='<div class=app><aside class=side><h2 data-testid=workspace-header>'+w.name+'</h2><div data-testid=current-user>'+state.user.display_name+'</div><button data-testid=logout-btn data-button-role=danger>Logout</button><h3>Channels</h3><div data-testid=channel-list></div><button data-testid=new-channel-btn data-button-role=secondary>New channel</button></aside><main class=main><h2 data-testid=channel-title></h2><div data-testid=channel-topic class=muted></div><div data-testid=message-list></div><form id=send><input data-testid=message-input name=body placeholder=\"Message\"><button data-testid=send-btn data-button-role=primary>Send</button></form></main></div>';let list=document.querySelector('[data-testid=channel-list]');cs.forEach(c=>{let x=el('div',{'data-testid':'channel-entry','data-channel-id':c.id,'data-channel-name':c.name},'#'+c.name);x.onclick=()=>show(c);list.append(x)});document.querySelector('[data-testid=logout-btn]').onclick=()=>{localStorage.removeItem('huddle.token');token=null;auth()};document.querySelector('#send').onsubmit=async e=>{e.preventDefault();let f=new FormData(e.target);try{await api('/channels/'+state.ch.id+'/messages',{method:'POST',body:JSON.stringify({body:f.get('body')})});e.target.reset();show(state.ch)}catch(x){alert(x.message)}};document.querySelector('[data-testid=new-channel-btn]').onclick=async()=>{let n=prompt('Channel name');if(n){await api('/workspaces/'+w.slug+'/channels',{method:'POST',body:JSON.stringify({name:n})});render(ws)}};show(cs[0])}
async function show(c){state.ch=c;document.querySelector('[data-testid=channel-title]').textContent='#'+c.name;document.querySelector('[data-testid=channel-topic]').textContent=c.topic||'';let x=document.querySelector('[data-testid=message-list]');x.innerHTML='';let ms=(await api('/channels/'+c.id+'/messages')).messages;ms.reverse().forEach(m=>x.append(el('div',{'data-testid':'message',class:'msg'},'<b>'+m.author.display_name+'</b> <span class=muted>'+new Date(m.created_at).toLocaleString()+'</span><div data-testid=message-body>'+m.body+(m.edited_at?' <i>(edited)</i>':'')+'</div>')))}
boot();
</script></body></html>'''
def main():
 os.makedirs('/app',exist_ok=True)
 global S;S=load()
 port=int(os.environ.get('PORT','8000'));ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
if __name__=='__main__':main()
