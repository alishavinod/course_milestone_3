#!/usr/bin/env python3
import json, os, signal, sqlite3, sys, threading, time, uuid, re, cgi, socket, struct, base64
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
DB='/app/huddle.db'
_lock=threading.RLock()
WS_CLIENTS=[]
WS_LOCK=threading.RLock()
def db():
    c=sqlite3.connect(DB, timeout=30, check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA busy_timeout=30000')
    c.execute('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT,username TEXT UNIQUE,password TEXT,display_name TEXT,token TEXT UNIQUE,timezone TEXT DEFAULT 'UTC',avatar_url TEXT DEFAULT '',status_text TEXT DEFAULT '',status_emoji TEXT DEFAULT '')''')
    c.execute('''CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE,name TEXT,owner_id INTEGER,join_mode TEXT DEFAULT 'open')''')
    try: c.execute("ALTER TABLE workspaces ADD COLUMN join_mode TEXT DEFAULT 'open'")
    except sqlite3.OperationalError: pass
    c.execute('''CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,name TEXT,is_private INTEGER DEFAULT 0,topic TEXT DEFAULT "",is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name))''')
    c.execute('''CREATE TABLE IF NOT EXISTS members(user_id INTEGER,workspace_id INTEGER,role TEXT,PRIMARY KEY(user_id,workspace_id))''')
    c.execute('INSERT OR IGNORE INTO members(user_id,workspace_id,role) SELECT owner_id,id,\'owner\' FROM workspaces')
    c.execute('''CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,body TEXT,parent_id INTEGER,created_at REAL,edited_at TEXT,deleted INTEGER DEFAULT 0)''')
    try: c.execute('ALTER TABLE messages ADD COLUMN parent_id INTEGER')
    except sqlite3.OperationalError: pass
    try: c.execute('ALTER TABLE messages ADD COLUMN edited_at TEXT')
    except sqlite3.OperationalError: pass
    c.execute('''CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at REAL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji))''')
    c.execute('''CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at REAL,data BLOB)''')
    c.execute('''CREATE TABLE IF NOT EXISTS dm_channels(id INTEGER PRIMARY KEY AUTOINCREMENT,user_a INTEGER,user_b INTEGER,UNIQUE(user_a,user_b))''')
    c.execute('''CREATE TABLE IF NOT EXISTS channel_events(channel_id INTEGER PRIMARY KEY,event_id INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id))''')
    c.execute('''CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT,name TEXT,creator_id INTEGER,user_ids TEXT,UNIQUE(workspace_id,handle))''')
    c.execute('''CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,creator_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,invited_user_id INTEGER,revoked INTEGER DEFAULT 0)''')
    c.commit(); return c
def now(): return time.time()
def iso(t=None):
    import datetime
    return datetime.datetime.fromtimestamp(t or now(),datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def user(r):
    return {'id':r['id'],'username':r['username'],'display_name':r['display_name'],'timezone':r['timezone'] or 'UTC','avatar_url':r['avatar_url'] or '','status_text':r['status_text'] or '','status_emoji':r['status_emoji'] or ''}
def message_obj(c, row):
    a=c.execute('SELECT * FROM users WHERE id=?',(row['author_id'],)).fetchone()
    rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(row['id'],)).fetchall()
    return {'id':row['id'],'channel_id':row['channel_id'],'author_id':row['author_id'],'author':user(a) if a else None,'body':row['body'],'parent_id':row['parent_id'] if 'parent_id' in row.keys() else None,'reply_count':c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(row['id'],)).fetchone()[0] if 'parent_id' in row.keys() else 0,'created_at':iso(row['created_at']),'edited_at':row['edited_at'] if 'edited_at' in row.keys() else None,'files':[],'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in x['ids'].split(',')]} for x in rs],'mentions':[]}
def ws_frame(obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+struct.pack('!H',n)
    else: h=bytes([0x81,127])+struct.pack('!Q',n)
    return h+b
def ws_read(sock):
    h=sock.recv(2)
    if len(h)<2:return None
    ln=h[1]&127; masked=h[1]&128
    if ln==126: ln=struct.unpack('!H',sock.recv(2))[0]
    elif ln==127: ln=struct.unpack('!Q',sock.recv(8))[0]
    key=sock.recv(4) if masked else b''; data=b''
    while len(data)<ln:
        z=sock.recv(ln-len(data))
        if not z:return None
        data+=z
    if masked:data=bytes(v^key[i%4] for i,v in enumerate(data))
    if h[0]&15==8:return None
    return json.loads(data.decode())
def ws_emit(channel_id,event):
    frame=ws_frame(event)
    with WS_LOCK:
        for sock,cid in list(WS_CLIENTS):
            if cid==channel_id:
                try:sock.sendall(frame)
                except: WS_CLIENTS.remove((sock,cid))
class H(BaseHTTPRequestHandler):
    server_version='Huddle/1'
    def log_message(self,*a): pass
    def sendj(self,status,obj):
        b=json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0')); return json.loads(self.rfile.read(n) or b'{}')
    def auth(self,required=True):
        x=self.headers.get('Authorization','')
        tok=x[7:] if x.startswith('Bearer ') else ''
        c=db(); r=c.execute('SELECT * FROM users WHERE token=?',(tok,)).fetchone()
        if not r and required: self.sendj(401,{'error':'unauthorized'}); return None
        return r
    def do_GET(self):
        p=urlparse(self.path).path
        if p=='/api/ws':
            from urllib.parse import parse_qs
            q=parse_qs(urlparse(self.path).query); tok=(q.get('token',[''])[0])
            c=db(); u=c.execute('SELECT id FROM users WHERE token=?',(tok,)).fetchone()
            if not u:self.sendj(401,{'error':'unauthorized'});return
            key=self.headers.get('Sec-WebSocket-Key','')
            if not key:self.sendj(400,{'error':'websocket required'});return
            import hashlib
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols');self.send_header('Upgrade','websocket');self.send_header('Connection','Upgrade');self.send_header('Sec-WebSocket-Accept',accept);self.end_headers()
            sock=self.connection; subscribed=None
            try:
                while True:
                    msg=ws_read(sock)
                    if not msg:break
                    typ=msg.get('type'); cid=int(msg.get('channel_id',0))
                    c=db(); head=c.execute('SELECT event_id FROM channel_events WHERE channel_id=?',(cid,)).fetchone()
                    head=head['event_id'] if head else 0
                    if typ=='subscribe':
                        subscribed=cid
                        with WS_LOCK: WS_CLIENTS.append((sock,cid))
                        sock.sendall(ws_frame({'type':'subscribed','channel_id':cid,'head_event_id':head}))
                    elif typ=='resume':
                        sock.sendall(ws_frame({'type':'resumed','channel_id':cid,'head_event_id':head}))
            except Exception: pass
            finally:
                with WS_LOCK:
                    WS_CLIENTS[:]=[(x,y) for x,y in WS_CLIENTS if x is not sock]
            return
        if p.startswith('/api/workspaces/') and p != '/api/workspaces/':
            r=self.auth()
            if not r:return
            parts=p.split('/')
            slug=parts[3] if len(parts)>3 else ''
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:self.sendj(404,{'error':'not found'}); return
            mem=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone()
            if not mem:self.sendj(403,{'error':'not a member'}); return
            if len(parts)==5 and parts[4]=='members':
                rows=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall()
                self.sendj(200,{'members':[dict(x) for x in rows]}); return
            if len(parts)==4:
                chans=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],urlparse(self.path).query.find('include_archived')>=0)).fetchall()
                self.sendj(200,{'workspace':{'id':w['id'],'slug':w['slug'],'name':w['name'],'owner_id':w['owner_id'],'join_mode':w['join_mode'] or 'open'},'channels':[{'id':x['id'],'workspace_id':x['workspace_id'],'name':x['name'],'is_private':bool(x['is_private']),'is_dm':False,'topic':x['topic'] or '','is_archived':bool(x['is_archived'])} for x in chans],'read_state':[]}); return
        if p.startswith('/api/channels/') and p.endswith('/pins'):
            r=self.auth()
            if not r:return
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            member=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone()
            owner=c.execute('SELECT 1 FROM workspaces WHERE id=? AND owner_id=?',(ch['workspace_id'],r['id'])).fetchone()
            if not member and (ch['is_private'] or not owner):self.sendj(403,{'error':'forbidden'});return
            rows=c.execute('SELECT p.*,m.body,m.channel_id,m.author_id,m.created_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall()
            pins=[{'message':{'id':x['message_id'],'channel_id':x['channel_id'],'author_id':x['author_id'],'body':x['body'],'created_at':iso(x['created_at'])},'pinned_by':x['pinned_by'],'pinned_at':iso(x['pinned_at'])} for x in rows]
            self.sendj(200,{'pins':pins,'next_cursor':None});return
        if p.startswith('/api/files/'):
            r=self.auth()
            if not r:return
            parts=p.split('/')
            try: fid=int(parts[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone()
            if not f:self.sendj(404,{'error':'not found'});return
            if len(parts)>4 and parts[4]=='download':
                self.send_response(200); self.send_header('Content-Type',f['content_type'] or 'application/octet-stream'); self.send_header('Content-Disposition','attachment; filename="'+f['filename'].replace('"','')+'"'); self.send_header('Content-Length',str(f['size'])); self.end_headers(); self.wfile.write(f['data']); return
            self.sendj(200,{'file':{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':iso(f['created_at'])}});return
        if p.startswith('/api/channels/') and p.endswith('/members'):
            r=self.auth()
            if not r:return
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            rows=c.execute('SELECT u.* FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(ch['workspace_id'],)).fetchall()
            self.sendj(200,{'members':[user(x) for x in rows]});return
        if p.startswith('/api/workspaces/') and (p.endswith('/groups') or p.endswith('/invitations')):
            r=self.auth()
            if not r:return
            parts=p.split('/'); slug=parts[3]; kind=parts[4]; c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:self.sendj(404,{'error':'not found'});return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone()
            if not m:self.sendj(403,{'error':'forbidden'});return
            if kind=='groups':
                rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall()
                self.sendj(200,{'groups':[{'id':x['id'],'handle':x['handle'],'name':x['name'],'member_user_ids':[int(v) for v in (x['user_ids'] or '').split(',') if v]} for x in rows]});return
            if m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'});return
            rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at IS NULL OR expires_at>?) AND uses<max_uses',(w['id'],now())).fetchall()
            self.sendj(200,{'invitations':[{'code':x['code'],'workspace_id':x['workspace_id'],'expires_at':iso(x['expires_at']) if x['expires_at'] else None,'max_uses':x['max_uses'],'uses':x['uses'],'invited_user_id':x['invited_user_id']} for x in rows]});return
        if p=='/api/search':
            r=self.auth()
            if not r:return
            q=urlparse(self.path).query
            from urllib.parse import parse_qs
            term=parse_qs(q).get('q',[''])[0]
            c=db(); rows=c.execute('SELECT m.* FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN members mb ON mb.workspace_id=ch.workspace_id WHERE mb.user_id=? AND m.deleted=0 AND m.body LIKE ? ORDER BY m.id DESC',(r['id'],'%'+term+'%')).fetchall()
            self.sendj(200,{'results':[message_obj(c,x) for x in rows],'next_cursor':None});return
        if p.startswith('/api/channels/') and p.endswith('/read'):
            r=self.auth()
            if not r:return
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); row=c.execute('SELECT * FROM read_states WHERE user_id=? AND channel_id=?',(r['id'],cid)).fetchone()
            last=row['last_read_event_id'] if row else 0
            self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':last,'unread_count':0,'mention_count':0}});return
        if p=='/api/health':
            self.sendj(200,{'status':'ok','node_id':self.server.node_id}); return
        if p=='/':
            html='''<!doctype html><html><head><title>Huddle</title></head><body><main id="app"><h1>Huddle</h1><p>Team chat</p></main></body></html>'''
            b=html.encode(); self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        if p=='/api/auth/me':
            r=self.auth()
            if r:self.sendj(200,{'user':user(r)})
            return
        if p.startswith('/api/users/') and p != '/api/users/me':
            if not self.auth(): return
            try: uid=int(p.rsplit('/',1)[1])
            except ValueError: self.sendj(404,{'error':'not found'}); return
            c=db(); row=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            if not row: self.sendj(404,{'error':'not found'})
            else: self.sendj(200,{'user':user(row)})
            return
        if p=='/api/auth/login':
            self.sendj(405,{'error':'method not allowed'}); return
        if p=='/api/workspaces':
            r=self.auth()
            if not r:return
            c=db(); rows=c.execute('SELECT * FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(r['id'],)).fetchall()
            self.sendj(200,{'workspaces':[{'id':x['id'],'slug':x['slug'],'name':x['name'],'owner_id':x['owner_id'],'join_mode':x['join_mode'] or 'open'} for x in rows]}); return
        self.sendj(404,{'error':'not found'})
    def do_POST(self):
        p=urlparse(self.path).path
        if p=='/api/auth/register':
            try:
                x=self.body(); un=x.get('username',''); pw=x.get('password','')
                if not re.fullmatch(r'[A-Za-z0-9_]{1,32}',un) or len(pw)<8: self.sendj(400,{'error':'invalid registration'}); return
                tok=uuid.uuid4().hex+uuid.uuid4().hex[:4]; c=db()
                cur=c.execute('INSERT INTO users(username,password,display_name,token) VALUES(?,?,?,?)',(un,pw,x.get('display_name') or un,tok)); c.commit()
                r=c.execute('SELECT * FROM users WHERE id=?',(cur.lastrowid,)).fetchone(); self.sendj(201,{'user':user(r),'token':tok})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'username exists'})
            return
        if p=='/api/auth/login':
            x=self.body(); c=db(); r=c.execute('SELECT * FROM users WHERE username=? AND password=?',(x.get('username'),x.get('password'))).fetchone()
            if not r:self.sendj(401,{'error':'invalid credentials'}); return
            self.sendj(200,{'user':user(r),'token':r['token']}); return
        r=self.auth()
        if not r:return
        if p.startswith('/api/workspaces/') and p.endswith('/groups'):
            slug=p.split('/')[3]; x=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
            if not w:self.sendj(404,{'error':'not found'});return
            if not m:self.sendj(403,{'error':'forbidden'});return
            handle=x.get('handle',''); name=x.get('name',''); ids=x.get('user_ids',[])
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',handle) or not isinstance(ids,list):self.sendj(400,{'error':'invalid group'});return
            try:
                cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],handle,name,r['id'],','.join(str(int(v)) for v in ids)));c.commit()
                self.sendj(201,{'group':{'id':cur.lastrowid,'handle':handle,'name':name,'member_user_ids':[int(v) for v in ids]}})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'group exists'})
            return
        if p.startswith('/api/workspaces/') and p.endswith('/invitations'):
            slug=p.split('/')[3]; x=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
            if not w:self.sendj(404,{'error':'not found'});return
            if not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'});return
            code=uuid.uuid4().hex[:12]; exp=now()+int(x.get('expires_in_seconds',604800)); maxuses=int(x.get('max_uses',1)); target=x.get('invited_user_id')
            if not target and x.get('invited_username'):
                u=c.execute('SELECT id FROM users WHERE username=?',(x['invited_username'],)).fetchone(); target=u['id'] if u else None
            c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w['id'],r['id'],exp,maxuses,0,target));c.commit()
            self.sendj(201,{'invitation':{'code':code,'workspace_id':w['id'],'expires_at':iso(exp),'max_uses':maxuses,'uses':0,'invited_user_id':target}});return
        if p.startswith('/api/invitations/') and p.endswith('/accept'):
            code=p.split('/')[3]; c=db(); inv=c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone()
            if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<now()):self.sendj(404,{'error':'not found'});return
            if inv['invited_user_id'] and inv['invited_user_id']!=r['id']:self.sendj(403,{'error':'targeted invite'});return
            c.execute('INSERT OR REPLACE INTO members VALUES(?,?,?)',(r['id'],inv['workspace_id'],'member'));c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(code,));c.commit();self.sendj(200,{'workspace_id':inv['workspace_id'],'accepted':True});return
        if p=='/api/dms':
            x=self.body()
            try: other=int(x.get('user_id'))
            except: self.sendj(400,{'error':'user_id required'});return
            c=db()
            if not c.execute('SELECT 1 FROM users WHERE id=?',(other,)).fetchone():self.sendj(404,{'error':'user not found'});return
            a,b=sorted((r['id'],other)); row=c.execute('SELECT id FROM dm_channels WHERE user_a=? AND user_b=?',(a,b)).fetchone()
            if not row:
                cur=c.execute('INSERT INTO dm_channels(user_a,user_b) VALUES(?,?)',(a,b));c.commit();cid=cur.lastrowid
            else: cid=row['id']
            self.sendj(200,{'channel_id':cid});return
        if p=='/api/files':
            ctype=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ctype:self.sendj(400,{'error':'multipart required'});return
            import re as _re
            mm=_re.search(r'boundary=([^;]+)',ctype)
            if not mm:self.sendj(400,{'error':'multipart required'});return
            n=int(self.headers.get('Content-Length','0'))
            if n>11*1024*1024:self.rfile.read(n);self.sendj(413,{'error':'file too large'});return
            raw=self.rfile.read(n); boundary=('--'+mm.group(1).strip().strip('"')).encode()
            chunks=raw.split(boundary); part=None
            for chunk in chunks:
                if b'Content-Disposition:' in chunk and b'name="file"' in chunk:
                    part=chunk;break
            if not part:self.sendj(400,{'error':'file required'});return
            head,sep,data=part.partition(b'\r\n\r\n')
            if not sep:self.sendj(400,{'error':'invalid multipart'});return
            data=data.rstrip(b'\r\n-')
            dm=_re.search(br'filename="([^"]*)"',head)
            cm=_re.search(br'Content-Type:\s*([^\r\n]+)',head,re.I)
            filename=(dm.group(1).decode('utf-8','replace') if dm else 'upload')
            filetype=(cm.group(1).decode('ascii','replace').strip() if cm else 'application/octet-stream')
            if len(data)>10*1024*1024:self.sendj(413,{'error':'file too large'});return
            c=db();cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(r['id'],filename,filetype,len(data),now(),data));c.commit()
            f=c.execute('SELECT * FROM files WHERE id=?',(cur.lastrowid,)).fetchone()
            self.sendj(201,{'file':{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':iso(f['created_at'])}});return
        if p.startswith('/api/channels/') and p.endswith('/read'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            x=self.body(); val=int(x.get('last_read_event_id',0)); c=db()
            old=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(r['id'],cid)).fetchone()
            val=max(val,old['last_read_event_id'] if old else 0)
            c.execute('INSERT INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=excluded.last_read_event_id',(r['id'],cid,val));c.commit()
            self.sendj(200,{'read_state':{'channel_id':cid,'last_read_event_id':val,'unread_count':0,'mention_count':0}});return
        if p=='/api/workspaces':
            try:
                x=self.body(); slug=x.get('slug',''); name=x.get('name','')
                if not re.fullmatch(r'[a-z0-9-]{2,32}',slug): self.sendj(400,{'error':'invalid slug'}); return
                c=db(); cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,name,r['id'])); wid=cur.lastrowid
                c.execute('INSERT INTO members VALUES(?,?,?)',(r['id'],wid,'owner')); c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.commit()
                self.sendj(201,{'workspace':{'id':wid,'slug':slug,'name':name,'owner_id':r['id'],'join_mode':'open'},'general_channel':{'id':cid,'workspace_id':wid,'name':'general','is_private':False,'is_dm':False,'topic':'','is_archived':False}})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'workspace exists'})
            return
        if p.startswith('/api/channels/') and p.endswith('/messages'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if ch['is_archived']:self.sendj(423,{'error':'archived'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            x=self.body(); body=x.get('body','')
            if not isinstance(body,str) or not body.strip():self.sendj(400,{'error':'empty body'});return
            if body.startswith('/') and not body.startswith('//'):
                cmd=body.split(' ',1)[0]; arg=body[len(cmd):].strip()
                if cmd=='/me':
                    if not arg:self.sendj(400,{'error':'text required'});return
                elif cmd=='/shrug': body=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
                elif cmd in ('/topic','/invite','/archive','/unarchive'): self.sendj(201,{'message':None});return
                else:self.sendj(400,{'error':'unknown command'});return
            parent=x.get('parent_id'); file_ids=x.get('file_ids') or []
            if not isinstance(file_ids,list):self.sendj(400,{'error':'invalid file_ids'});return
            for fid in file_ids:
                f=c.execute('SELECT uploader_id FROM files WHERE id=?',(fid,)).fetchone()
                if not f or f['uploader_id']!=r['id']:self.sendj(400,{'error':'invalid attachment'});return
            cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at) VALUES(?,?,?,?,?)',(cid,r['id'],body,parent,now()))
            c.execute('INSERT INTO channel_events(channel_id,event_id) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET event_id=event_id+1'); c.commit()
            ev=c.execute('SELECT event_id FROM channel_events WHERE channel_id=?',(cid,)).fetchone()['event_id']
            row=c.execute('SELECT * FROM messages WHERE id=?',(cur.lastrowid,)).fetchone()
            obj=message_obj(c,row)
            import re as _re
            names=set(_re.findall(r'(?<![\\w@])@([A-Za-z0-9_]+)',body))
            obj['mentions']=[u['id'] for u in c.execute('SELECT id FROM users WHERE username IN (%s)'%(','.join('?'*len(names)) if names else "''"),tuple(names)).fetchall()] if names else []
            ws_emit(cid,{'type':'message.reply' if parent else 'message.created','event_id':ev,'channel_id':cid,'message':obj}); self.sendj(201,{'message':obj});return
        if p.startswith('/api/messages/') and p.endswith('/reactions'):
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); msg=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not msg:self.sendj(404,{'error':'not found'});return
            emoji=self.body().get('emoji','')
            if not emoji:self.sendj(400,{'error':'emoji required'});return
            c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,r['id'],emoji));c.commit()
            rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)).fetchall()
            self.sendj(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in x['ids'].split(',')]} for x in rs]});return
        if p.startswith('/api/messages/') and p.endswith('/reactions/')==False and p.count('/')==4:
            r=self.auth()
            if not r:return
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); row=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not row:self.sendj(404,{'error':'not found'});return
            if row['author_id']!=r['id']:self.sendj(403,{'error':'forbidden'});return
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,));c.commit();self.sendj(200,{'deleted':True});return
        if p.startswith('/api/messages/') and '/reactions/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/');mid=int(parts[3]);emoji=parts[5];c=db();c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,r['id'],emoji));c.commit()
            rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)).fetchall()
            self.sendj(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in x['ids'].split(',')]} for x in rs]});return
        if p.startswith('/api/messages/') and p.endswith('/pin'):
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db();msg=c.execute('SELECT m.*,ch.workspace_id FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(mid,)).fetchone()
            if not msg:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(msg['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(mid,r['id'],now()));c.commit()
            pin=c.execute('SELECT * FROM pins WHERE message_id=?',(mid,)).fetchone()
            self.sendj(200,{'pin':{'message_id':mid,'pinned_by':pin['pinned_by'],'pinned_at':iso(pin['pinned_at'])}});return
        if p.startswith('/api/channels/') and p.endswith('/join'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'}); return
            c=db(); ch=c.execute('SELECT c.*,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'}); return
            existing=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone()
            if existing and existing['role']=='guest': self.sendj(403,{'error':'guest cannot join'}); return
            if not existing:
                if ch['join_mode']!='open' or ch['is_private']: self.sendj(403,{'error':'forbidden'}); return
                c.execute('INSERT INTO members VALUES(?,?,?)',(r['id'],ch['workspace_id'],'member')); c.commit()
            self.sendj(200,{'channel':{'id':cid,'workspace_id':ch['workspace_id'],'name':ch['name'],'is_private':bool(ch['is_private']),'is_dm':False,'topic':ch['topic'] or '','is_archived':bool(ch['is_archived'])}}); return
        if p.startswith('/api/workspaces/') and p.endswith('/channels'):
            slug=p.split('/')[3]; c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
            if not w:self.sendj(404,{'error':'not found'}); return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone()
            if not m or m['role']=='guest':self.sendj(403,{'error':'forbidden'});return
            x=self.body(); name=x.get('name','')
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name):self.sendj(400,{'error':'invalid name'});return
            topic=x.get('topic','')
            if not isinstance(topic,str) or len(topic)>250:self.sendj(400,{'error':'invalid topic'});return
            private=bool(x.get('is_private',False))
            if private and m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'});return
            try:
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(private),topic));c.commit()
                self.sendj(201,{'channel':{'id':cur.lastrowid,'workspace_id':w['id'],'name':name,'is_private':private,'is_dm':False,'topic':x.get('topic',''),'is_archived':False}})
            except sqlite3.IntegrityError:self.sendj(409,{'error':'channel exists'})
            return
        if p.startswith('/api/channels/') and p.endswith('/members'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'}); return
            c=db(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            rows=c.execute('SELECT u.* FROM members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(ch['workspace_id'],)).fetchall()
            self.sendj(200,{'members':[user(x) for x in rows]});return
        if p.startswith('/api/channels/') and p.endswith('/leave'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db();ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            c.execute('DELETE FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id']));c.commit()
            self.sendj(200,{'channel':{'id':cid,'workspace_id':ch['workspace_id'],'name':ch['name'],'is_private':bool(ch['is_private']),'is_dm':False,'topic':ch['topic'] or '','is_archived':bool(ch['is_archived'])}});return
        if p.startswith('/api/channels/') and (p.endswith('/archive') or p.endswith('/unarchive')):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db();ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if ch['owner_id']!=r['id']:self.sendj(403,{'error':'owner only'});return
            archived=1 if p.endswith('/archive') else 0;c.execute('UPDATE channels SET is_archived=? WHERE id=?',(archived,cid));c.commit()
            self.sendj(200,{'channel':{'id':cid,'workspace_id':ch['workspace_id'],'name':ch['name'],'is_private':bool(ch['is_private']),'is_dm':False,'topic':ch['topic'] or '','is_archived':bool(archived)}});return
        if p.startswith('/api/channels/') and p.endswith('/pins'):
            try: cid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db();ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            rows=c.execute('SELECT p.*,m.body,m.channel_id,m.author_id,m.created_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall()
            self.sendj(200,{'pins':[{'message':{'id':x['message_id'],'channel_id':x['channel_id'],'author_id':x['author_id'],'body':x['body'],'created_at':iso(x['created_at'])},'pinned_by':x['pinned_by'],'pinned_at':iso(x['pinned_at'])} for x in rows],'next_cursor':None});return
        self.sendj(404,{'error':'not found'})
    def do_PATCH(self):
        p=urlparse(self.path).path
        if p.startswith('/api/workspaces/') and '/groups/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/'); slug=parts[3]; handle=parts[5]; x=self.body(); c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone() if w else None
            if not w or not g:self.sendj(404,{'error':'not found'});return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone()
            if not m or (m['role']!='owner' and g['creator_id']!=r['id']):self.sendj(403,{'error':'forbidden'});return
            vals=[]; args=[]
            if 'name' in x: vals.append('name=?');args.append(x['name'])
            if 'user_ids' in x:
                if not isinstance(x['user_ids'],list):self.sendj(400,{'error':'invalid user_ids'});return
                vals.append('user_ids=?');args.append(','.join(str(int(v)) for v in x['user_ids']))
            if vals:c.execute('UPDATE groups SET '+','.join(vals)+' WHERE id=?',tuple(args)+(g['id'],));c.commit()
            g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone()
            self.sendj(200,{'group':{'id':g['id'],'handle':g['handle'],'name':g['name'],'member_user_ids':[int(v) for v in (g['user_ids'] or '').split(',') if v]}});return
        if p.startswith('/api/workspaces/') and '/members/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/'); slug=parts[3]; uid=int(parts[5]); x=self.body(); role=x.get('role')
            if role not in ('owner','admin','member','guest'):self.sendj(400,{'error':'invalid role'});return
            c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); me=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone(); target=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],uid)).fetchone()
            if not w or not me or not target:self.sendj(404,{'error':'not found'});return
            if role=='owner' or uid==w['owner_id'] or me['role'] not in ('owner','admin') or (me['role']=='admin' and target['role']=='admin'):self.sendj(403 if role!='owner' else 400,{'error':'forbidden'});return
            c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],uid));c.commit();self.sendj(200,{'member':{'user_id':uid,'role':role}});return
        if p.startswith('/api/workspaces/') and p.count('/')==3:
            r=self.auth()
            if not r:return
            slug=p.split('/')[3]; c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
            if not w:self.sendj(404,{'error':'not found'});return
            if not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'});return
            x=self.body(); vals={k:x[k] for k in ('name','join_mode') if k in x}
            if 'join_mode' in vals and vals['join_mode'] not in ('open','invite_only'):self.sendj(400,{'error':'invalid join_mode'});return
            if vals:c.execute('UPDATE workspaces SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(w['id'],));c.commit()
            w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone();self.sendj(200,{'workspace':{'id':w['id'],'slug':w['slug'],'name':w['name'],'owner_id':w['owner_id'],'join_mode':w['join_mode']}});return
        if p.startswith('/api/messages/') and not p.endswith('/pin'):
            r=self.auth()
            if not r:return
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); row=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
            if not row:self.sendj(404,{'error':'not found'});return
            if row['author_id']!=r['id']:self.sendj(403,{'error':'forbidden'});return
            body=self.body().get('body','')
            if not body.strip():self.sendj(400,{'error':'empty body'});return
            c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,iso(),mid));c.commit()
            self.sendj(200,{'message':message_obj(c,c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())});return
        if p.startswith('/api/channels/') and p.count('/')==3:
            r=self.auth()
            if not r:return
            try:cid=int(p.split('/')[3])
            except:self.sendj(404,{'error':'not found'});return
            c=db();ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone()
            if not ch:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],r['id'])).fetchone() and ch['owner_id']!=r['id']:self.sendj(403,{'error':'forbidden'});return
            x=self.body();topic=x.get('topic')
            if not isinstance(topic,str) or len(topic)>250:self.sendj(400,{'error':'invalid topic'});return
            c.execute('UPDATE channels SET topic=? WHERE id=?',(topic,cid));c.commit()
            self.sendj(200,{'channel':{'id':cid,'workspace_id':ch['workspace_id'],'name':ch['name'],'is_private':bool(ch['is_private']),'is_dm':False,'topic':topic,'is_archived':bool(ch['is_archived'])}});return
        if p=='/api/users/me':
            r=self.auth()
            if not r:return
            x=self.body()
            allowed={'display_name':200,'timezone':64,'avatar_url':500,'status_text':250,'status_emoji':32}
            vals={}
            for k,maxlen in allowed.items():
                if k in x:
                    v=x[k]
                    if not isinstance(v,str) or len(v)>maxlen:
                        self.sendj(400,{'error':'invalid profile field'}); return
                    vals[k]=v
            if 'timezone' in vals:
                try:
                    from zoneinfo import ZoneInfo
                    ZoneInfo(vals['timezone'])
                except Exception:
                    self.sendj(400,{'error':'invalid timezone'}); return
            if not vals:
                self.sendj(400,{'error':'no valid fields'}); return
            c=db(); c.execute('UPDATE users SET '+','.join(k+'=?' for k in vals)+' WHERE id=?',tuple(vals.values())+(r['id'],)); c.commit()
            row=c.execute('SELECT * FROM users WHERE id=?',(r['id'],)).fetchone()
            self.sendj(200,{'user':user(row)}); return
        self.sendj(404,{'error':'not found'})
    def do_DELETE(self):
        p=urlparse(self.path).path
        if p.startswith('/api/workspaces/') and '/groups/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/');slug=parts[3];handle=parts[5];c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone();g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone() if w else None
            if not w or not g:self.sendj(200,{'deleted':True});return
            m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone()
            if not m or (m['role']!='owner' and g['creator_id']!=r['id']):self.sendj(403,{'error':'forbidden'});return
            c.execute('DELETE FROM groups WHERE id=?',(g['id'],));c.commit();self.sendj(200,{'deleted':True});return
        if p.startswith('/api/workspaces/') and '/invitations/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/');slug=parts[3];code=parts[5];c=db();w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone();m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],r['id'])).fetchone() if w else None
            if not w or not m or m['role'] not in ('owner','admin'):self.sendj(403,{'error':'forbidden'});return
            c.execute('UPDATE invitations SET revoked=1 WHERE code=? AND workspace_id=?',(code,w['id']));c.commit();self.sendj(200,{'deleted':True});return

        if p.startswith('/api/messages/') and '/reactions/' in p:
            r=self.auth()
            if not r:return
            parts=p.split('/')
            try: mid=int(parts[3]); emoji=parts[5]
            except: self.sendj(404,{'error':'not found'});return
            from urllib.parse import unquote
            emoji=unquote(emoji)
            c=db(); c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,r['id'],emoji)); c.commit()
            rows=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)).fetchall()
            self.sendj(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in x['ids'].split(',')]} for x in rows]});return
        if p.startswith('/api/messages/') and p.count('/')==3 and not p.endswith('/pin'):
            r=self.auth()
            if not r:return
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); row=c.execute('SELECT m.*,w.owner_id FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE m.id=?',(mid,)).fetchone()
            if not row:self.sendj(404,{'error':'not found'});return
            if row['author_id']!=r['id'] and row['owner_id']!=r['id']:self.sendj(403,{'error':'forbidden'});return
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,)); c.execute('DELETE FROM reactions WHERE message_id=?',(mid,)); c.commit()
            self.sendj(200,{'deleted':True});return
        if p.startswith('/api/messages/') and p.endswith('/pin'):
            r=self.auth()
            if not r:return
            try: mid=int(p.split('/')[3])
            except: self.sendj(404,{'error':'not found'});return
            c=db(); msg=c.execute('SELECT m.*,ch.workspace_id FROM messages m JOIN channels ch ON ch.id=m.channel_id WHERE m.id=?',(mid,)).fetchone()
            if not msg:self.sendj(404,{'error':'not found'});return
            if not c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(msg['workspace_id'],r['id'])).fetchone():self.sendj(403,{'error':'forbidden'});return
            c.execute('DELETE FROM pins WHERE message_id=?',(mid,));c.commit();self.sendj(200,{'unpinned':True});return
        self.sendj(404,{'error':'not found'})
def main():
    port=int(sys.argv[1]); node=port-8000
    db(); s=ThreadingHTTPServer(('127.0.0.1',port),H); s.node_id=node
    s.serve_forever()
if __name__=='__main__': main()
