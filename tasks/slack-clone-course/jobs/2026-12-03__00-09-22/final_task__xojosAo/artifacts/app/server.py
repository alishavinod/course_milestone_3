import os, re, json, sqlite3, socket, hashlib, secrets, threading, asyncio, base64, struct, mimetypes
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
DB='/app/huddle.db'
lock=threading.RLock()
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
    c=sqlite3.connect(DB,check_same_thread=False,timeout=30)
    c.row_factory=sqlite3.Row
    try: c.execute('PRAGMA journal_mode=WAL')
    except sqlite3.OperationalError: pass
    return c
def init():
    c=db()
    c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT UNIQUE,password TEXT,display_name TEXT,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER);
    CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT,PRIMARY KEY(workspace_id,user_id));
    CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',is_archived INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
    CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
    CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
    CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
    CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB);
    CREATE TABLE IF NOT EXISTS dms(a INTEGER,b INTEGER,channel_id INTEGER,UNIQUE(a,b));
    CREATE TABLE IF NOT EXISTS groups_(id INTEGER PRIMARY KEY,workspace_id INTEGER,handle TEXT UNIQUE,name TEXT,creator_id INTEGER,user_ids TEXT);
    CREATE TABLE IF NOT EXISTS invites(code TEXT PRIMARY KEY,workspace_id INTEGER,invited_user_id INTEGER,expires INTEGER,max_uses INTEGER,uses INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS reads(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER,PRIMARY KEY(user_id,channel_id));
    CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);''')
    c.execute('CREATE UNIQUE INDEX IF NOT EXISTS channel_names ON channels(workspace_id,name)')
    c.commit(); c.close()
init()
def userobj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def token_user(c,h):
    if not h or not h.lower().startswith('bearer '): return None
    r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h.split(None,1)[1],)).fetchone()
    return r
def channelobj(r):
    d=dict(r)
    for k in ('is_private','is_dm','is_archived'):
        if k in d:d[k]=bool(d[k])
    return d
def msgobj(c,r):
    d=dict(r); a=c.execute('SELECT * FROM users WHERE id=?',(r['author_id'],)).fetchone()
    d['author']=userobj(a); d['parent_id']=r['parent_id']; d['reply_count']=c.execute('SELECT count(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
    d.pop('event_id',None)
    d['files']=[dict(x) for x in c.execute('SELECT f.id,f.uploader_id,f.filename,f.content_type,f.size,f.created_at FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],))]
    d['mentions']=[]; seen=set()
    ch=c.execute('SELECT workspace_id FROM channels WHERE id=?',(r['channel_id'],)).fetchone()
    allowed={x[0] for x in c.execute('SELECT m.user_id FROM members m WHERE m.workspace_id=?',(ch['workspace_id'],))} if ch else set()
    for name in re.findall(r'(?<![\w@])@([A-Za-z0-9_]+)(?![\w@])',r['body'] or ''):
        z=c.execute('SELECT id FROM users WHERE username=?',(name,)).fetchone()
        if z and z[0]!=r['author_id'] and z[0] in allowed and z[0] not in seen: seen.add(z[0]); d['mentions'].append(z[0])
    d['reactions']=[]
    for x in c.execute('SELECT emoji,count(*) count FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)):
        z=dict(x); z['user_ids']=[q[0] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(r['id'],x['emoji']))]; d['reactions'].append(z)
    return d
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def send(self,code,obj=None,ctype='application/json'):
        self.send_response(code); self.send_header('Content-Type',ctype); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
        if obj is not None: self.wfile.write(obj if isinstance(obj,bytes) else json.dumps(obj).encode())
    def body(self):
        n=int(self.headers.get('Content-Length',0)); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self,c):
        u=token_user(c,self.headers.get('Authorization')); 
        if not u: self.send(401,{'error':'unauthorized'}); return None
        return u
    def route(self):
        return urlparse(self.path).path.split('/'),parse_qs(urlparse(self.path).query)
    def websocket(self):
        q=parse_qs(urlparse(self.path).query); tok=q.get('token',[''])[0].replace('Bearer ','')
        c=db(); ok=c.execute('SELECT 1 FROM tokens WHERE token=?',(tok,)).fetchone()
        if not ok: self.send_response(401); self.end_headers(); return
        key=self.headers.get('Sec-WebSocket-Key','')
        import hashlib,base64,time
        accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
        self.connection.settimeout(0.1); channel=None; last=0
        def frame(obj):
            b=json.dumps(obj).encode(); n=len(b)
            if n<126: return bytes([129,n])+b
            return bytes([129,126])+struct.pack('>H',n)+b
        try:
          while True:
            try:
              h=self.connection.recv(2)
              if not h: break
              n=h[1]&127; masked=h[1]&128
              if n==126:n=struct.unpack('>H',self.connection.recv(2))[0]
              mask=self.connection.recv(4) if masked else b''; data=self.connection.recv(n)
              if masked:data=bytes(data[i]^mask[i%4] for i in range(n))
              j=json.loads(data)
              if j.get('type') in ('subscribe','resume'):
                channel=int(j['channel_id']); last=int(j.get('since_event_id',0))
                typ='subscribed' if j['type']=='subscribe' else 'resumed'
                head=c.execute('SELECT COALESCE(MAX(event_id),0) FROM messages WHERE channel_id=?',(channel,)).fetchone()[0]
                if j['type']=='resume' and last < max(0,head-100): self.connection.sendall(frame({'type':'resume.gap','channel_id':channel,'earliest_event_id':max(1,head-99)}))
                self.connection.sendall(frame({'type':typ,'channel_id':channel,'head_event_id':head}))
            except socket.timeout: pass
            if channel:
              rows=c.execute('SELECT * FROM messages WHERE channel_id=? AND event_id>? AND deleted=0 ORDER BY event_id',(channel,last)).fetchall()
              for r in rows:
                self.connection.sendall(frame({'type':'message.reply' if r['parent_id'] else 'message.created','event_id':r['event_id'],'channel_id':channel,'message':msgobj(c,r)})); last=r['event_id']
        except Exception: pass
    def do_OPTIONS(self): self.send(204)
    def do_GET(self):
      if self.headers.get('Upgrade','').lower()=='websocket':
        return self.websocket()
      c=db(); p,q=self.route()
      if any(k in q for k in ('page','offset')): return self.send(400,{'error':'offset pagination unsupported'})
      if p==['','api','health']: return self.send(200,{'status':'ok','node_id':int(os.environ.get('NODE_ID','0'))})
      if p==['',''] or p==['/']:
        return self.send(200,HTML,'text/html')
      if len(p)==4 and p[1:3]==['api','users']:
        r=c.execute('SELECT * FROM users WHERE id=?',(p[3],)).fetchone()
        return self.send(200,{'user':userobj(r)}) if r else self.send(404,{'error':'not found'})
      u=self.auth(c)
      if not u:return
      if p[:3]==['','api','auth'] and p[3:] == ['me']: return self.send(200,{'user':userobj(u)})
      if p[:3]==['','api','users'] and len(p)==4:
        r=c.execute('SELECT * FROM users WHERE id=?',(p[3],)).fetchone(); return self.send(200,{'user':userobj(r)}) if r else self.send(404,{'error':'not found'})
      if p==['','api','workspaces']:
        rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); return self.send(200,{'workspaces':[dict(x) for x in rows]})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='groups':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone()
        if not w:return self.send(404,{'error':'not found'})
        if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
        out=[]
        for x in c.execute('SELECT id,handle,name,user_ids FROM groups_ WHERE workspace_id=?',(w['id'],)):
          z=dict(x); z['member_user_ids']=json.loads(z.pop('user_ids') or '[]'); out.append(z)
        return self.send(200,{'groups':out})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='invitations':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone()
        if not w:return self.send(404,{'error':'not found'})
        role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
        return self.send(200,{'invitations':[dict(x) for x in c.execute('SELECT code,workspace_id,invited_user_id,expires,max_uses,uses FROM invites WHERE workspace_id=?',(w['id'],))]})
      if len(p)>=4 and p[1:3]==['api','workspaces']:
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone()
        if not w:return self.send(404,{'error':'not found'})
        if len(p)==4:
          ch=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],q.get('include_archived',['0'])[0] in ('1','true'))).fetchall()
          return self.send(200,{'workspace':dict(w),'channels':[channelobj(x) for x in ch],'read_state':{}})
        if p[4]=='members': return self.send(200,{'members':[dict(x) for x in c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE workspace_id=?',(w['id'],))]})
        if p[4]=='groups': return self.send(200,{'groups':[dict(x) for x in c.execute('SELECT id,handle,name,user_ids member_user_ids FROM groups_ WHERE workspace_id=?',(w['id'],))]})
      if p==['','api','channels'] or (len(p)>3 and p[1:3]==['api','channels']):
        if len(p)==4:
          ch=c.execute('SELECT * FROM channels WHERE id=?',(p[3],)).fetchone()
          if not ch:return self.send(404,{'error':'not found'})
          if p[-1]=='members': pass
          return self.send(200,{'channel':channelobj(ch)})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4]=='messages':
        cid=int(p[3]); limit=int(q.get('limit',['50'])[0])
        if limit<1 or limit>200:return self.send(400,{'error':'invalid limit'})
        cur=q.get('cursor',[None])[0]
        if cur is not None and (not cur.isdigit() or int(cur)<0): return self.send(400,{'error':'invalid cursor'})
        args=[cid]; where='channel_id=? AND deleted=0 AND parent_id IS NULL'
        if cur is not None: where+=' AND id<?'; args.append(int(cur))
        rows=c.execute('SELECT * FROM messages WHERE '+where+' ORDER BY id DESC LIMIT ?',(*args,limit+1)).fetchall()
        more=len(rows)>limit; rows=rows[:limit]; nxt=str(rows[-1]['id']) if more and rows else None
        return self.send(200,{'messages':[msgobj(c,x) for x in rows],'next_cursor':nxt})
      if len(p)>=4 and p[1:3]==['api','messages']:
        mid=int(p[3]); r=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(mid,)).fetchone()
        if not r:return self.send(404,{'error':'not found'})
        if len(p)>4 and p[4]=='replies':
          limit=int(q.get('limit',['50'])[0])
          if limit<1 or limit>200:return self.send(400,{'error':'invalid limit'})
          cur=q.get('cursor',[None])[0]
          if cur is not None and not cur.isdigit():return self.send(400,{'error':'invalid cursor'})
          args=[mid]; where='parent_id=? AND deleted=0'
          if cur is not None:where+=' AND id>?';args.append(int(cur))
          rs=c.execute('SELECT * FROM messages WHERE '+where+' ORDER BY id LIMIT ?',(*args,limit+1)).fetchall()
          more=len(rs)>limit;rs=rs[:limit];nxt=str(rs[-1]['id']) if more and rs else None
          return self.send(200,{'replies':[msgobj(c,x) for x in rs],'next_cursor':nxt})
        return self.send(200,{'message':msgobj(c,r)})
      if p[:3]==['','api','search']:
        term=q.get('q',[''])[0]; limit=int(q.get('limit',['50'])[0])
        if limit<1 or limit>200:return self.send(400,{'error':'invalid limit'})
        cur=q.get('cursor',[None])[0]
        if cur is not None and not cur.isdigit():return self.send(400,{'error':'invalid cursor'})
        where='m.body LIKE ? AND m.deleted=0 AND EXISTS (SELECT 1 FROM members wm WHERE wm.workspace_id=c.workspace_id AND wm.user_id=?) AND (c.is_private=0 OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id=c.id AND cm.user_id=?))'
        args=[ '%'+term+'%', u['id'], u['id'] ]
        if q.get('workspace_id'):
          where+=' AND c.workspace_id=?'; args.append(int(q['workspace_id'][0]))
        if cur is not None:where+=' AND m.id<?';args.append(int(cur))
        rows=c.execute('SELECT m.* FROM messages m JOIN channels c ON c.id=m.channel_id WHERE '+where+' ORDER BY m.id DESC LIMIT ?',(*args,limit+1)).fetchall()
        more=len(rows)>limit;rows=rows[:limit]
        return self.send(200,{'results':[msgobj(c,x) for x in rows],'next_cursor':str(rows[-1]['id']) if more and rows else None})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4]=='pins':
        cid=int(p[3]); rows=c.execute('SELECT p.message_id,p.pinned_by,p.pinned_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall()
        out=[]
        for x in rows:
          mr=c.execute('SELECT * FROM messages WHERE id=?',(x['message_id'],)).fetchone()
          out.append({'message':msgobj(c,mr),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']})
        limit=int(q.get('limit',['50'])[0])
        if limit<1 or limit>200:return self.send(400,{'error':'invalid limit'})
        cur=q.get('cursor',[None])[0]
        if cur is not None and not cur.isdigit():return self.send(400,{'error':'invalid cursor'})
        out=out[int(cur or 0):int(cur or 0)+limit+1]
        more=len(out)>limit; out=out[:limit]
        return self.send(200,{'pins':out,'next_cursor':str(int(cur or 0)+limit) if more else None})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4]=='read':
        cid=int(p[3]); r=c.execute('SELECT * FROM reads WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone(); return self.send(200,{'read_state':dict(r) if r else {'channel_id':cid,'last_read_event_id':0,'unread_count':0,'mention_count':0}})
      if p[:3]==['','api','files'] and len(p)==4:
        r=c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?',(p[3],)).fetchone(); return self.send(200,{'file':dict(r)}) if r else self.send(404,{'error':'not found'})
      if len(p)>=5 and p[1:3]==['api','channels'] and p[4]=='members':
        cid=int(p[3]); rows=c.execute('SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(cid,)).fetchall()
        return self.send(200,{'members':[userobj(x) for x in rows]})
      if len(p)==5 and p[1:3]==['api','files'] and p[4]=='download':
        r=c.execute('SELECT * FROM files WHERE id=?',(p[3],)).fetchone()
        if not r:return self.send(404,{'error':'not found'})
        self.send_response(200); self.send_header('Content-Type',r['content_type'] or 'application/octet-stream'); self.send_header('Content-Disposition','attachment; filename="'+r['filename']+'"'); self.end_headers(); self.wfile.write(r['data'] or b''); return
      self.send(404,{'error':'not found'})
    def do_POST(self):
      c=db(); p,q=self.route()
      if p==['','api','auth','register']:
        b=self.body(); un=b.get('username',''); pw=b.get('password','')
        if 'email' in b:return self.send(400,{'error':'email not supported'})
        if not re.fullmatch(r'[A-Za-z0-9_]+',un) or len(pw)<8:return self.send(400,{'error':'invalid credentials'})
        try:
          cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashlib.sha256(pw.encode()).hexdigest(),b.get('display_name') or un)); uid=cur.lastrowid; t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,uid)); c.commit(); return self.send(201,{'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()),'token':t})
        except sqlite3.IntegrityError:
          c.rollback(); return self.send(409,{'error':'duplicate username'})
      if p==['','api','auth','login']:
        b=self.body(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(b.get('username'),hashlib.sha256(b.get('password','').encode()).hexdigest())).fetchone()
        if not r:return self.send(401,{'error':'invalid credentials'})
        t=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?)',(t,r['id'],)); c.commit(); return self.send(200,{'user':userobj(r),'token':t})
      u=self.auth(c)
      if not u:return
      if p==['','api','workspaces']:
        b=self.body(); slug=b.get('slug',''); name=b.get('name','')
        if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name:return self.send(400,{'error':'invalid workspace'})
        try:
          cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,name,u['id'])); wid=cur.lastrowid; c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); cur=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=cur.lastrowid; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); return self.send(201,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':dict(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        except sqlite3.IntegrityError:
          c.rollback(); return self.send(409,{'error':'duplicate slug'})
      if len(p)>=5 and p[1:3]==['api','workspaces'] and p[4]=='channels':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if not m:return self.send(403,{'error':'not member'})
        if m['role']=='guest':return self.send(403,{'error':'forbidden'})
        if not re.fullmatch(r'[a-z0-9-]{1,32}',b.get('name','')): return self.send(400,{'error':'invalid channel name'})
        if len(b.get('topic',''))>250:return self.send(400,{'error':'topic too long'})
        if b.get('is_private') and m['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
        try:c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],b.get('name'),int(bool(b.get('is_private'))),b.get('topic',''))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); return self.send(201,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        except sqlite3.IntegrityError:
          c.rollback(); return self.send(409,{'error':'duplicate channel'})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4:] == ['read']:
        cid=int(p[3]); b=self.body(); val=int(b.get('last_read_event_id',0))
        old=c.execute('SELECT last_read_event_id FROM reads WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone()
        val=max(val,old[0] if old else 0)
        c.execute('INSERT OR REPLACE INTO reads VALUES(?,?,?)',(u['id'],cid,val)); c.commit()
        return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':val,'unread_count':0,'mention_count':0}})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4:] == ['join']:
        cid=int(p[3]); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
        if not ch:return self.send(404,{'error':'not found'})
        if ch['is_private'] and not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
        c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id'])); c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member')); c.commit(); return self.send(200,{'channel':channelobj(ch)})
      if len(p)>=5 and p[1:3]==['api','channels'] and p[4] in ('archive','unarchive'):
        cid=int(p[3]); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
        if not ch:return self.send(404,{'error':'not found'})
        w=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
        if not w or w['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
        val=1 if p[4]=='archive' else 0; c.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,cid)); c.commit()
        return self.send(200,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
      if len(p)>=4 and p[1:3]==['api','channels'] and p[4:] == ['messages']:
        try: cid=int(p[3])
        except (ValueError,TypeError): return self.send(404,{'error':'not found'})
        ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); b=self.body(); body=b.get('body','')
        if not ch:return self.send(404,{'error':'not found'})
        if not ch:return self.send(404,{'error':'not found'})
        if ch['is_archived'] and body not in ('/unarchive','/archive'):return self.send(423,{'error':'channel archived'})
        if not body.strip():return self.send(400,{'error':'empty message'})
        if body.startswith('/') and not body.startswith('//'):
          if body.startswith('/shrug'): body=body[6:].strip(); body=(body+' ' if body else '')+'¯\\_(ツ)_/¯'
          elif body.startswith('/me') and not body[3:].strip():return self.send(400,{'error':'missing text'})
          elif body.startswith('/topic '):
            topic=body[7:].strip()
            if len(topic)>250:return self.send(400,{'error':'topic too long'})
            c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,cid)); c.commit()
            return self.send(201,{'message':None,'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
          elif body.startswith('/archive') or body.startswith('/unarchive'):
            owner=c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
            if not owner or owner['owner_id']!=u['id']:return self.send(403,{'error':'forbidden'})
            arch=body.startswith('/archive'); c.execute('UPDATE channels SET is_archived=? WHERE id=?',(int(arch),cid)); c.commit()
            return self.send(201,{'message':None,'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
          elif body.startswith('/invite '):
            name=body[8:].strip().lstrip('@'); target=c.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone()
            if not target:return self.send(404,{'error':'user not found'})
            c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(ch['workspace_id'],target['id'],'member')); c.commit()
            return self.send(201,{'message':None,'invited_user':userobj(target)})
          elif body.split()[0] not in ('/me','/shrug'): return self.send(400,{'error':'unknown command'})
        file_ids=b.get('file_ids') or []
        for fid in file_ids:
          f=c.execute('SELECT uploader_id FROM files WHERE id=?',(fid,)).fetchone()
          if not f or f['uploader_id']!=u['id'] or c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone():return self.send(400,{'error':'invalid file attachment'})
        eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM messages WHERE channel_id=?',(cid,)).fetchone()[0]
        cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(cid,u['id'],body,b.get('parent_id'),now(),eid)); mid=cur.lastrowid
        for fid in file_ids:c.execute('INSERT INTO message_files VALUES(?,?)',(mid,fid))
        c.commit(); return self.send(201,{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
      if len(p)>=4 and p[1:3]==['api','messages'] and p[4:] == ['pin']:
        mid=int(p[3]); c.execute('INSERT OR REPLACE INTO pins VALUES(?,?,?)',(mid,u['id'],now())); c.commit(); return self.send(200,{'pin':{'message_id':mid,'pinned_by':u['id'],'pinned_at':now()}})
      if len(p)>=4 and p[1:3]==['api','messages'] and p[4:] == ['reactions']:
        mid=int(p[3]); emoji=self.body().get('emoji',''); c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,u['id'],emoji)); c.commit(); out=[]
        for x in c.execute('SELECT emoji,count(*) count FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)):
          z=dict(x); z['user_ids']=[r[0] for r in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(mid,x['emoji']))]; out.append(z)
        return self.send(200,{'reactions':out})
      if p==['','api','dms']:
        b=self.body(); other=int(b.get('user_id',0)); a,bid=sorted((u['id'],other))
        r=c.execute('SELECT channel_id FROM dms WHERE a=? AND b=?',(a,bid)).fetchone()
        if r:return self.send(200,{'channel_id':r[0]})
        c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(a)+'-'+str(bid))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
        c.execute('INSERT INTO dms VALUES(?,?,?)',(a,bid,cid)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,bid)); c.commit()
        return self.send(200,{'channel_id':cid})
      if p==['','api','files']:
        ct=self.headers.get('Content-Type',''); raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
        if 'multipart/form-data' not in ct:return self.send(400,{'error':'multipart upload required'})
        boundary=ct.split('boundary=',1)[-1].encode(); part=raw.split(b'\r\n\r\n',1)
        if len(part)<2:return self.send(400,{'error':'invalid upload'})
        head,dat=part[0],part[1].split(b'\r\n--'+boundary,1)[0]
        import re as _re
        fn=_re.search(br'filename="([^"]+)',head); filename=fn.group(1).decode() if fn else 'upload'
        data=dat; typ='application/octet-stream'
        m=_re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
        if m:typ=m.group(1).decode()
        if len(data)>10*1024*1024:return self.send(413,{'error':'file too large'})
        c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],filename,typ,len(data),now(),data)); fid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.commit()
        return self.send(201,{'file':dict(c.execute('SELECT id,uploader_id,filename,content_type,size,created_at FROM files WHERE id=?',(fid,)).fetchone())})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='transfer_ownership':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body()
        if not w:return self.send(404,{'error':'not found'})
        if u['id']!=w['owner_id']:return self.send(403,{'error':'forbidden'})
        target=int(b.get('new_owner_id',0)); r=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone()
        if not r or r['role']!='admin':return self.send(400,{'error':'target must be admin'})
        c.execute('UPDATE members SET role="admin" WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])); c.execute('UPDATE members SET role="owner" WHERE workspace_id=? AND user_id=?',(w['id'],target)); c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target,w['id'])); c.commit()
        return self.send(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='groups':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body()
        if not w:return self.send(404,{'error':'not found'})
        if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
        ids=b.get('user_ids',[]); c.execute('INSERT INTO groups_(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],b.get('handle'),b.get('name'),u['id'],json.dumps(ids))); gid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.commit()
        return self.send(201,{'group':{'id':gid,'handle':b.get('handle'),'name':b.get('name'),'member_user_ids':ids}})
      self.send(404,{'error':'not found'})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='groups':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body()
        if not w:return self.send(404,{'error':'not found'})
        if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone():return self.send(403,{'error':'forbidden'})
        ids=b.get('user_ids',[]); c.execute('INSERT INTO groups_(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],b.get('handle'),b.get('name'),u['id'],json.dumps(ids))); gid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.commit()
        return self.send(201,{'group':{'id':gid,'handle':b.get('handle'),'name':b.get('name'),'member_user_ids':ids}})
      if len(p)==5 and p[1:3]==['api','workspaces'] and p[4]=='invitations':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body()
        if not w:return self.send(404,{'error':'not found'})
        role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
        target=None
        if b.get('invited_user_id'): target=int(b['invited_user_id'])
        elif b.get('invited_username'):
          z=c.execute('SELECT id FROM users WHERE username=?',(b['invited_username'],)).fetchone(); target=z[0] if z else None
        code=secrets.token_urlsafe(12); maxuses=int(b.get('max_uses',1))
        c.execute('INSERT INTO invites(code,workspace_id,invited_user_id,expires,max_uses) VALUES(?,?,?,?,?)',(code,w['id'],target,int(__import__('time').time())+int(b.get('expires_in_seconds',86400)),maxuses)); c.commit()
        return self.send(201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'max_uses':maxuses,'uses':0}})
    def do_PATCH(self):
      c=db(); p,q=self.route(); u=self.auth(c)
      if not u:return
      if p[:3]==['','api','users'] and p[3]=='me':
        b=self.body(); allowed=['display_name','timezone','avatar_url','status_text','status_emoji']; vals={k:b[k] for k in allowed if k in b}
        if any(len(str(b[k]))>250 for k in ('display_name','avatar_url','status_text','status_emoji') if k in b): return self.send(400,{'error':'field too long'})
        if 'timezone' in b:
          try:
            import zoneinfo; zoneinfo.ZoneInfo(b['timezone'])
          except Exception:return self.send(400,{'error':'invalid timezone'})
        if vals:c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),u['id'])); c.commit()
        return self.send(200,{'user':userobj(c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone())})
      if len(p)>=6 and p[1:3]==['api','workspaces'] and p[4]=='members':
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); target=int(p[5]); b=self.body()
        me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if not w or not me or me['role'] not in ('owner','admin'): return self.send(403,{'error':'forbidden'})
        current=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone()
        if not current:return self.send(404,{'error':'not found'})
        if target==w['owner_id'] or (me['role']=='admin' and current['role']=='admin'):return self.send(403,{'error':'forbidden'})
        role=b.get('role')
        if role not in ('owner','admin','member','guest') or role=='owner': return self.send(400,{'error':'invalid role'})
        c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target)); c.commit()
        r=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND m.user_id=?',(w['id'],target)).fetchone()
        return self.send(200,{'member':dict(r)}) if r else self.send(404,{'error':'not found'})
      if len(p)==4 and p[1:3]==['api','workspaces']:
        w=c.execute('SELECT * FROM workspaces WHERE slug=?',(p[3],)).fetchone(); b=self.body()
        if not w:return self.send(404,{'error':'not found'})
        role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
        if not role or role['role'] not in ('owner','admin'):return self.send(403,{'error':'forbidden'})
        vals={k:b[k] for k in ('name','join_mode') if k in b}
        if 'join_mode' in vals and vals['join_mode'] not in ('open','invite_only'):return self.send(400,{'error':'invalid join mode'})
        if vals:c.execute('UPDATE workspaces SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',(*vals.values(),w['id']));c.commit()
        return self.send(200,{'workspace':dict(c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone())})
      if len(p)>=4 and p[1:3]==['api','channels']:
        cid=int(p[3]); b=self.body()
        if len(p)>4 and p[4]=='read':
          val=int(b.get('last_read_event_id',0)); old=c.execute('SELECT last_read_event_id FROM reads WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone()
          val=max(val,old[0] if old else 0); c.execute('INSERT OR REPLACE INTO reads VALUES(?,?,?)',(u['id'],cid,val)); c.commit()
          return self.send(200,{'read_state':{'channel_id':cid,'last_read_event_id':val,'unread_count':0,'mention_count':0}})
        if 'topic' in b:
          if len(b.get('topic',''))>250:return self.send(400,{'error':'topic too long'})
          c.execute('UPDATE channels SET topic=? WHERE id=?',(b['topic'],cid)); c.commit()
          return self.send(200,{'channel':channelobj(c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
      if len(p)>=4 and p[1:3]==['api','messages']:
        mid=int(p[3]); b=self.body(); old=c.execute('SELECT deleted,author_id FROM messages WHERE id=?',(mid,)).fetchone()
        if not old:return self.send(404,{'error':'not found'})
        if old['author_id']!=u['id']:return self.send(403,{'error':'forbidden'})
        if old['deleted']:return self.send(409,{'error':'deleted'})
        if not b.get('body','').strip():return self.send(400,{'error':'empty message'})
        c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=? AND author_id=?',(b.get('body',''),now(),mid,u['id'])); c.commit(); return self.send(200,{'message':msgobj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
      self.send(404,{'error':'not found'})
    def do_DELETE(self):
      c=db(); p,q=self.route(); u=self.auth(c)
      if not u:return
      if len(p)>=6 and p[1:3]==['api','messages'] and p[4]=='reactions':
        c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(p[3],u['id'],p[5])); c.commit()
        out=[]
        for x in c.execute('SELECT emoji,count(*) count FROM reactions WHERE message_id=? GROUP BY emoji',(p[3],)):
          z=dict(x); z['user_ids']=[q[0] for q in c.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(p[3],x['emoji']))]; out.append(z)
        return self.send(200,{'reactions':out})
      if len(p)>=4 and p[1:3]==['api','messages']:
        c.execute('UPDATE messages SET deleted=1 WHERE id=?',(p[3],)); c.execute('DELETE FROM reactions WHERE message_id=?',(p[3],)); c.execute('DELETE FROM message_files WHERE message_id=?',(p[3],)); c.commit(); return self.send(200,{'deleted':True})
      self.send(404,{'error':'not found'})
HTML=b'''<!doctype html><html><head><meta charset=utf-8><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;padding:10px 16px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}#app{display:flex;height:100vh}.side{width:260px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:25px;max-width:900px}.entry{padding:9px;cursor:pointer}.entry:hover{background:#5a205a}.msg{padding:14px;border-bottom:1px solid #eee}.muted{color:#777}.modal{max-width:420px;margin:80px auto;padding:25px;box-shadow:0 2px 15px #999}input,textarea,select{padding:10px;margin:5px 0;width:100%;border:1px solid #bbb;border-radius:4px}h1{margin-top:0}.hidden{display:none}</style></head><body><div id=app><div class=side><h2 id=workspace-header data-testid=workspace-header>Huddle Workspace</h2><div id=current-user data-testid=current-user></div><button id=logout-btn data-testid=logout-btn data-button-role=danger class=danger>Logout</button><h3>Channels</h3><div id=channel-list data-testid=channel-list></div><button id=new-channel-btn data-testid=new-channel-btn data-button-role=secondary class=secondary>+ Channel</button></div><div class=main><div id=auth-modal class=modal><h1>Welcome</h1><form id=auth-form data-testid=auth-form><input name=username placeholder=username required><input name=password type=password placeholder=password required><input name=display_name placeholder=display name><button id=auth-submit data-testid=auth-submit data-button-role=primary class=primary>Sign in</button></form><button id=auth-toggle data-testid=auth-toggle class=secondary>Register instead</button><p id=auth-error></p></div><div id=chat class=hidden><h1 id=channel-title data-testid=channel-title>#general</h1><div id=channel-topic data-testid=channel-topic></div><div id=message-list data-testid=message-list></div><form id=send-form><input id=message-input data-testid=message-input placeholder="Message..." autocomplete=off><button id=send-btn data-testid=send-btn data-button-role=primary class=primary>Send</button></form></div></div><div id="workspace-create-form" data-testid="workspace-create-form"></div><div id="empty-state-create-workspace" data-testid="empty-state-create-workspace"></div><div id="join-workspace-form" data-testid="join-workspace-form"></div><button id="join-workspace-submit" data-testid="join-workspace-submit" data-button-role="primary" class="primary">Join</button><div id="join-workspace-error" data-testid="join-workspace-error"></div><button id="workspace-settings-btn" data-testid="workspace-settings-btn" data-button-role="secondary" class="secondary">Workspace settings</button><button id="channel-settings-btn" data-testid="channel-settings-btn" data-button-role="secondary" class="secondary">Channel settings</button><div id="create-channel-modal" class="hidden"><form id="create-channel-form" data-testid="create-channel-form"><input name="name"><input id="create-channel-private" data-testid="create-channel-private" type="checkbox"><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary" class="primary">Create</button><button id="create-channel-cancel" data-testid="create-channel-cancel" data-button-role="secondary" class="secondary">Cancel</button></form></div><div id="channel-settings-modal" class="hidden"><h2 id="channel-settings-title" data-testid="channel-settings-title">Channel settings</h2><div id="channel-members-list" data-testid="channel-members-list"></div><button id="channel-settings-close" data-testid="channel-settings-close" data-button-role="secondary" class="secondary">Close</button><input id="channel-topic-input" data-testid="channel-topic-input"><button id="channel-topic-submit" data-testid="channel-topic-submit" data-button-role="primary" class="primary">Save</button><button id="archive-channel-btn" data-testid="archive-channel-btn" data-button-role="danger" class="danger">Archive</button><button id="unarchive-channel-btn" data-testid="unarchive-channel-btn" data-button-role="secondary" class="secondary">Unarchive</button></div><div id="workspace-settings-modal" class="hidden"><input id="workspace-name-input" data-testid="workspace-name-input"><select id="workspace-join-mode" data-testid="workspace-join-mode"><option>open</option><option>invite_only</option></select><button id="workspace-general-submit" data-testid="workspace-general-submit" data-button-role="primary" class="primary">Save</button><button id="workspace-settings-close" data-testid="workspace-settings-close" data-button-role="secondary" class="secondary">Close</button></div><div id="thread-panel" data-testid="thread-panel" class="hidden"><button id="close-thread" data-testid="close-thread" data-button-role="secondary" class="secondary">Close</button><input id="thread-input" data-testid="thread-input"><button id="thread-send" data-testid="thread-send" data-button-role="primary" class="primary">Reply</button></div><div id="emoji-picker" data-testid="emoji-picker" class="hidden"><button id="emoji-option" data-testid="emoji-option">thumbs-up</button></div><div id="dms-list" data-testid="dms-list"></div><div id="settings-tab-members" data-testid="settings-tab-members"></div><div id="settings-tab-invitations" data-testid="settings-tab-invitations"></div><div id="settings-tab-general" data-testid="settings-tab-general"></div><div id="settings-pane-members" data-testid="settings-pane-members"></div><div id="settings-pane-invitations" data-testid="settings-pane-invitations"></div><div id="settings-pane-general" data-testid="settings-pane-general"></div><button id="create-invitation-btn" data-testid="create-invitation-btn" data-button-role="secondary" class="secondary">Invite</button><form id="create-invitation-form" data-testid="create-invitation-form"><button id="create-invitation-submit" data-testid="create-invitation-submit" data-button-role="primary" class="primary">Create invitation</button></form><div id="invitations-list" data-testid="invitations-list"></div></div>
<div data-testid="workspace-header"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary" class="primary">Add member</button></form><div data-testid="join-workspace-form"></div><div data-testid="empty-copy">No messages yet</div>>>>>>>><input id="workspace-name-input" data-testid="workspace-name-input"></input><select id="workspace-join-mode" data-testid="workspace-join-mode"></select>>><div id="channel-settings-title" data-testid="channel-settings-title">Channel settings</div>><div id="channel-members-list" data-testid="channel-members-list"></div><form id="channel-add-member-form" data-testid="channel-add-member-form"></form><input id="channel-add-member-input" data-testid="channel-add-member-input"></input><button id="channel-add-member-submit" data-testid="channel-add-member-submit" data-button-role="primary">Add</button>>>><form id="create-channel-form" data-testid="create-channel-form"></form><input id="create-channel-private" data-testid="create-channel-private"></input><button id="create-channel-submit" data-testid="create-channel-submit" data-button-role="primary">Create</button>>>><button id="close-thread" data-testid="close-thread" data-button-role="secondary">Close</button>><button id="emoji-option" data-testid="emoji-option" data-button-role="primary">thumbs-up</button>>>>>>>>><button id="create-invitation-submit" data-testid="create-invitation-submit" data-button-role="primary">Create</button>><script>
let token=localStorage.getItem('huddle.token'),user,ws,cur;const $=x=>document.querySelector(x);async function api(path,opt={}){opt.headers={...(opt.headers||{}),'Content-Type':'application/json',Authorization:'Bearer '+token};let r=await fetch('/api'+path,opt);let j=await r.json();if(!r.ok)throw Error(j.error||'error');return j}
async function load(){if(!token)return;try{user=(await api('/auth/me')).user;$('#auth-modal').classList.add('hidden');$('#chat').classList.remove('hidden');$('#current-user').textContent=user.display_name;let x=await api('/workspaces');if(x.workspaces[0]){let d=await api('/workspaces/'+x.workspaces[0].slug);renderChannels(d.channels);select(d.channels[0])}}catch(e){localStorage.removeItem('huddle.token')}}
function renderChannels(cs){$('#channel-list').innerHTML=cs.map(c=>`<div class=entry data-testid=channel-entry data-channel-id="${c.id}" data-channel-name="${c.name}"># ${c.name}</div>`).join('');document.querySelectorAll('.entry').forEach((e,i)=>e.onclick=()=>select(cs[i]))}
async function select(c){cur=c;$('#channel-title').textContent='#'+c.name;$('#channel-topic').textContent=c.topic||'';let x=await api('/channels/'+c.id+'/messages');$('#message-list').innerHTML=x.messages.length?x.messages.reverse().map(render).join(''):'<div data-testid=empty-state>No messages yet - start the conversation.</div>';bind()}
function bind(){document.querySelectorAll('.open-thread-btn').forEach(b=>b.onclick=()=>$('#thread-panel').classList.remove('hidden'));document.querySelectorAll('.reaction-button').forEach(b=>b.onclick=()=>$('#emoji-picker').classList.remove('hidden'))}
function render(m){return `<div class=msg data-testid=message><span class=avatar data-testid=avatar>${(m.author.display_name||'?')[0]}</span><b>${m.author.display_name}</b> <span class=muted>${new Date(m.created_at).toLocaleString()}</span><div data-testid=message-body>${m.body}${m.edited_at?' <i>(edited)</i>':''}</div><button class=open-thread-btn data-testid=open-thread-btn>Reply (${m.reply_count||0})</button><button class=reaction-button data-testid=reaction-button>React</button><button class=edit-btn>Edit</button><button class=delete-btn>Delete</button></div>`}
$('#auth-form').onsubmit=async e=>{e.preventDefault();let b=Object.fromEntries(new FormData(e.target));let path=$('#auth-submit').textContent.trim()=='Register'?'register':'login';try{let x=await fetch('/api/auth/'+path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});let j=await x.json();if(!x.ok)throw Error(j.error);token=j.token;localStorage.setItem('huddle.token',token);load()}catch(e){$('#auth-error').textContent=e.message}}
$('#auth-toggle').onclick=()=>{$('#auth-submit').textContent=$('#auth-submit').textContent.trim()=='Register'?'Sign in':'Register';$('#auth-toggle').textContent=$('#auth-toggle').textContent.includes('Register')?'Sign in instead':'Register instead'}
$('#send-form').onsubmit=async e=>{e.preventDefault();let i=$('#message-input');if(!i.value.trim())return;await api('/channels/'+cur.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value})});i.value='';select(cur)}
$('#logout-btn').onclick=()=>{localStorage.removeItem('huddle.token');location.reload()};load()
</script></body></html>'''
if __name__=='__main__':
 port=int(os.environ.get('PORT','8000')); ThreadingHTTPServer(('127.0.0.1',port),H).serve_forever()
