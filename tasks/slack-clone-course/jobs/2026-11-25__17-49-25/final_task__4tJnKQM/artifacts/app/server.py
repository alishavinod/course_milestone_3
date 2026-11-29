#!/usr/bin/env python3
import os,sys,json,socket,sqlite3,secrets,hashlib,re,datetime,threading,base64,struct,queue,cgi,io
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlparse,parse_qs,unquote
DB='/app/data/huddle.sqlite3'
os.makedirs('/app/data',exist_ok=True)
NODE=int(os.environ.get('NODE_ID','0'))
PORT=int(os.environ.get('PORT',8000))
lock=threading.RLock()
def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,timeout=30,check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c
def init():
    with lock:
      c=db()
      c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
      CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
      CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
      CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
      CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
      CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
      CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
      CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,UNIQUE(message_id,user_id,emoji));
      CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
      CREATE TABLE IF NOT EXISTS events(channel_id INTEGER,event_id INTEGER,kind TEXT,message_id INTEGER,data TEXT,PRIMARY KEY(channel_id,event_id));
      CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,data BLOB,created_at TEXT);
      CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,expires_at TEXT);
      CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER,PRIMARY KEY(message_id,file_id));
      CREATE TABLE IF NOT EXISTS read_state(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
      CREATE TABLE IF NOT EXISTS groups_(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle));''')
      c.commit();c.close()
init()
def user_obj(r):
 return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def token_user(h):
 t=h.headers.get('Authorization','')
 if not t.startswith('Bearer '): return None
 c=db(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(t[7:],)).fetchone(); c.close(); return r
def body(h):
 n=int(h.headers.get('Content-Length','0') or 0)
 try:return json.loads(h.rfile.read(n) or b'{}')
 except:return {}
def send(h,status,obj,headers=None):
 b=json.dumps(obj,separators=(',',':')).encode();h.send_response(status);h.send_header('Content-Type','application/json');h.send_header('Content-Length',str(len(b)))
 for k,v in (headers or {}).items():h.send_header(k,v)
 h.end_headers();h.wfile.write(b)
def err(h,s,msg):send(h,s,{'error':msg})
def auth(h):
 u=token_user(h)
 if not u: err(h,401,'unauthorized')
 return u
def ws_frame(obj):
 b=json.dumps(obj,separators=(',',':')).encode()
 n=len(b)
 if n<126: head=bytes([0x81,n])
 elif n<65536: head=bytes([0x81,126])+struct.pack('!H',n)
 else: head=bytes([0x81,127])+struct.pack('!Q',n)
 return head+b
def ws_read(sock):
 h=sock.recv(2)
 if len(h)<2:return None
 fin,masked=h[0]&128,h[1]&128;n=h[1]&127
 if n==126:n=struct.unpack('!H',sock.recv(2))[0]
 elif n==127:n=struct.unpack('!Q',sock.recv(8))[0]
 mask=sock.recv(4) if masked else b''
 data=b''
 while len(data)<n:
  x=sock.recv(n-len(data))
  if not x:return None
  data+=x
 if masked:data=bytes(v^mask[i%4] for i,v in enumerate(data))
 if h[0]&15==8:return None
 return json.loads(data.decode())
def ws_send(sock,obj):
 try:sock.sendall(ws_frame(obj));return True
 except:return False
def channel_event(c,e):
 r=c.execute('SELECT * FROM messages WHERE id=?',(e['message_id'],)).fetchone() if e['message_id'] else None
 out={'type':e['kind'],'event_id':e['event_id'],'channel_id':e['channel_id']}
 if r: out['message']=msg_obj(c,r)
 return out
def channel_obj(r):
 return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
def msg_obj(c,r):
 a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
 reactions=[]
 for x in c.execute('SELECT emoji,COUNT(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)):
  ids=[z[0] for z in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(r['id'],x['emoji']))]
  reactions.append({'emoji':x['emoji'],'count':x['n'],'user_ids':ids})
 replies=c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
 return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':user_obj(a),'body':r['body'],'parent_id':r['parent_id'],'reply_count':replies,'created_at':r['created_at'],'edited_at':r['edited_at'],'files':[dict(x) for x in c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()],'reactions':reactions,'mentions':[z[0] for z in c.execute('SELECT id FROM users WHERE id!=? AND username IN ('+','.join('?'*len(re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',r['body'])))+')',(r['author_id'],)+tuple(re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',r['body']))).fetchall()] if re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',r['body']) else [],'event_id':r['event_id']}
class H(BaseHTTPRequestHandler):
 protocol_version='HTTP/1.1'
 def log_message(self,*x):pass
 def do_GET(self): self.route('GET')
 def do_POST(self): self.route('POST')
 def do_PATCH(self): self.route('PATCH')
 def do_DELETE(self): self.route('DELETE')
 def route(self,method):
  p=urlparse(self.path); path=unquote(p.path); q=parse_qs(p.query); c=db()
  if path=='/api/ws' and method=='GET':
   tok=q.get('token',[''])[0]
   if tok.startswith('Bearer '):tok=tok[7:]
   ur=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone()
   if not ur:
    return err(self,401,'unauthorized')
   key=self.headers.get('Sec-WebSocket-Key')
   if not key:return err(self,400,'websocket upgrade required')
   import base64 as _b
   accept=_b.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
   self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
   sock=self.connection;sock.settimeout(.15); subs={}
   try:
    while True:
     try:
      req=ws_read(sock)
      if req:
       typ=req.get('type'); cid=int(req.get('channel_id',0))
       if typ=='subscribe':
        head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0];subs[cid]=head;ws_send(sock,{'type':'subscribed','channel_id':cid,'head_event_id':head})
       elif typ=='resume':
        since=int(req.get('since_event_id',0)); earliest=c.execute('SELECT MIN(event_id) FROM events WHERE channel_id=?',(cid,)).fetchone()[0] or 0
        head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(cid,)).fetchone()[0]
        if earliest and since<earliest-1:ws_send(sock,{'type':'resume.gap','channel_id':cid,'earliest_event_id':earliest})
        else:
         for ev in c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)): ws_send(sock,channel_event(c,ev))
        subs[cid]=head;ws_send(sock,{'type':'resumed','channel_id':cid,'head_event_id':head})
     except socket.timeout:pass
     except (ValueError,KeyError):pass
     for cid,last in list(subs.items()):
      for ev in c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)):
       if not ws_send(sock,channel_event(c,ev)):return
       subs[cid]=ev['event_id']
     c.commit()
   finally:c.close()
   return

  if path=='/api/health': return send(self,200,{'status':'ok','node_id':NODE})
  if path=='/':
   html=base64.b64decode('PCFkb2N0eXBlIGh0bWw+PGh0bWw+PGhlYWQ+PG1ldGEgY2hhcnNldD0idXRmLTgiPjx0aXRsZT5IdWRkbGU8L3RpdGxlPjxzdHlsZT4KKntib3gtc2l6aW5nOmJvcmRlci1ib3h9Ym9keXttYXJnaW46MDtmb250OjE0cHggQXJpYWw7Y29sb3I6IzI1MzEzYn1idXR0b257Ym9yZGVyOjA7Ym9yZGVyLXJhZGl1czo0cHg7cGFkZGluZzo5cHggMTNweDtjb2xvcjojZmZmO2N1cnNvcjpwb2ludGVyfVtkYXRhLWJ1dHRvbi1yb2xlPXByaW1hcnlde2JhY2tncm91bmQ6IzAwN2E1YTtjb2xvcjojZmZmfVtkYXRhLWJ1dHRvbi1yb2xlPWRhbmdlcl17YmFja2dyb3VuZDojZTAxZTVhO2NvbG9yOiNmZmZ9W2RhdGEtYnV0dG9uLXJvbGU9c2Vjb25kYXJ5XXtiYWNrZ3JvdW5kOiMxMjY0YTM7Y29sb3I6I2ZmZn1pbnB1dCxzZWxlY3R7cGFkZGluZzo5cHg7Ym9yZGVyOjFweCBzb2xpZCAjYmJiO2JvcmRlci1yYWRpdXM6NHB4fS5lcnJvcntjb2xvcjojZDIyO21hcmdpbjo4cHh9LmFwcHtkaXNwbGF5Om5vbmU7aGVpZ2h0OjEwMHZoO2dyaWQtdGVtcGxhdGUtY29sdW1uczoyNDBweCAxZnIgMzIwcHh9LnNpZGViYXJ7YmFja2dyb3VuZDojM2YwZTQwO2NvbG9yOndoaXRlO3BhZGRpbmc6MTZweDtvdmVyZmxvdzphdXRvfS5jaGFubmVse3BhZGRpbmc6OXB4O2N1cnNvcjpwb2ludGVyfS5jaGFubmVsOmhvdmVye2JhY2tncm91bmQ6IzY0MjU2NX0ubWFpbntkaXNwbGF5OmZsZXg7ZmxleC1kaXJlY3Rpb246Y29sdW1ufS5oZWFkZXJ7cGFkZGluZzoxOHB4O2JvcmRlci1ib3R0b206MXB4IHNvbGlkICNkZGR9Lm1lc3NhZ2Vze2ZsZXg6MTtvdmVyZmxvdzphdXRvO3BhZGRpbmc6MThweH0ubXNne3BhZGRpbmc6MTJweDtib3JkZXItYm90dG9tOjFweCBzb2xpZCAjZWVlfS5tZXRhe2NvbG9yOiM2ODczN2Q7Zm9udC1zaXplOjEycHh9LmJvZHl7bWFyZ2luOjdweCAwfS5jb21wb3NlcntkaXNwbGF5OmZsZXg7Z2FwOjhweDtwYWRkaW5nOjE0cHg7Ym9yZGVyLXRvcDoxcHggc29saWQgI2RkZH0uY29tcG9zZXIgaW5wdXR7ZmxleDoxfS50aHJlYWR7ZGlzcGxheTpub25lO2JvcmRlci1sZWZ0OjFweCBzb2xpZCAjZGRkO3BhZGRpbmc6MThweH0udGhyZWFkLm9wZW57ZGlzcGxheTpibG9ja30ubW9kYWx7ZGlzcGxheTpub25lO3Bvc2l0aW9uOmZpeGVkO2luc2V0OjA7YmFja2dyb3VuZDojMDAwODthbGlnbi1pdGVtczpjZW50ZXI7anVzdGlmeS1jb250ZW50OmNlbnRlcn0ubW9kYWw+ZGl2e2JhY2tncm91bmQ6d2hpdGU7cGFkZGluZzoyNHB4O3dpZHRoOjM4MHB4fS5lbXB0eXt0ZXh0LWFsaWduOmNlbnRlcjttYXJnaW46ODBweDtjb2xvcjojNjg3MzdkfQo8L3N0eWxlPjwvaGVhZD48Ym9keT4KPGRpdiBpZD0iYXV0aC1tb2RhbCI+PGZvcm0gY2xhc3M9ImF1dGhib3giIGRhdGEtdGVzdGlkPSJhdXRoLWZvcm0iPjxoMT5IdWRkbGU8L2gxPjxpbnB1dCBuYW1lPSJ1c2VybmFtZSIgcGxhY2Vob2xkZXI9IlVzZXJuYW1lIiByZXF1aXJlZD48aW5wdXQgbmFtZT0icGFzc3dvcmQiIHR5cGU9InBhc3N3b3JkIiBwbGFjZWhvbGRlcj0iUGFzc3dvcmQiIHJlcXVpcmVkPjxpbnB1dCBuYW1lPSJkaXNwbGF5X25hbWUiIHBsYWNlaG9sZGVyPSJEaXNwbGF5IG5hbWUiPjxkaXYgaWQ9ImF1dGgtZXJyb3IiIGNsYXNzPSJlcnJvciI+PC9kaXY+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iYXV0aC1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPkxvZyBpbjwvYnV0dG9uPjxidXR0b24gdHlwZT0iYnV0dG9uIiBkYXRhLXRlc3RpZD0iYXV0aC10b2dnbGUiIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+U2lnbiB1cDwvYnV0dG9uPjwvZm9ybT48L2Rpdj4KPGRpdiBjbGFzcz0iYXBwIiBpZD0iYXBwIj48YXNpZGUgY2xhc3M9InNpZGViYXIiPjxoMiBkYXRhLXRlc3RpZD0id29ya3NwYWNlLWhlYWRlciI+SHVkZGxlPC9oMj48ZGl2IGRhdGEtdGVzdGlkPSJjdXJyZW50LXVzZXIiPjwvZGl2PjxidXR0b24gZGF0YS10ZXN0aWQ9Im5ldy1jaGFubmVsLWJ0biIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij4rIENoYW5uZWw8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJ3b3Jrc3BhY2Utc2V0dGluZ3MtYnRuIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPldvcmtzcGFjZTwvYnV0dG9uPjxidXR0b24gZGF0YS10ZXN0aWQ9ImxvZ291dC1idG4iIGRhdGEtYnV0dG9uLXJvbGU9ImRhbmdlciI+TG9nIG91dDwvYnV0dG9uPjxoMz5DaGFubmVsczwvaDM+PGRpdiBkYXRhLXRlc3RpZD0iY2hhbm5lbC1saXN0Ij48L2Rpdj48ZGl2IGRhdGEtdGVzdGlkPSJkbXMtbGlzdCI+PC9kaXY+PC9hc2lkZT48bWFpbiBjbGFzcz0ibWFpbiI+PGhlYWRlciBjbGFzcz0iaGVhZGVyIj48YnV0dG9uIGRhdGEtdGVzdGlkPSJjaGFubmVsLXNldHRpbmdzLWJ0biIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5TZXR0aW5nczwvYnV0dG9uPjxoMiBkYXRhLXRlc3RpZD0iY2hhbm5lbC10aXRsZSI+V2VsY29tZTwvaDI+PGRpdiBkYXRhLXRlc3RpZD0iY2hhbm5lbC10b3BpYyI+PC9kaXY+PC9oZWFkZXI+PGRpdiBjbGFzcz0ibWVzc2FnZXMiIGRhdGEtdGVzdGlkPSJtZXNzYWdlLWxpc3QiPjxkaXYgY2xhc3M9ImVtcHR5Ij5TZWxlY3QgYSBjaGFubmVsIHRvIHN0YXJ0IGNoYXR0aW5nLjwvZGl2PjwvZGl2Pjxmb3JtIGNsYXNzPSJjb21wb3NlciIgaWQ9ImNvbXBvc2VyIj48aW5wdXQgZGF0YS10ZXN0aWQ9Im1lc3NhZ2UtaW5wdXQiIG5hbWU9Im1lc3NhZ2UiIHBsYWNlaG9sZGVyPSJXcml0ZSBhIG1lc3NhZ2UiPjxidXR0b24gZGF0YS10ZXN0aWQ9InNlbmQtYnRuIiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5TZW5kPC9idXR0b24+PC9mb3JtPjwvbWFpbj48YXNpZGUgY2xhc3M9InRocmVhZCIgZGF0YS10ZXN0aWQ9InRocmVhZC1wYW5lbCI+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY2xvc2UtdGhyZWFkIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPkNsb3NlPC9idXR0b24+PGgzPlRocmVhZDwvaDM+PGRpdiBpZD0idGhyZWFkLWNvbnRlbnQiPjwvZGl2Pjxmb3JtIGlkPSJ0aHJlYWQtZm9ybSI+PGlucHV0IGRhdGEtdGVzdGlkPSJ0aHJlYWQtaW5wdXQiPjxidXR0b24gZGF0YS10ZXN0aWQ9InRocmVhZC1zZW5kIiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5SZXBseTwvYnV0dG9uPjwvZm9ybT48L2FzaWRlPjwvZGl2Pgo8ZGl2IGNsYXNzPSJtb2RhbCIgaWQ9ImNyZWF0ZS1jaGFubmVsLW1vZGFsIj48ZGl2Pjxmb3JtIGRhdGEtdGVzdGlkPSJjcmVhdGUtY2hhbm5lbC1mb3JtIj48aW5wdXQgbmFtZT0ibmFtZSIgcmVxdWlyZWQ+PGlucHV0IG5hbWU9InRvcGljIj48bGFiZWw+PGlucHV0IHR5cGU9ImNoZWNrYm94IiBuYW1lPSJpc19wcml2YXRlIiBkYXRhLXRlc3RpZD0iY3JlYXRlLWNoYW5uZWwtcHJpdmF0ZSI+IFByaXZhdGU8L2xhYmVsPjxkaXYgaWQ9ImNoYW5uZWwtZXJyb3IiIGNsYXNzPSJlcnJvciI+PC9kaXY+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY3JlYXRlLWNoYW5uZWwtc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5DcmVhdGU8L2J1dHRvbj48YnV0dG9uIHR5cGU9ImJ1dHRvbiIgZGF0YS10ZXN0aWQ9ImNyZWF0ZS1jaGFubmVsLWNhbmNlbCIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5DYW5jZWw8L2J1dHRvbj48L2Zvcm0+PC9kaXY+PC9kaXY+CjxkaXYgY2xhc3M9Im1vZGFsIiBpZD0id29ya3NwYWNlLXNldHRpbmdzLW1vZGFsIj48ZGl2PjxpbnB1dCBkYXRhLXRlc3RpZD0id29ya3NwYWNlLW5hbWUtaW5wdXQiPjxzZWxlY3QgZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1qb2luLW1vZGUiPjxvcHRpb24+b3Blbjwvb3B0aW9uPjxvcHRpb24+aW52aXRlX29ubHk8L29wdGlvbj48L3NlbGVjdD48YnV0dG9uIGRhdGEtdGVzdGlkPSJ3b3Jrc3BhY2UtZ2VuZXJhbC1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPlNhdmU8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJ3b3Jrc3BhY2Utc2V0dGluZ3MtY2xvc2UiIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+Q2xvc2U8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJzZXR0aW5ncy10YWItbWVtYmVycyI+TWVtYmVyczwvYnV0dG9uPjxidXR0b24gZGF0YS10ZXN0aWQ9InNldHRpbmdzLXRhYi1pbnZpdGF0aW9ucyI+SW52aXRhdGlvbnM8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJzZXR0aW5ncy10YWItZ2VuZXJhbCI+R2VuZXJhbDwvYnV0dG9uPjxkaXYgZGF0YS10ZXN0aWQ9InNldHRpbmdzLXBhbmUtbWVtYmVycyI+PC9kaXY+PGRpdiBkYXRhLXRlc3RpZD0ic2V0dGluZ3MtcGFuZS1pbnZpdGF0aW9ucyI+PC9kaXY+PGRpdiBkYXRhLXRlc3RpZD0ic2V0dGluZ3MtcGFuZS1nZW5lcmFsIj48L2Rpdj48YnV0dG9uIGRhdGEtdGVzdGlkPSJjcmVhdGUtaW52aXRhdGlvbi1idG4iIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+SW52aXRlPC9idXR0b24+PC9kaXY+PC9kaXY+CjxkaXYgY2xhc3M9Im1vZGFsIiBpZD0iY2hhbm5lbC1zZXR0aW5ncy1tb2RhbCI+PGRpdj48aDMgZGF0YS10ZXN0aWQ9ImNoYW5uZWwtc2V0dGluZ3MtdGl0bGUiPkNoYW5uZWwgc2V0dGluZ3M8L2gzPjxpbnB1dCBkYXRhLXRlc3RpZD0iY2hhbm5lbC10b3BpYy1pbnB1dCI+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY2hhbm5lbC10b3BpYy1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPlNhdmUgdG9waWM8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJhcmNoaXZlLWNoYW5uZWwtYnRuIiBkYXRhLWJ1dHRvbi1yb2xlPSJkYW5nZXIiPkFyY2hpdmU8L2J1dHRvbj48YnV0dG9uIGRhdGEtdGVzdGlkPSJ1bmFyY2hpdmUtY2hhbm5lbC1idG4iIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+VW5hcmNoaXZlPC9idXR0b24+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY2hhbm5lbC1zZXR0aW5ncy1jbG9zZSIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5DbG9zZTwvYnV0dG9uPjxkaXYgZGF0YS10ZXN0aWQ9ImNoYW5uZWwtbWVtYmVycy1saXN0Ij48L2Rpdj48Zm9ybSBkYXRhLXRlc3RpZD0iY2hhbm5lbC1hZGQtbWVtYmVyLWZvcm0iPjxpbnB1dCBkYXRhLXRlc3RpZD0iY2hhbm5lbC1hZGQtbWVtYmVyLWlucHV0Ij48YnV0dG9uIGRhdGEtdGVzdGlkPSJjaGFubmVsLWFkZC1tZW1iZXItc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5BZGQ8L2J1dHRvbj48L2Zvcm0+PC9kaXY+PC9kaXY+CjxkaXYgY2xhc3M9Im1vZGFsIiBpZD0iY3JlYXRlLWludml0YXRpb24tZm9ybSI+PGRpdj48Zm9ybT48aW5wdXQgbmFtZT0iaW52aXRlZF91c2VybmFtZSI+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY3JlYXRlLWludml0YXRpb24tc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5DcmVhdGU8L2J1dHRvbj48L2Zvcm0+PGRpdiBkYXRhLXRlc3RpZD0iaW52aXRhdGlvbnMtbGlzdCI+PC9kaXY+PHNwYW4gZGF0YS10ZXN0aWQ9Imludml0YXRpb24tY29kZSI+PC9zcGFuPjwvZGl2PjwvZGl2Pgo8c2NyaXB0PgpsZXQgdG9rZW49bG9jYWxTdG9yYWdlLmdldEl0ZW0oJ2h1ZGRsZS50b2tlbicpfHxuZXcgVVJMU2VhcmNoUGFyYW1zKGxvY2F0aW9uLnNlYXJjaCkuZ2V0KCd0b2tlbicpLHNpZ251cD1mYWxzZSx3cyxjaGFubmVsOwpjb25zdCAkPXM9PmRvY3VtZW50LnF1ZXJ5U2VsZWN0b3IocyksIGFwaT1hc3luYyhwLG89e30pPT57by5oZWFkZXJzPU9iamVjdC5hc3NpZ24oeydDb250ZW50LVR5cGUnOidhcHBsaWNhdGlvbi9qc29uJ30sby5oZWFkZXJzfHx7fSx0b2tlbj97J0F1dGhvcml6YXRpb24nOidCZWFyZXIgJyt0b2tlbn06e30pO2xldCByPWF3YWl0IGZldGNoKCcvYXBpJytwLG8pLHg9YXdhaXQgci5qc29uKCkuY2F0Y2goKCk9Pih7fSkpO2lmKCFyLm9rKXRocm93IEVycm9yKHguZXJyb3J8fCdSZXF1ZXN0IGZhaWxlZCcpO3JldHVybiB4fTsKY29uc3QgZXNjPXg9PlN0cmluZyh4KS5yZXBsYWNlKC9bJjw+XS9nLGM9Pih7JyYnOicmYW1wOycsJzwnOicmbHQ7JywnPic6JyZndDsnfVtjXSkpOwphc3luYyBmdW5jdGlvbiBib290KCl7dHJ5e2xldCBtZT1hd2FpdCBhcGkoJy9hdXRoL21lJyk7JCgnI2F1dGgtbW9kYWwnKS5zdHlsZS5kaXNwbGF5PSdub25lJzskKCcjYXBwJykuc3R5bGUuZGlzcGxheT0nZ3JpZCc7JCgnW2RhdGEtdGVzdGlkPWN1cnJlbnQtdXNlcl0nKS50ZXh0Q29udGVudD1tZS51c2VyLmRpc3BsYXlfbmFtZTtsZXQgej1hd2FpdCBhcGkoJy93b3Jrc3BhY2VzJyk7aWYoei53b3Jrc3BhY2VzWzBdKXt3cz1hd2FpdCBhcGkoJy93b3Jrc3BhY2VzLycrei53b3Jrc3BhY2VzWzBdLnNsdWcpO2RyYXdDaGFubmVscygpO2lmKHdzLmNoYW5uZWxzWzBdKXNlbGVjdCh3cy5jaGFubmVsc1swXSl9fWNhdGNoKGUpe3Rva2VuPW51bGw7bG9jYWxTdG9yYWdlLnJlbW92ZUl0ZW0oJ2h1ZGRsZS50b2tlbicpfX0KZnVuY3Rpb24gZHJhd0NoYW5uZWxzKCl7JCgnW2RhdGEtdGVzdGlkPWNoYW5uZWwtbGlzdF0nKS5pbm5lckhUTUw9KHdzLmNoYW5uZWxzfHxbXSkubWFwKGM9Pic8ZGl2IGNsYXNzPSJjaGFubmVsIiBkYXRhLXRlc3RpZD0iY2hhbm5lbC1lbnRyeSIgZGF0YS1jaGFubmVsLWlkPSInK2MuaWQrJyIgZGF0YS1jaGFubmVsLW5hbWU9IicrZXNjKGMubmFtZSkrJyI+IyAnK2VzYyhjLm5hbWUpKyc8L2Rpdj4nKS5qb2luKCcnKTtkb2N1bWVudC5xdWVyeVNlbGVjdG9yQWxsKCcuY2hhbm5lbCcpLmZvckVhY2goeD0+eC5vbmNsaWNrPSgpPT5zZWxlY3Qod3MuY2hhbm5lbHMuZmluZChjPT5jLmlkPT14LmRhdGFzZXQuY2hhbm5lbElkKSkpfQphc3luYyBmdW5jdGlvbiBzZWxlY3QoYyl7Y2hhbm5lbD1jOyQoJ1tkYXRhLXRlc3RpZD1jaGFubmVsLXRpdGxlXScpLnRleHRDb250ZW50PScjICcrYy5uYW1lOyQoJ1tkYXRhLXRlc3RpZD1jaGFubmVsLXRvcGljXScpLnRleHRDb250ZW50PWMudG9waWN8fCcnO2xldCB6PWF3YWl0IGFwaSgnL2NoYW5uZWxzLycrYy5pZCsnL21lc3NhZ2VzJyksbD0kKCdbZGF0YS10ZXN0aWQ9bWVzc2FnZS1saXN0XScpO2wuaW5uZXJIVE1MPXoubWVzc2FnZXMubGVuZ3RoP3oubWVzc2FnZXMucmV2ZXJzZSgpLm1hcChtPT4nPGFydGljbGUgY2xhc3M9Im1zZyIgZGF0YS10ZXN0aWQ9Im1lc3NhZ2UiIGRhdGEtaWQ9IicrbS5pZCsnIj48Yj4nK2VzYyhtLmF1dGhvci5kaXNwbGF5X25hbWUpKyc8L2I+IDxzcGFuIGNsYXNzPSJtZXRhIj4nK25ldyBEYXRlKG0uY3JlYXRlZF9hdCkudG9Mb2NhbGVTdHJpbmcoKSsobS5lZGl0ZWRfYXQ/JyBlZGl0ZWQnOicnKSsnPC9zcGFuPjxkaXYgY2xhc3M9ImJvZHkiIGRhdGEtdGVzdGlkPSJtZXNzYWdlLWJvZHkiPicrZXNjKG0uYm9keSkrJzwvZGl2PjxzcGFuIGNsYXNzPSJyZWFjdGlvbnMiPicrKG0ucmVhY3Rpb25zfHxbXSkubWFwKHI9Pic8c3BhbiBjbGFzcz0icmVhY3Rpb24iIGRhdGEtdGVzdGlkPSJyZWFjdGlvbi1jaGlwIj4nK2VzYyhyLmVtb2ppKSsnICcrci5jb3VudCsnPC9zcGFuPicpLmpvaW4oJycpKyc8L3NwYW4+PGJ1dHRvbiBjbGFzcz0idGhyZWFkYnRuIiBkYXRhLXRlc3RpZD0ib3Blbi10aHJlYWQtYnRuIj4nK20ucmVwbHlfY291bnQrJyByZXBsaWVzPC9idXR0b24+PGJ1dHRvbiBjbGFzcz0iZWRpdCIgZGF0YS10ZXN0aWQ9ImVkaXQtbWVzc2FnZSI+RWRpdDwvYnV0dG9uPjxidXR0b24gY2xhc3M9ImRlbGV0ZSIgZGF0YS10ZXN0aWQ9ImRlbGV0ZS1tZXNzYWdlIj5EZWxldGU8L2J1dHRvbj48YnV0dG9uIGNsYXNzPSJyZWFjdCIgZGF0YS10ZXN0aWQ9InJlYWN0aW9uLWJ1dHRvbiI+8J+YijwvYnV0dG9uPjwvYXJ0aWNsZT4nKS5qb2luKCcnKTonPGRpdiBjbGFzcz0iZW1wdHkiPk5vIG1lc3NhZ2VzIHlldC4gQmUgdGhlIGZpcnN0IHRvIHNheSBoZWxsbyE8L2Rpdj4nO2RvY3VtZW50LnF1ZXJ5U2VsZWN0b3JBbGwoJy50aHJlYWRidG4nKS5mb3JFYWNoKGI9PmIub25jbGljaz0oKT0+b3BlblRocmVhZChiLnBhcmVudE5vZGUuZGF0YXNldC5pZCkpO2RvY3VtZW50LnF1ZXJ5U2VsZWN0b3JBbGwoJy5lZGl0JykuZm9yRWFjaChiPT5iLm9uY2xpY2s9YXN5bmMoKT0+e2xldCB2PXByb21wdCgnRWRpdCBtZXNzYWdlJyxiLnBhcmVudE5vZGUucXVlcnlTZWxlY3RvcignLmJvZHknKS50ZXh0Q29udGVudCk7aWYodiYmdi50cmltKCkpe2F3YWl0IGFwaSgnL21lc3NhZ2VzLycrYi5wYXJlbnROb2RlLmRhdGFzZXQuaWQse21ldGhvZDonUEFUQ0gnLGJvZHk6SlNPTi5zdHJpbmdpZnkoe2JvZHk6dn0pfSk7c2VsZWN0KGNoYW5uZWwpfX0pO2RvY3VtZW50LnF1ZXJ5U2VsZWN0b3JBbGwoJy5kZWxldGUnKS5mb3JFYWNoKGI9PmIub25jbGljaz1hc3luYygpPT57YXdhaXQgYXBpKCcvbWVzc2FnZXMvJytiLnBhcmVudE5vZGUuZGF0YXNldC5pZCx7bWV0aG9kOidERUxFVEUnfSk7c2VsZWN0KGNoYW5uZWwpfSk7ZG9jdW1lbnQucXVlcnlTZWxlY3RvckFsbCgnLnJlYWN0JykuZm9yRWFjaChiPT5iLm9uY2xpY2s9KCk9PntsZXQgcD1kb2N1bWVudC5jcmVhdGVFbGVtZW50KCdzcGFuJyk7cC5kYXRhc2V0LnRlc3RpZD0nZW1vamktcGlja2VyJztbJ/CfkY0nLCfinaTvuI8nLCfwn5iCJ10uZm9yRWFjaChlPT57bGV0IHE9ZG9jdW1lbnQuY3JlYXRlRWxlbWVudCgnYnV0dG9uJyk7cS5kYXRhc2V0LnRlc3RpZD0nZW1vamktb3B0aW9uJztxLnRleHRDb250ZW50PWU7cS5vbmNsaWNrPWFzeW5jKCk9Pnthd2FpdCBhcGkoJy9tZXNzYWdlcy8nK2IucGFyZW50Tm9kZS5kYXRhc2V0LmlkKycvcmVhY3Rpb25zJyx7bWV0aG9kOidQT1NUJyxib2R5OkpTT04uc3RyaW5naWZ5KHtlbW9qaTplfSl9KTtzZWxlY3QoY2hhbm5lbCl9O3AuYXBwZW5kKHEpfSk7Yi5hZnRlcihwKX0pfQphc3luYyBmdW5jdGlvbiBvcGVuVGhyZWFkKGlkKXtsZXQgej1hd2FpdCBhcGkoJy9tZXNzYWdlcy8nK2lkKycvcmVwbGllcycpOyQoJyN0aHJlYWQtY29udGVudCcpLmlubmVySFRNTD16LnJlcGxpZXMubWFwKG09Pic8ZGl2PicrZXNjKG0uYm9keSkrJzwvZGl2PicpLmpvaW4oJycpOyQoJy50aHJlYWQnKS5jbGFzc0xpc3QuYWRkKCdvcGVuJyk7JCgnI3RocmVhZC1mb3JtJykuZGF0YXNldC5wYXJlbnQ9aWR9CiQoJ1tkYXRhLXRlc3RpZD1hdXRoLWZvcm1dJykub25zdWJtaXQ9YXN5bmMgZT0+e2UucHJldmVudERlZmF1bHQoKTtsZXQgZj1uZXcgRm9ybURhdGEoZS50YXJnZXQpO3RyeXtsZXQgej1hd2FpdCBhcGkoc2lnbnVwPycvYXV0aC9yZWdpc3Rlcic6Jy9hdXRoL2xvZ2luJyx7bWV0aG9kOidQT1NUJyxib2R5OkpTT04uc3RyaW5naWZ5KHt1c2VybmFtZTpmLmdldCgndXNlcm5hbWUnKSxwYXNzd29yZDpmLmdldCgncGFzc3dvcmQnKSxkaXNwbGF5X25hbWU6Zi5nZXQoJ2Rpc3BsYXlfbmFtZScpfSl9KTt0b2tlbj16LnRva2VuO2xvY2FsU3RvcmFnZS5zZXRJdGVtKCdodWRkbGUudG9rZW4nLHRva2VuKTtib290KCl9Y2F0Y2goeCl7JCgnI2F1dGgtZXJyb3InKS50ZXh0Q29udGVudD14Lm1lc3NhZ2V9fTsKJCgnW2RhdGEtdGVzdGlkPWF1dGgtdG9nZ2xlXScpLm9uY2xpY2s9KCk9PntzaWdudXA9IXNpZ251cDskKCdbZGF0YS10ZXN0aWQ9YXV0aC1zdWJtaXRdJykudGV4dENvbnRlbnQ9c2lnbnVwPydTaWduIHVwJzonTG9nIGluJ307CiQoJyNjb21wb3NlcicpLm9uc3VibWl0PWFzeW5jIGU9PntlLnByZXZlbnREZWZhdWx0KCk7bGV0IGk9JCgnW2RhdGEtdGVzdGlkPW1lc3NhZ2UtaW5wdXRdJyk7aWYoIWkudmFsdWUudHJpbSgpKXtpLnNldEN1c3RvbVZhbGlkaXR5KCdNZXNzYWdlIGNhbm5vdCBiZSBibGFuaycpO2kucmVwb3J0VmFsaWRpdHkoKTtyZXR1cm59YXdhaXQgYXBpKCcvY2hhbm5lbHMvJytjaGFubmVsLmlkKycvbWVzc2FnZXMnLHttZXRob2Q6J1BPU1QnLGJvZHk6SlNPTi5zdHJpbmdpZnkoe2JvZHk6aS52YWx1ZX0pfSk7aS52YWx1ZT0nJztzZWxlY3QoY2hhbm5lbCl9OwokKCcjdGhyZWFkLWZvcm0nKS5vbnN1Ym1pdD1hc3luYyBlPT57ZS5wcmV2ZW50RGVmYXVsdCgpO2xldCBpPSQoJ1tkYXRhLXRlc3RpZD10aHJlYWQtaW5wdXRdJyk7aWYoaS52YWx1ZS50cmltKCkpe2F3YWl0IGFwaSgnL2NoYW5uZWxzLycrY2hhbm5lbC5pZCsnL21lc3NhZ2VzJyx7bWV0aG9kOidQT1NUJyxib2R5OkpTT04uc3RyaW5naWZ5KHtib2R5OmkudmFsdWUscGFyZW50X2lkOitlLnRhcmdldC5kYXRhc2V0LnBhcmVudH0pfSk7aS52YWx1ZT0nJztvcGVuVGhyZWFkKGUudGFyZ2V0LmRhdGFzZXQucGFyZW50KTtzZWxlY3QoY2hhbm5lbCl9fTsKJCgnW2RhdGEtdGVzdGlkPWNsb3NlLXRocmVhZF0nKS5vbmNsaWNrPSgpPT4kKCcudGhyZWFkJykuY2xhc3NMaXN0LnJlbW92ZSgnb3BlbicpOyQoJ1tkYXRhLXRlc3RpZD1sb2dvdXQtYnRuXScpLm9uY2xpY2s9KCk9Pntsb2NhbFN0b3JhZ2UucmVtb3ZlSXRlbSgnaHVkZGxlLnRva2VuJyk7bG9jYXRpb24ucmVsb2FkKCl9OyQoJ1tkYXRhLXRlc3RpZD1uZXctY2hhbm5lbC1idG5dJykub25jbGljaz0oKT0+JCgnI2NyZWF0ZS1jaGFubmVsLW1vZGFsJykuc3R5bGUuZGlzcGxheT0nZmxleCc7JCgnW2RhdGEtdGVzdGlkPWNyZWF0ZS1jaGFubmVsLWNhbmNlbF0nKS5vbmNsaWNrPSgpPT4kKCcjY3JlYXRlLWNoYW5uZWwtbW9kYWwnKS5zdHlsZS5kaXNwbGF5PSdub25lJzskKCdbZGF0YS10ZXN0aWQ9Y3JlYXRlLWNoYW5uZWwtZm9ybV0nKS5vbnN1Ym1pdD1hc3luYyBlPT57ZS5wcmV2ZW50RGVmYXVsdCgpO2xldCBmPW5ldyBGb3JtRGF0YShlLnRhcmdldCk7dHJ5e2xldCB6PWF3YWl0IGFwaSgnL3dvcmtzcGFjZXMvJyt3cy53b3Jrc3BhY2Uuc2x1ZysnL2NoYW5uZWxzJyx7bWV0aG9kOidQT1NUJyxib2R5OkpTT04uc3RyaW5naWZ5KHtuYW1lOmYuZ2V0KCduYW1lJyksdG9waWM6Zi5nZXQoJ3RvcGljJyksaXNfcHJpdmF0ZTpmLmdldCgnaXNfcHJpdmF0ZScpPT09J29uJ30pfSk7d3MuY2hhbm5lbHMucHVzaCh6LmNoYW5uZWwpO2RyYXdDaGFubmVscygpO3NlbGVjdCh6LmNoYW5uZWwpOyQoJyNjcmVhdGUtY2hhbm5lbC1tb2RhbCcpLnN0eWxlLmRpc3BsYXk9J25vbmUnfWNhdGNoKHgpeyQoJyNjaGFubmVsLWVycm9yJykudGV4dENvbnRlbnQ9eC5tZXNzYWdlfX07Ym9vdCgpOwo8L3NjcmlwdD48L2JvZHk+PC9odG1sPgo=').decode()
   b=html.encode();self.send_response(200);self.send_header('Content-Type','text/html');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b);return
  if path=='/api/auth/register' and method=='POST':
   x=body(self);u=x.get('username','');pw=x.get('password','')
   if set(x)-{'username','password','display_name'}: return err(self,400,'unexpected field')
   if not re.fullmatch(r'[A-Za-z0-9_]+',u) or len(pw)<8:return err(self,400,'invalid registration')
   try:
    cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(u,hashlib.sha256(pw.encode()).hexdigest(),x.get('display_name') or u));uid=cur.lastrowid;t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,uid));c.commit();r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone();return send(self,201,{'user':user_obj(r),'token':t})
   except sqlite3.IntegrityError:return err(self,409,'duplicate username')
  if path=='/api/auth/login' and method=='POST':
   x=body(self);r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(x.get('username'),hashlib.sha256(x.get('password','').encode()).hexdigest())).fetchone()
   if not r:return err(self,401,'invalid credentials')
   t=secrets.token_urlsafe(24);c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id']));c.commit();return send(self,200,{'user':user_obj(r),'token':t})
  u=auth(self)
  if not u:return
  if 'page' in q or 'offset' in q:return err(self,400,'offset pagination is not supported')
  if 'limit' in q:
   try: lim=int(q['limit'][0])
   except: return err(self,400,'invalid limit')
   if lim<1 or lim>200:return err(self,400,'invalid limit')
  if 'cursor' in q and q['cursor'] and not re.fullmatch(r'[A-Za-z0-9_-]+',q['cursor'][0]):return err(self,400,'invalid cursor')
  if path=='/api/auth/me':return send(self,200,{'user':user_obj(u)})
  m=re.fullmatch(r'/api/users/(\d+)',path)
  if m and method=='GET':
   r=c.execute('SELECT * FROM users WHERE id=?',(m.group(1),)).fetchone()
   if not r:return err(self,404,'user not found')
   return send(self,200,{'user':user_obj(r)})
  if path=='/api/users/me' and method=='PATCH':
   x=body(self);allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:x[k] for k in allowed if k in x}
   if any(len(str(v))>500 for v in vals.values()):return err(self,400,'field too long')
   if 'timezone' in vals and (not isinstance(vals['timezone'],str) or not re.fullmatch(r'(UTC|[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)',vals['timezone'])): return err(self,400,'invalid timezone')
   if vals:c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),u['id']));c.commit()
   return send(self,200,{'user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/members',path)
  if m and method=='GET':
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return err(self,404,'workspace')
   rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall()
   return send(self,200,{'members':[dict(x) for x in rows]})
  m=re.fullmatch(r'/api/workspaces/([^/]+)',path)
  if m and method=='PATCH':
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return err(self,404,'workspace')
   me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not me or me['role'] not in ('owner','admin'):return err(self,403,'forbidden')
   x=body(self)
   if 'join_mode' in x and x['join_mode'] not in ('open','invite_only'):return err(self,400,'invalid join mode')
   vals={k:x[k] for k in ('name','join_mode') if k in x}
   if vals:
    c.execute('UPDATE workspaces SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),w['id']));c.commit()
   return send(self,200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/members/(\d+)',path)
  if m and method=='PATCH':
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return err(self,404,'workspace')
   me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],m.group(2))).fetchone()
   if not target:return err(self,404,'member')
   role=body(self).get('role')
   if role not in ('owner','admin','member','guest'):return err(self,400,'invalid role')
   if role=='owner':return err(self,400,'use transfer')
   if target['role']=='owner' or m.group(2)==str(u['id']):return err(self,403,'forbidden')
   if not me or me['role'] not in ('owner','admin') or (me['role']=='admin' and target['role']=='admin'):return err(self,403,'forbidden')
   c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],m.group(2)));c.commit()
   return send(self,200,{'member':dict(c.execute('SELECT user_id,role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],m.group(2))).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/transfer_ownership',path)
  if m and method=='POST':
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); x=body(self)
   me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
   target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],x.get('new_owner_id'))).fetchone() if w else None
   if not w:return err(self,404,'workspace')
   if not me or me['role']!='owner':return err(self,403,'forbidden')
   if not target or target['role']!='admin':return err(self,400,'target must be admin')
   c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
   c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],x['new_owner_id']));c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(x['new_owner_id'],w['id']));c.commit()
   return send(self,200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/groups(?:/([^/]+))?',path)
  if m and method in ('GET','POST','PATCH','DELETE'):
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return err(self,404,'workspace')
   me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if not me:return err(self,403,'forbidden')
   handle=m.group(2)
   if method=='GET':
    rows=c.execute('SELECT * FROM groups_ WHERE workspace_id=?',(w['id'],)).fetchall()
    return send(self,200,{'groups':[{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':json.loads(x['user_ids'] or '[]')} for x in rows]})
   if method=='POST':
    x=body(self); h=x.get('handle','')
    if not re.fullmatch(r'[a-z0-9-]{2,32}',h):return err(self,400,'invalid handle')
    try:
     ids=x.get('user_ids',[]);cur=c.execute('INSERT INTO groups_(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],h,x.get('name',''),u['id'],json.dumps(ids)));c.commit()
     return send(self,201,{'group':{'id':cur.lastrowid,'handle':h,'name':x.get('name',''),'member_user_ids':ids}})
    except sqlite3.IntegrityError:return err(self,409,'duplicate group')
   g=c.execute('SELECT * FROM groups_ WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone()
   if not g:
    if method=='DELETE': return send(self,200,{'deleted':True})
    return err(self,404,'group')
   if g['creator_id']!=u['id'] and w['owner_id']!=u['id']:return err(self,403,'forbidden')
   if method=='DELETE':
    c.execute('DELETE FROM groups_ WHERE id=?',(g['id'],));c.commit();return send(self,200,{'deleted':True})
   x=body(self);ids=x.get('user_ids',json.loads(g['user_ids'] or '[]'));name=x.get('name',g['name'])
   c.execute('UPDATE groups_ SET name=?,user_ids=? WHERE id=?',(name,json.dumps(ids),g['id']));c.commit()
   return send(self,200,{'group':{'id':g['id'],'handle':g['handle'],'name':name,'member_user_ids':ids}})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations(?:/([^/]+))?',path)
  if m and method in ('GET','POST','DELETE'):
   w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not w:return err(self,404,'workspace')
   me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
   if method=='POST':
    if not me or me['role'] not in ('owner','admin'):return err(self,403,'forbidden')
    x=body(self); code=secrets.token_urlsafe(12); target=x.get('invited_user_id')
    if not target and x.get('invited_username'):
     z=c.execute('SELECT id FROM users WHERE username=?',(x['invited_username'],)).fetchone();target=z['id'] if z else None
    exp=(datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(seconds=int(x.get('expires_in_seconds',86400)))).isoformat()
    c.execute('INSERT INTO invitations(code,workspace_id,invited_user_id,max_uses,expires_at) VALUES(?,?,?,?,?)',(code,w['id'],target,int(x.get('max_uses',1)),exp));c.commit()
    return send(self,201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'max_uses':int(x.get('max_uses',1)),'uses':0,'expires_at':exp}})
   if not me or me['role'] not in ('owner','admin'):return err(self,403,'forbidden')
   if method=='GET':
    rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND uses<max_uses',(w['id'],)).fetchall();return send(self,200,{'invitations':[dict(x) for x in rows]})
   code=m.group(2);c.execute('DELETE FROM invitations WHERE workspace_id=? AND code=?',(w['id'],code));c.commit();return send(self,200,{'deleted':True})
  m=re.fullmatch(r'/api/invitations/([^/]+)/accept',path)
  if m and method=='POST':
   inv=c.execute('SELECT * FROM invitations WHERE code=?',(m.group(1),)).fetchone()
   if not inv or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<now()):return err(self,404,'invitation')
   if inv['invited_user_id'] and inv['invited_user_id']!=u['id']:return err(self,403,'targeted invitation')
   c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(inv['code'],));c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'));c.commit()
   return send(self,200,{'invitation':dict(c.execute('SELECT * FROM invitations WHERE code=?',(inv['code'],)).fetchone())})
  if path=='/api/search' and method=='GET':
   term=q.get('q',[''])[0]
   if not term:return send(self,200,{'results':[],'next_cursor':None})
   rows=c.execute('SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id WHERE cm.user_id=? AND m.deleted=0 AND m.body LIKE ? ORDER BY m.id DESC LIMIT 200',(u['id'],'%'+term+'%')).fetchall()
   return send(self,200,{'results':[msg_obj(c,x) for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/channels/(\d+)/read',path)
  if m and method in ('GET','POST'):
   ch=c.execute('SELECT id FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   row=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
   current=row['last_read_event_id'] if row else 0
   if method=='POST':
    requested=body(self).get('last_read_event_id',0)
    if not isinstance(requested,int):return err(self,400,'invalid event id')
    if requested>current:
     c.execute('INSERT INTO read_state(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(u['id'],ch['id'],requested));c.commit();current=requested
   unread=c.execute('SELECT COUNT(*) FROM messages WHERE channel_id=? AND deleted=0 AND event_id>?',(ch['id'],current)).fetchone()[0]
   state={'channel_id':ch['id'],'last_read_event_id':current,'unread_count':unread,'mention_count':0}
   return send(self,200,{'read_state':state})
  if path=='/api/dms' and method=='POST':
   x=body(self); other=x.get('user_id')
   if not c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone():return err(self,404,'user')
   ids=sorted([u['id'],int(other)]); name='dm:'+':'.join(map(str,ids))
   ch=c.execute('SELECT * FROM channels WHERE name=? AND is_dm=1',(name,)).fetchone()
   if not ch:
    cur=c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,name)); cid=cur.lastrowid
    c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,int(other)));c.commit()
   else: cid=ch['id']
   return send(self,200,{'channel_id':cid})
  if path=='/api/files' and method=='POST':
   length=int(self.headers.get('Content-Length','0') or 0)
   if length>10*1024*1024+1024:return err(self,413,'file too large')
   raw=self.rfile.read(length); ct=self.headers.get('Content-Type','')
   m=re.search(r'boundary=(?:"([^"]+)"|([^;]+))',ct)
   if not m:return err(self,400,'multipart required')
   boundary=(m.group(1) or m.group(2)).encode(); parts=raw.split(b'--'+boundary)
   data=None; filename='upload'; typ='application/octet-stream'
   for part in parts:
    if b'filename=' not in part:continue
    head,sep,val=part.partition(b'\r\n\r\n')
    fm=re.search(rb'filename="([^"]*)"',head); tm=re.search(rb'Content-Type:\s*([^\r\n]+)',head,re.I)
    filename=(fm.group(1).decode(errors='replace') if fm else filename); typ=(tm.group(1).decode().strip() if tm else typ)
    data=val.rstrip(b'\r\n-')
   if data is None:return err(self,400,'file required')
   if len(data)>10*1024*1024:return err(self,413,'file too large')
   ts=now();cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,data,created_at) VALUES(?,?,?,?,?,?)',(u['id'],filename,typ,len(data),data,ts));fid=cur.lastrowid;c.commit()
   return send(self,201,{'file':{'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':typ,'size':len(data),'created_at':ts}})
  m=re.fullmatch(r'/api/files/(\d+)(/download)?',path)
  if m and method=='GET':
   f=c.execute('SELECT * FROM files WHERE id=?',(m.group(1),)).fetchone()
   if not f:return err(self,404,'file')
   if m.group(2):
    self.send_response(200);self.send_header('Content-Type',f['content_type']);self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"');self.send_header('Content-Length',str(f['size']));self.end_headers();self.wfile.write(f['data']);return
   return send(self,200,{'file':{k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}})
  if path=='/api/workspaces' and method=='GET':
   rs=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall();return send(self,200,{'workspaces':[dict(r) for r in rs]})
  if path=='/api/workspaces' and method=='POST':
   x=body(self);slug=x.get('slug','')
   if not re.fullmatch(r'[a-z0-9-]{2,32}',slug):return err(self,400,'invalid slug')
   try:
    cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,x.get('name',''),u['id']));wid=cur.lastrowid;c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner'));cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general'));cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return send(self,201,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return err(self,409,'duplicate slug')
  m=re.fullmatch(r'/api/workspaces/([^/]+)',path)
  if m and method=='GET':
   r=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
   if not r:return err(self,404,'not found')
   include_arch=q.get('include_archived',['0'])[0] in ('1','true')
   cs=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?) AND (is_private=0 OR id IN (SELECT channel_id FROM channel_members WHERE user_id=?))',(r['id'],include_arch,u['id'])).fetchall()
   states=[]
   for chx in cs:
    rr=c.execute('SELECT last_read_event_id FROM read_state WHERE user_id=? AND channel_id=?',(u['id'],chx['id'])).fetchone()
    last=rr['last_read_event_id'] if rr else 0
    unread=c.execute('SELECT COUNT(*) FROM messages WHERE channel_id=? AND deleted=0 AND event_id>?',(chx['id'],last)).fetchone()[0]
    states.append({'channel_id':chx['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':0})
   return send(self,200,{'workspace':dict(r),'channels':[channel_obj(x) for x in cs],'read_state':states})
  m=re.fullmatch(r'/api/workspaces/([^/]+)/channels',path)
  if m and method=='POST':
   r=c.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone();x=body(self)
   if not r:return err(self,404,'workspace')
   mr=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(r['id'],u['id'])).fetchone()
   if not mr or mr['role']=='guest' or (x.get('is_private') and mr['role'] not in ('owner','admin')):return err(self,403,'forbidden')
   if not re.fullmatch(r'[a-z0-9-]{1,32}',x.get('name','')) or len(x.get('name',''))>32:return err(self,400,'invalid channel')
   if not isinstance(x.get('topic',''),str) or len(x.get('topic',''))>250:return err(self,400,'topic too long')
   try:cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(r['id'],x['name'],int(bool(x.get('is_private'))),x.get('topic','')));cid=cur.lastrowid;c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id']));c.commit();return send(self,201,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
   except sqlite3.IntegrityError:return err(self,409,'duplicate channel')
  m=re.fullmatch(r'/api/channels/(\d+)/join',path)
  if m and method=='POST':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   wm=c.execute('SELECT w.join_mode,m.role FROM workspaces w LEFT JOIN members m ON m.workspace_id=w.id AND m.user_id=? WHERE w.id=?',(u['id'],ch['workspace_id'])).fetchone()
   if ch['is_private'] or wm['role']=='guest' or (not wm['role'] and wm['join_mode']=='invite_only'): return err(self,403,'forbidden')
   c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],u['id']))
   c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'));c.commit();return send(self,200,{'channel':channel_obj(ch)})
  m=re.fullmatch(r'/api/channels/(\d+)',path)
  if m and method=='PATCH':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   x=body(self); cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(); own=c.execute('SELECT 1 FROM workspaces WHERE id=? AND owner_id=?',(ch['workspace_id'],u['id'])).fetchone()
   if not cm and not own:return err(self,403,'forbidden')
   if 'topic' not in x or len(x.get('topic',''))>250:return err(self,400,'invalid topic')
   c.execute('UPDATE channels SET topic=? WHERE id=?',(x['topic'],ch['id']));c.commit()
   return send(self,200,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
  m=re.fullmatch(r'/api/channels/(\d+)/leave',path)
  if m and method=='POST':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id']));c.commit()
   return send(self,200,{'channel':channel_obj(ch)})
  m=re.fullmatch(r'/api/channels/(\d+)/members',path)
  if m and method=='GET':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
   return send(self,200,{'members':[user_obj(x) for x in rows]})
  m=re.fullmatch(r'/api/channels/(\d+)/(archive|unarchive)',path)
  if m and method=='POST':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   if not c.execute('SELECT 1 FROM workspaces WHERE id=? AND owner_id=?',(ch['workspace_id'],u['id'])).fetchone():return err(self,403,'forbidden')
   archived=1 if m.group(2)=='archive' else 0
   c.execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,ch['id']));c.commit()
   return send(self,200,{'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
  m=re.fullmatch(r'/api/channels/(\d+)/pins',path)
  if m and method=='GET':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
   if not ch:return err(self,404,'channel')
   if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone():return err(self,403,'forbidden')
   rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(ch['id'],)).fetchall()
   return send(self,200,{'pins':[{'message':msg_obj(c,x),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/messages/(\d+)/pin',path)
  if m and method=='POST':
   msg=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not msg:return err(self,404,'message')
   ts=now();c.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(msg['id'],u['id'],ts));c.commit(); r=c.execute('SELECT * FROM pins WHERE message_id=?',(msg['id'],)).fetchone()
   return send(self,200,{'pin':{'message_id':r['message_id'],'pinned_by':r['pinned_by'],'pinned_at':r['pinned_at']}})
  if m and method=='DELETE':
   c.execute('DELETE FROM pins WHERE message_id=?',(m.group(1),));c.commit();return send(self,200,{'unpinned':True})
  m=re.fullmatch(r'/api/messages/(\d+)',path)
  if m and method=='PATCH':
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not r:return err(self,404,'message')
   if r['deleted']:return err(self,409,'deleted')
   if r['author_id']!=u['id']:return err(self,403,'forbidden')
   x=body(self)
   if not x.get('body'):return err(self,400,'empty message')
   text=x.get('body')
   if text.startswith('/') and not text.startswith('//'):
    if text.startswith('/shrug'):
     rest=text[6:].strip(); x['body']=(rest+' ' if rest else '')+'¯\\_(ツ)_/¯'
    elif text.startswith('/me '):
     pass
    elif text=='/me':return err(self,400,'/me requires text')
    elif text.startswith('/invite '):
     uname=text[8:].strip().lstrip('@')
     target=c.execute('SELECT id,username,display_name FROM users WHERE username=?',(uname,)).fetchone()
     if not target:return err(self,400,'user not found')
     if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone():return err(self,403,'forbidden')
     c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],target['id'],'member'));c.commit()
     return send(self,201,{'message':None,'invited_user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(target['id'],)).fetchone())})
    elif text.startswith('/topic '):
     topic=text[7:].strip()
     if len(topic)>250:return err(self,400,'topic too long')
     c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,ch['id']));c.commit();return send(self,201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    elif text in ('/archive','/unarchive'):
     archived=1 if text=='/archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,ch['id']));c.commit();return send(self,201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    else:return err(self,400,'unknown command')
   file_ids=x.get('file_ids',[])
   for fid in file_ids:
    f=c.execute('SELECT uploader_id FROM files WHERE id=?',(fid,)).fetchone()
    if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():return err(self,400,'invalid file attachment')
   c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(x['body'],now(),r['id']));c.commit()
   return send(self,200,{'message':msg_obj(c,c.execute('SELECT * FROM messages WHERE id=?',(r['id'],)).fetchone())})
  if m and method=='DELETE':
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   if not r:return send(self,200,{'deleted':True})
   owner=c.execute('SELECT 1 FROM workspaces w JOIN channels ch ON ch.workspace_id=w.id WHERE ch.id=? AND w.owner_id=?',(r['channel_id'],u['id'])).fetchone()
   if r['author_id']!=u['id'] and not owner:return err(self,403,'forbidden')
   c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],));c.execute('DELETE FROM reactions WHERE message_id=?',(r['id'],));c.commit()
   return send(self,200,{'deleted':True})
  m=re.fullmatch(r'/api/messages/(\d+)/replies',path)
  if m and method=='GET':
   r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(m.group(1),)).fetchone()
   if not r:return err(self,404,'message')
   rows=c.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY id ASC',(r['id'],)).fetchall()
   return send(self,200,{'replies':[msg_obj(c,x) for x in rows],'next_cursor':None})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions',path)
  if m and method=='POST':
   r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(m.group(1),)).fetchone()
   if not r:return err(self,404,'message')
   emoji=body(self).get('emoji','')
   if not emoji:return err(self,400,'emoji required')
   c.execute('INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)',(r['id'],u['id'],emoji));c.commit()
   return send(self,200,{'reactions':msg_obj(c,r)['reactions']})
  m=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',path)
  if m and method=='DELETE':
   c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u['id'],m.group(2)));c.commit()
   r=c.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
   return send(self,200,{'reactions':msg_obj(c,r)['reactions'] if r else []})
  m=re.fullmatch(r'/api/channels/(\d+)/messages',path)
  if m and method=='GET':
   rs=c.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL ORDER BY id DESC LIMIT 200',(m.group(1),)).fetchall();return send(self,200,{'messages':[msg_obj(c,x) for x in rs],'next_cursor':None})
  if m and method=='POST':
   ch=c.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone();x=body(self)
   if not ch:return err(self,404,'channel')
   if ch['is_archived']:return err(self,423,'archived')
   if not x.get('body'):return err(self,400,'empty message')
   text=x.get('body')
   if text.startswith('/') and not text.startswith('//'):
    if text.startswith('/shrug'):
     rest=text[6:].strip(); x['body']=(rest+' ' if rest else '')+'¯\\_(ツ)_/¯'
    elif text.startswith('/me '):
     pass
    elif text=='/me':return err(self,400,'/me requires text')
    elif text.startswith('/invite '):
     uname=text[8:].strip().lstrip('@')
     target=c.execute('SELECT id,username,display_name FROM users WHERE username=?',(uname,)).fetchone()
     if not target:return err(self,400,'user not found')
     if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone():return err(self,403,'forbidden')
     c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],target['id'],'member'));c.commit()
     return send(self,201,{'message':None,'invited_user':user_obj(c.execute('SELECT * FROM users WHERE id=?',(target['id'],)).fetchone())})
    elif text.startswith('/topic '):
     topic=text[7:].strip()
     if len(topic)>250:return err(self,400,'topic too long')
     c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,ch['id']));c.commit();return send(self,201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    elif text in ('/archive','/unarchive'):
     archived=1 if text=='/archive' else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,ch['id']));c.commit();return send(self,201,{'message':None,'channel':channel_obj(c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone())})
    else:return err(self,400,'unknown command')
   file_ids=x.get('file_ids',[])
   for fid in file_ids:
    f=c.execute('SELECT uploader_id FROM files WHERE id=?',(fid,)).fetchone()
    if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():return err(self,400,'invalid file attachment')
   head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch['id'],)).fetchone()[0]+1;ts=now();cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(ch['id'],u['id'],x['body'],x.get('parent_id'),ts,head));mid=cur.lastrowid;c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(ch['id'],head,'message.created' if not x.get('parent_id') else 'message.reply',mid,'{}'));[c.execute('INSERT INTO message_files VALUES(?,?)',(mid,fid)) for fid in file_ids];c.commit();return send(self,201,{'message':msg_obj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
  self.send_error(404)
if __name__=='__main__':
 ThreadingHTTPServer(('127.0.0.1',PORT),H).serve_forever()
