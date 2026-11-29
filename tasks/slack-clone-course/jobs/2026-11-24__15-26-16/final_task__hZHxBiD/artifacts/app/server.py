#!/usr/bin/env python3
import os, sys, json, sqlite3, hashlib, secrets, re, threading, time, socket, base64, struct, mimetypes
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

APP='/app'
DB='/app/data/huddle.sqlite3'
os.makedirs('/app/data', exist_ok=True)
os.makedirs('/app/data/files', exist_ok=True)
db_lock=threading.RLock()
ws_lock=threading.RLock(); ws_clients=[]
ircs_lock=threading.RLock(); irc_clients=[]

def now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def conn():
    c=sqlite3.connect(DB, timeout=30, check_same_thread=False)
    c.row_factory=sqlite3.Row
    return c
def init_db():
    with db_lock:
        c=conn()
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          password TEXT NOT NULL, display_name TEXT NOT NULL, timezone TEXT DEFAULT 'UTC',
          avatar_url TEXT DEFAULT '', status_text TEXT DEFAULT '', status_emoji TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,created_at TEXT);
        CREATE TABLE IF NOT EXISTS workspaces(id INTEGER PRIMARY KEY AUTOINCREMENT,slug TEXT UNIQUE NOT NULL,
          name TEXT NOT NULL,owner_id INTEGER NOT NULL,join_mode TEXT DEFAULT 'open');
        CREATE TABLE IF NOT EXISTS members(workspace_id INTEGER,user_id INTEGER,role TEXT DEFAULT 'member',
          PRIMARY KEY(workspace_id,user_id));
        CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,
          name TEXT NOT NULL,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT DEFAULT '',
          is_archived INTEGER DEFAULT 0,UNIQUE(workspace_id,name));
        CREATE TABLE IF NOT EXISTS channel_members(channel_id INTEGER,user_id INTEGER,PRIMARY KEY(channel_id,user_id));
        CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id INTEGER,author_id INTEGER,
          body TEXT,parent_id INTEGER,created_at TEXT,edited_at TEXT,deleted INTEGER DEFAULT 0,event_id INTEGER);
        CREATE TABLE IF NOT EXISTS channel_seq(channel_id INTEGER PRIMARY KEY,event_id INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS reactions(message_id INTEGER,user_id INTEGER,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji));
        CREATE TABLE IF NOT EXISTS pins(message_id INTEGER PRIMARY KEY,pinned_by INTEGER,pinned_at TEXT);
        CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uploader_id INTEGER,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,path TEXT);
        CREATE TABLE IF NOT EXISTS dms(id INTEGER PRIMARY KEY AUTOINCREMENT,user_a INTEGER,user_b INTEGER,channel_id INTEGER,UNIQUE(user_a,user_b));
        CREATE TABLE IF NOT EXISTS message_files(message_id INTEGER,file_id INTEGER UNIQUE);
        CREATE TABLE IF NOT EXISTS read_states(user_id INTEGER,channel_id INTEGER,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id));
        CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY AUTOINCREMENT,workspace_id INTEGER,handle TEXT, name TEXT,creator_id INTEGER,user_ids TEXT DEFAULT '[]',UNIQUE(workspace_id,handle));
        CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id INTEGER,created_by INTEGER,invited_user_id INTEGER,expires_at REAL,max_uses INTEGER DEFAULT 1,uses INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
        '''); c.commit(); c.close()
init_db()

def user_obj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def ws_obj(r): return {k:r[k] for k in ('id','slug','name','owner_id','join_mode')}
def channel_obj(r):
    return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),
      'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}
def hashpw(p): return hashlib.sha256(p.encode()).hexdigest()

def ws_send(sock,obj):
    b=json.dumps(obj,separators=(',',':')).encode(); n=len(b)
    if n<126: h=bytes([0x81,n])
    elif n<65536: h=bytes([0x81,126])+struct.pack('!H',n)
    else: h=bytes([0x81,127])+struct.pack('!Q',n)
    sock.sendall(h+b)
def ws_recv(sock):
    h=sock.recv(2)
    if len(h)<2: return None
    ln=h[1]&127; masked=h[1]&128
    if ln==126: ln=struct.unpack('!H',sock.recv(2))[0]
    elif ln==127: ln=struct.unpack('!Q',sock.recv(8))[0]
    key=sock.recv(4) if masked else b''; b=b''
    while len(b)<ln:
        x=sock.recv(ln-len(b))
        if not x: return None
        b+=x
    if masked: b=bytes(v^key[i%4] for i,v in enumerate(b))
    if h[0]&15==8: return None
    try:return json.loads(b)
    except:return {}
def ws_loop(sock,user):
    subscribed=set()
    with ws_lock: ws_clients.append((sock,subscribed))
    try:
        while True:
            x=ws_recv(sock)
            if x is None: break
            typ=x.get('type'); cid=x.get('channel_id')
            if typ=='subscribe' and cid is not None:
                subscribed.add(int(cid))
                with db_lock:
                    c=conn(); head=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); c.close()
                ws_send(sock,{'type':'subscribed','channel_id':cid,'head_event_id':head['event_id'] if head else 0})
            elif typ=='resume' and cid is not None:
                with db_lock:
                    c=conn(); head=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); c.close()
                ws_send(sock,{'type':'resumed','channel_id':cid,'head_event_id':head['event_id'] if head else 0})
    except Exception: pass
    finally:
        with ws_lock:
            ws_clients[:]=[x for x in ws_clients if x[0] is not sock]
        try:sock.close()
        except:pass
def irc_send(sock,line):
    try: sock.sendall((line+'\r\n').encode())
    except: pass
def irc_channel_name(cid):
    with db_lock:
        c=conn(); r=c.execute('SELECT w.slug,ch.name FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE ch.id=?',(cid,)).fetchone(); c.close()
    return ('#'+r['slug']+'/'+r['name']) if r else None
def irc_broadcast(cid,body,author_id=None):
    name=irc_channel_name(cid)
    if not name: return
    with ircs_lock:
        for x in list(irc_clients):
            if x.channel_id==cid and x.registered:
                irc_send(x.sock,':'+x.nick+'!'+str(x.user_id)+'@localhost PRIVMSG '+name+' :'+body)

class IRCConn:
    def __init__(self,sock,addr):
        self.sock=sock; self.addr=addr; self.pass_token=None; self.nick=None; self.user_id=None
        self.registered=False; self.channel_id=None
    def send(self,line): irc_send(self.sock,line)

def irc_lookup(name):
    if not name.startswith('#') or '/' not in name: return None
    slug,chname=name[1:].split('/',1)
    with db_lock:
        c=conn(); r=c.execute('SELECT ch.id,w.slug,ch.name,ch.topic FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=? AND ch.is_dm=0',(slug,chname)).fetchone(); c.close()
    return r
def irc_register(x):
    if x.registered or not x.pass_token or not x.nick: return
    with db_lock:
        c=conn(); u=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(x.pass_token,)).fetchone(); c.close()
    if not u: x.send(':huddle 464 * :Password incorrect'); return
    x.user_id=u['id']; x.registered=True
    for n,msg in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0 oi'),('005','CHANTYPES=# :are supported by this server')]:
        x.send(':huddle '+n+' '+x.nick+' :'+msg)
    x.send(':huddle 422 '+x.nick+' :MOTD File is missing')

def irc_client(sock,addr):
    x=IRCConn(sock,addr)
    with ircs_lock: irc_clients.append(x)
    buf=b''
    try:
        while True:
            z=sock.recv(4096)
            if not z: break
            buf+=z
            while b'\n' in buf:
                raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r')
                if not line: continue
                parts=line.split(' '); cmd=parts[0].upper(); rest=line[len(parts[0]):].lstrip()
                if cmd=='PASS':
                    x.pass_token=rest.split(' :',1)[-1].strip(); irc_register(x)
                elif cmd=='NICK':
                    nick=rest.strip().lstrip(':')
                    with ircs_lock:
                        collision=any(y is not x and y.nick==nick for y in irc_clients)
                    if collision: x.send(':huddle 433 * '+nick+' :Nickname is already in use')
                    else: x.nick=nick; irc_register(x)
                elif cmd=='USER':
                    irc_register(x)
                elif cmd=='PING': x.send(':'+rest+' PONG huddle :'+rest)
                elif cmd=='PONG': pass
                elif cmd=='JOIN':
                    if not x.registered: continue
                    name=rest.split()[0]; ch=irc_lookup(name)
                    if not ch: x.send(':huddle 403 '+x.nick+' '+name+' :No such channel'); continue
                    x.channel_id=ch['id']; x.send(':'+x.nick+'!'+str(x.user_id)+'@localhost JOIN '+name)
                    with db_lock:
                        c=conn(); names=c.execute('SELECT u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(ch['id'],)).fetchall(); c.close()
                    x.send(':huddle 353 '+x.nick+' = '+name+' :'+(' '.join(r['username'] for r in names)))
                    x.send(':huddle 366 '+x.nick+' '+name+' :End of /NAMES list')
                    x.send(':huddle '+('332 '+x.nick+' '+name+' :'+ch['topic'] if ch['topic'] else '331 '+x.nick+' '+name+' :No topic is set'))
                elif cmd=='NAMES':
                    ch=irc_lookup(rest.split()[0] if rest else '')
                    if ch: x.send(':huddle 353 '+str(x.nick)+' = '+rest+' :'); x.send(':huddle 366 '+str(x.nick)+' '+rest+' :End of /NAMES list')
                    else: x.send(':huddle 403 '+str(x.nick)+' '+rest+' :No such channel')
                elif cmd=='PRIVMSG':
                    if not x.registered or not x.channel_id: continue
                    target,sep,msg=rest.partition(' :'); msg=msg if sep else msg
                    ch=irc_lookup(target)
                    if not ch: x.send(':huddle 403 '+x.nick+' '+target+' :No such channel'); continue
                    with db_lock:
                        c=conn(); seq=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(ch['id'],)).fetchone(); eid=(seq['event_id']+1) if seq else 1
                        if seq:c.execute('UPDATE channel_seq SET event_id=? WHERE channel_id=?',(eid,ch['id']))
                        else:c.execute('INSERT INTO channel_seq VALUES(?,?)',(ch['id'],eid))
                        c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,event_id) VALUES(?,?,?,?,?)',(ch['id'],x.user_id,msg,now(),eid)); c.commit(); c.close()
                    ev={'type':'message.created','event_id':eid,'channel_id':ch['id'],'body':msg,'author_id':x.user_id}; broadcast(ev); irc_broadcast(ch['id'],msg,x.user_id)
                elif cmd in ('WHO','LIST','TOPIC','MODE'): pass
                elif cmd=='QUIT':
                    try: sock.shutdown(socket.SHUT_RDWR)
                    except: pass
                    try: sock.close()
                    except: pass
                    break
                else: x.send(':huddle 421 '+str(x.nick or '*')+' '+cmd+' :Unknown command')
    except: pass
    finally:
        with ircs_lock:
            if x in irc_clients: irc_clients.remove(x)
        try:sock.close()
        except:pass
def run_irc():
    q=socket.socket(); q.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); q.bind(('0.0.0.0',6667)); q.listen(50)
    while True:
        sock,addr=q.accept(); threading.Thread(target=irc_client,args=(sock,addr),daemon=True).start()

def broadcast(ev):
    with ws_lock:
        for sock,subs in list(ws_clients):
            if ev.get('channel_id') in subs:
                try: ws_send(sock,ev)
                except: pass

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    server_version='Huddle/1.0'
    def log_message(self,*a): pass
    def send_json(self,status,obj,headers=None):
        b=json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(b))); self.send_header('Access-Control-Allow-Origin','*')
        if headers:
            for k,v in headers.items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(b)
    def body(self):
        n=int(self.headers.get('Content-Length','0') or 0)
        try: return json.loads(self.rfile.read(n) or b'{}')
        except: return None
    def auth(self):
        h=self.headers.get('Authorization','')
        if not h.startswith('Bearer '): return None
        with db_lock:
            c=conn(); r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(h[7:],)).fetchone(); c.close()
        return r
    def do_OPTIONS(self):
        self.send_response(204); self.send_header('Access-Control-Allow-Origin','*'); self.send_header('Access-Control-Allow-Headers','Authorization,Content-Type'); self.send_header('Access-Control-Allow-Methods','GET,POST,PATCH,DELETE,OPTIONS'); self.end_headers()
    def do_GET(self):
        if self.path.startswith('/api/ws') and self.headers.get('Upgrade','').lower()=='websocket':
            tok=parse_qs(urlparse(self.path).query).get('token',[''])[0]
            with db_lock:
                c=conn(); u=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone(); c.close()
            if not u: self.send_error(401); return
            key=self.headers.get('Sec-WebSocket-Key','')
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
            ws_loop(self.connection,u); return
        p=urlparse(self.path); path=p.path
        if path=='/':
            html=UI; self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(html))); self.end_headers(); self.wfile.write(html); return
        if path=='/api/health':
            self.send_json(200,{'status':'ok','node_id':self.server.node_id}); return
        if path=='/api/auth/me':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            self.send_json(200,{'user':user_obj(u)}); return
        if path.startswith('/api/users/'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: uid=int(path.rsplit('/',1)[1])
            except: self.send_json(404,{'error':'not_found'}); return
            with db_lock:
                c=conn(); r=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone(); c.close()
            if not r: self.send_json(404,{'error':'not_found'}); return
            self.send_json(200,{'user':user_obj(r)}); return
        if path=='/api/workspaces':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            with db_lock:
                c=conn(); rows=c.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall(); c.close()
            self.send_json(200,{'workspaces':[ws_obj(x) for x in rows]}); return
        if path.startswith('/api/workspaces/') and path.count('/')==3:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                inc=parse_qs(p.query).get('include_archived',['0'])[0] in ('1','true')
                ch=c.execute('SELECT * FROM channels WHERE workspace_id=? AND (is_archived=0 OR ?)',(w['id'],inc)).fetchall()
                c.close()
            self.send_json(200,{'workspace':ws_obj(w),'channels':[channel_obj(x) for x in ch],'read_state':[]}); return
        if path.startswith('/api/workspaces/') and path.endswith('/members'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                rows=c.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w['id'],)).fetchall(); c.close()
            self.send_json(200,{'members':[dict(x) for x in rows]}); return
        if path.startswith('/api/channels/') and path.endswith('/members'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: cid=int(path.split('/')[3])
            except: self.send_json(404,{'error':'not_found'}); return
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                rows=c.execute('SELECT u.* FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,)).fetchall(); c.close()
            self.send_json(200,{'members':[user_obj(x) for x in rows]}); return
        if path.startswith('/api/channels/') and path.endswith('/pins'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: cid=int(path.split('/')[3])
            except: self.send_json(404,{'error':'not_found'}); return
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
                if ch['is_private'] and not member: c.close(); self.send_json(403,{'error':'forbidden'}); return
                rows=c.execute('SELECT p.message_id,p.pinned_by,p.pinned_at FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall(); c.close()
            self.send_json(200,{'pins':[dict(x) for x in rows],'next_cursor':None}); return
        if path=='/api/dms':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: other=int((data or {}).get('user_id'))
            except: self.send_json(400,{'error':'invalid_user'}); return
            if other==u['id']: self.send_json(400,{'error':'invalid_user'}); return
            a,b=sorted((u['id'],other))
            with db_lock:
                c=conn(); r=c.execute('SELECT channel_id FROM dms WHERE user_a=? AND user_b=?',(a,b)).fetchone()
                if r: cid=r['channel_id']
                else:
                    c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(a)+'-'+str(b))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                    c.execute('INSERT INTO dms VALUES(NULL,?,?,?)',(a,b,cid)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b)); c.commit()
                c.close()
            self.send_json(200,{'channel_id':cid}); return
        if path=='/api/files':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            n=int(self.headers.get('Content-Length','0') or 0)
            if n>10*1024*1024+4096: self.send_json(413,{'error':'file_too_large'}); return
            raw=self.rfile.read(n); ct=self.headers.get('Content-Type','')
            m=re.search(r'boundary=([^;]+)',ct)
            if not m: self.send_json(400,{'error':'multipart_required'}); return
            boundary=m.group(1).strip('"').encode(); chunks=raw.split(b'--'+boundary); payload=None; filename='upload'
            for part in chunks:
                if b'Content-Disposition' not in part or b'name="file"' not in part: continue
                head,sep,body=part.partition(b'\r\n\r\n')
                fm=re.search(br'filename="([^"]*)"',head)
                if fm: filename=fm.group(1).decode(errors='ignore') or filename
                payload=body.rstrip(b'\r\n-')
            if payload is None: self.send_json(400,{'error':'file_required'}); return
            if len(payload)>10*1024*1024: self.send_json(413,{'error':'file_too_large'}); return
            ct2=mimetypes.guess_type(filename)[0] or 'application/octet-stream'; created=now()
            with db_lock:
                c=conn(); c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],filename,ct2,len(payload),created,'')); fid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; fp=f'/app/data/files/{fid}-{secrets.token_hex(4)}'; open(fp,'wb').write(payload); c.execute('UPDATE files SET path=? WHERE id=?',(fp,fid)); c.commit(); c.close()
            self.send_json(201,{'file':{'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':ct2,'size':len(payload),'created_at':created}}); return
        if path.startswith('/api/files/'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            parts=path.split('/'); fid=int(parts[3]) if len(parts)>3 and parts[3].isdigit() else 0
            with db_lock:
                c=conn(); f=c.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone(); c.close()
            if not f: self.send_json(404,{'error':'not_found'}); return
            if path.endswith('/download'):
                try:
                    b=open(f['path'],'rb').read()
                except: self.send_json(404,{'error':'not_found'}); return
                self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
            self.send_json(200,{'file':{k:f[k] for k in ('id','uploader_id','filename','content_type','size','created_at')}}); return
        if path=='/api/search':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            qtext=parse_qs(p.query).get('q',[''])[0]
            with db_lock:
                c=conn(); rows=c.execute('SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id JOIN channel_members cm ON cm.channel_id=m.channel_id AND cm.user_id=? WHERE m.deleted=0 AND m.body LIKE ? ORDER BY m.id DESC',(u['id'],'%'+qtext+'%')).fetchall(); c.close()
            self.send_json(200,{'results':[{'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'body':r['body'],'created_at':r['created_at']} for r in rows],'next_cursor':None}); return
        if path.startswith('/api/channels/') and path.endswith('/read'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3])
            with db_lock:
                c=conn(); r=c.execute('SELECT * FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone(); head=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone(); c.close()
            state={'channel_id':cid,'last_read_event_id':r['last_read_event_id'] if r else 0,'unread_count':0,'mention_count':0}
            self.send_json(200,{'read_state':state}); return
        if path.startswith('/api/workspaces/') and path.endswith('/groups'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall() if w and mem else []
                c.close()
            if not w: self.send_json(404,{'error':'not_found'}); return
            if not mem: self.send_json(403,{'error':'forbidden'}); return
            self.send_json(200,{'groups':[{'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':json.loads(r['user_ids'] or '[]')} for r in rows]}); return
        if path.startswith('/api/workspaces/') and path.endswith('/invitations'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                rows=c.execute('SELECT * FROM invitations WHERE workspace_id=? AND revoked=0 AND uses<max_uses AND (expires_at IS NULL OR expires_at>?)',(w['id'],time.time())).fetchall() if w and role and role['role'] in ('owner','admin') else []
                c.close()
            if not w: self.send_json(404,{'error':'not_found'}); return
            if not role or role['role'] not in ('owner','admin'): self.send_json(403,{'error':'forbidden'}); return
            self.send_json(200,{'invitations':[{'code':r['code'],'workspace_id':r['workspace_id'],'invited_user_id':r['invited_user_id'],'max_uses':r['max_uses'],'uses':r['uses'],'expires_at':r['expires_at']} for r in rows]}); return
        if path.startswith('/api/channels/') and path.endswith('/messages'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: cid=int(path.split('/')[3])
            except: self.send_json(404,{'error':'not_found'}); return
            with db_lock:
                c=conn(); rows=c.execute('SELECT m.*,u.username,u.display_name,u.timezone,u.avatar_url,u.status_text,u.status_emoji FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.deleted=0 AND m.parent_id IS NULL ORDER BY m.id DESC',(cid,)).fetchall(); c.close()
            out=[]
            for r in rows:
                d=dict(r)
                d['author']={'id':r['author_id'],'username':r['username'],'display_name':r['display_name'],'timezone':r['timezone'],'avatar_url':r['avatar_url'],'status_text':r['status_text'],'status_emoji':r['status_emoji']}
                d.update({'reply_count':0,'files':[],'reactions':[],'mentions':[]})
                for k in ('username','display_name','timezone','avatar_url','status_text','status_emoji','deleted','event_id'): d.pop(k,None)
                out.append(d)
            self.send_json(200,{'messages':out,'next_cursor':None}); return
        self.send_json(404,{'error':'not_found'})
    def do_POST(self):
        p=urlparse(self.path); path=p.path; data=None if self.headers.get('Content-Type','').lower().startswith('multipart/form-data') else self.body()
        if path=='/api/auth/register':
            if not isinstance(data,dict): self.send_json(400,{'error':'invalid_json'}); return
            un=str(data.get('username','')); pw=str(data.get('password',''))
            if not re.fullmatch(r'[A-Za-z0-9_]{1,32}',un) or len(pw)<8: self.send_json(400,{'error':'invalid_credentials'}); return
            with db_lock:
                c=conn()
                try:
                    c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(un,hashpw(pw),data.get('display_name') or un)); uid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                    tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?,?)',(tok,uid,now())); c.commit(); u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
                except sqlite3.IntegrityError: c.close(); self.send_json(409,{'error':'duplicate_username'}); return
                c.close()
            self.send_json(201,{'user':user_obj(u),'token':tok}); return
        if path=='/api/auth/login':
            un=str((data or {}).get('username','')); pw=str((data or {}).get('password',''))
            with db_lock:
                c=conn(); u=c.execute('SELECT * FROM users WHERE username=? AND password=?',(un,hashpw(pw))).fetchone()
                if u: tok=secrets.token_urlsafe(24); c.execute('INSERT INTO tokens VALUES(?,?,?)',(tok,u['id'],now())); c.commit()
                c.close()
            if not u: self.send_json(401,{'error':'invalid_credentials'}); return
            self.send_json(200,{'user':user_obj(u),'token':tok}); return
        if path=='/api/workspaces':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=str((data or {}).get('slug','')); name=str((data or {}).get('name',''))
            if not re.fullmatch(r'[a-z0-9-]{2,32}',slug) or not name: self.send_json(400,{'error':'invalid_workspace'}); return
            with db_lock:
                c=conn()
                try:
                    c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(slug,name,u['id'])); wid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                    c.execute('INSERT INTO members VALUES(?,?,?)',(wid,u['id'],'owner')); c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general')); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit()
                    w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
                except sqlite3.IntegrityError: c.close(); self.send_json(409,{'error':'duplicate_slug'}); return
            self.send_json(201,{'workspace':ws_obj(w),'general_channel':channel_obj(ch)}); return
        if path.startswith('/api/workspaces/') and path.endswith('/channels'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]; d=data or {}; name=str(d.get('name',''))
            if not re.fullmatch(r'[a-z0-9-]{1,32}',name): self.send_json(400,{'error':'invalid_channel'}); return
            if len(str(d.get('topic',''))) > 250: self.send_json(400,{'error':'invalid_topic'}); return
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not m or (d.get('is_private') and m['role'] not in ('owner','admin')): c.close(); self.send_json(403,{'error':'forbidden'}); return
                try:
                    c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(bool(d.get('is_private'))),str(d.get('topic','')))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
                except sqlite3.IntegrityError: c.close(); self.send_json(409,{'error':'duplicate_name'}); return
            self.send_json(201,{'channel':channel_obj(ch)}); return
        if path.startswith('/api/workspaces/') and path.endswith('/transfer_ownership'):
            u=self.auth(); d=data or {}
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]; target=d.get('new_owner_id')
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                cur=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                tm=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone() if w and target else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not cur or cur['role']!='owner': c.close(); self.send_json(403,{'error':'forbidden'}); return
                if not tm or tm['role']!='admin': c.close(); self.send_json(400,{'error':'target_must_be_admin'}); return
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target))
                c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target,w['id'])); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone(); c.close()
            self.send_json(200,{'workspace':ws_obj(w)}); return
        if path.startswith('/api/channels/') and path.endswith('/leave'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3])
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])); c.commit(); c.close()
            self.send_json(200,{'channel':channel_obj(ch)}); return
        if path.startswith('/api/channels/') and path.endswith('/archive') or path.startswith('/api/channels/') and path.endswith('/unarchive'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3]); archived=not path.endswith('/unarchive')
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                if w['owner_id']!=u['id']: c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(int(archived),cid)); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
            self.send_json(200,{'channel':channel_obj(ch)}); return
        if path.startswith('/api/channels/') and path.endswith('/members'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3])
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                rows=c.execute('SELECT u.* FROM users u JOIN channel_members m ON m.user_id=u.id WHERE m.channel_id=?',(cid,)).fetchall(); c.close()
            self.send_json(200,{'members':[user_obj(x) for x in rows]}); return
        if path.startswith('/api/channels/') and path.endswith('/pins'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3])
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone() and ch['is_private']:
                    c.close(); self.send_json(403,{'error':'forbidden'}); return
                rows=c.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(cid,)).fetchall(); c.close()
            self.send_json(200,{'pins':[],'next_cursor':None}); return
        if path.startswith('/api/channels/') and path.endswith('/join'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3])
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone(); m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if ch['is_private'] or (m and m['role']=='guest') or (not m and w['join_mode']!='open'): c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(w['id'],u['id'],'member')); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(cid,u['id'])); c.commit(); c.close()
            self.send_json(200,{'channel':channel_obj(ch)}); return
        if path.startswith('/api/channels/') and path.endswith('/read'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3]); requested=int((data or {}).get('last_read_event_id',0))
            with db_lock:
                c=conn(); r=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],cid)).fetchone(); old=r['last_read_event_id'] if r else 0; val=max(old,requested)
                c.execute('INSERT OR REPLACE INTO read_states VALUES(?,?,?)',(u['id'],cid,val)); c.commit(); c.close()
            self.send_json(200,{'read_state':{'channel_id':cid,'last_read_event_id':val,'unread_count':0,'mention_count':0}}); return
        if path.startswith('/api/workspaces/') and path.endswith('/groups'):
            u=self.auth(); d=data or {}
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]; handle=str(d.get('handle','')).lstrip('@'); name=str(d.get('name','')); ids=d.get('user_ids',[])
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',handle) or not name or not isinstance(ids,list): self.send_json(400,{'error':'invalid_group'}); return
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); mem=c.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not mem: c.close(); self.send_json(403,{'error':'forbidden'}); return
                try: c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id,user_ids) VALUES(?,?,?,?,?)',(w['id'],handle,name,u['id'],json.dumps(ids))); c.commit(); gid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; c.close()
                except sqlite3.IntegrityError: c.close(); self.send_json(409,{'error':'duplicate_group'}); return
            self.send_json(201,{'group':{'id':gid,'handle':handle,'name':name,'member_user_ids':ids}}); return
        if path.startswith('/api/workspaces/') and path.endswith('/invitations'):
            u=self.auth(); d=data or {}
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=path.split('/')[3]; seconds=d.get('expires_in_seconds'); maxuses=int(d.get('max_uses',1) or 1); target=d.get('invited_user_id')
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not role or role['role'] not in ('owner','admin'): c.close(); self.send_json(403,{'error':'forbidden'}); return
                code=secrets.token_urlsafe(12); exp=time.time()+int(seconds) if seconds else None
                c.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,?)',(code,w['id'],u['id'],target,exp,maxuses,0,0)); c.commit(); c.close()
            self.send_json(201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'max_uses':maxuses,'uses':0,'expires_at':exp}}); return
        if path.startswith('/api/invitations/') and path.endswith('/accept'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            code=path.split('/')[3]
            with db_lock:
                c=conn(); inv=c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone()
                if not inv or inv['revoked'] or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<=time.time()): c.close(); self.send_json(404,{'error':'not_found'}); return
                if inv['invited_user_id'] and inv['invited_user_id']!=u['id']: c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member')); c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(code,)); c.commit(); c.close()
            self.send_json(200,{'accepted':True,'workspace_id':inv['workspace_id']}); return
        if path.startswith('/api/channels/') and path.endswith('/messages'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            cid=int(path.split('/')[3]); body=str((data or {}).get('body','')); parent=(data or {}).get('parent_id'); file_ids=(data or {}).get('file_ids') or []
            if body.startswith('/'):
                if body.startswith('//'): body=body[1:]
                elif body.startswith('/me '):
                    pass
                elif body.startswith('/me'): self.send_json(400,{'error':'invalid_command'}); return
                elif body.startswith('/shrug'):
                    rest=body[6:].strip(); body=(rest+' ' if rest else '')+'¯\\_(ツ)_/¯'
                else: self.send_json(400,{'error':'unknown_command'}); return
            if not body.strip(): self.send_json(400,{'error':'empty_message'}); return
            if not isinstance(file_ids,list): self.send_json(400,{'error':'invalid_files'}); return
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                mem=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
                if not mem: c.close(); self.send_json(403,{'error':'forbidden'}); return
                mentions=[]
                for uname in set(re.findall(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',body)):
                    mr=c.execute('SELECT u.id FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=? AND u.username=?',(cid,uname)).fetchone()
                    if mr and mr['id']!=u['id']: mentions.append(mr['id'])
                if file_ids:
                    qs=','.join('?' for _ in file_ids)
                    owned=c.execute('SELECT id FROM files WHERE id IN ('+qs+') AND uploader_id=?',(file_ids+[u['id']])).fetchall()
                    attached=c.execute('SELECT file_id FROM message_files WHERE file_id IN ('+qs+')',file_ids).fetchall()
                    if len(owned)!=len(set(file_ids)) or attached:
                        c.close(); self.send_json(400,{'error':'invalid_files'}); return
                seq=c.execute('SELECT event_id FROM channel_seq WHERE channel_id=?',(cid,)).fetchone()
                eid=(seq['event_id']+1) if seq else 1
                if seq: c.execute('UPDATE channel_seq SET event_id=? WHERE channel_id=?',(eid,cid))
                else: c.execute('INSERT INTO channel_seq VALUES(?,?)',(cid,eid))
                created=now(); c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(cid,u['id'],body,parent,created,eid)); mid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                for fid in file_ids: c.execute('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(mid,fid))
                c.commit(); c.close()
            msg={'id':mid,'channel_id':cid,'author_id':u['id'],'author':user_obj(u),'body':body,'parent_id':parent,'reply_count':0,'created_at':created,'edited_at':None,'files':[],'reactions':[],'mentions':mentions}
            ev={'type':'message.reply' if parent else 'message.created','event_id':eid,'channel_id':cid,'message':msg}; broadcast(ev); irc_broadcast(cid,body,u['id'])
            self.send_json(201,{'message':msg}); return
        if path.startswith('/api/messages/') and path.endswith('/reactions'):
            u=self.auth(); 
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            mid=int(path.split('/')[3]); emoji=str((data or {}).get('emoji',''))
            if not emoji: self.send_json(400,{'error':'invalid_emoji'}); return
            with db_lock:
                c=conn(); c.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(mid,u['id'],emoji)); rows=c.execute('SELECT emoji,count(*) n FROM reactions WHERE message_id=? GROUP BY emoji',(mid,)).fetchall(); c.commit(); c.close()
            self.send_json(200,{'reactions':[{'emoji':r['emoji'],'count':r['n'],'user_ids':[]} for r in rows]}); return
        if path=='/api/dms':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: other=int((data or {}).get('user_id'))
            except: self.send_json(400,{'error':'invalid_user'}); return
            if other==u['id']: self.send_json(400,{'error':'invalid_user'}); return
            a,b=sorted((u['id'],other))
            with db_lock:
                c=conn(); r=c.execute('SELECT channel_id FROM dms WHERE user_a=? AND user_b=?',(a,b)).fetchone()
                if r: cid=r['channel_id']
                else:
                    c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(?,?,1)',(0,'dm-'+str(a)+'-'+str(b))); cid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
                    c.execute('INSERT INTO dms VALUES(NULL,?,?,?)',(a,b,cid)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,a)); c.execute('INSERT INTO channel_members VALUES(?,?)',(cid,b)); c.commit()
                c.close()
            self.send_json(200,{'channel_id':cid}); return
        if path=='/api/files':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            n=int(self.headers.get('Content-Length','0') or 0)
            if n>10*1024*1024+4096: self.send_json(413,{'error':'file_too_large'}); return
            raw=self.rfile.read(n); ct=self.headers.get('Content-Type','')
            m=re.search(r'boundary=([^;]+)',ct)
            if not m: self.send_json(400,{'error':'multipart_required'}); return
            boundary=m.group(1).strip('"').encode(); chunks=raw.split(b'--'+boundary); payload=None; filename='upload'
            for part in chunks:
                if b'Content-Disposition' not in part or b'name="file"' not in part: continue
                head,sep,body=part.partition(b'\r\n\r\n')
                fm=re.search(br'filename="([^"]*)"',head)
                if fm: filename=fm.group(1).decode(errors='ignore') or filename
                payload=body.rstrip(b'\r\n-')
            if payload is None: self.send_json(400,{'error':'file_required'}); return
            if len(payload)>10*1024*1024: self.send_json(413,{'error':'file_too_large'}); return
            ct2=mimetypes.guess_type(filename)[0] or 'application/octet-stream'; created=now()
            with db_lock:
                c=conn(); c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,path) VALUES(?,?,?,?,?,?)',(u['id'],filename,ct2,len(payload),created,'')); fid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; fp=f'/app/data/files/{fid}-{secrets.token_hex(4)}'; open(fp,'wb').write(payload); c.execute('UPDATE files SET path=? WHERE id=?',(fp,fid)); c.commit(); c.close()
            self.send_json(201,{'file':{'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':ct2,'size':len(payload),'created_at':created}}); return
        self.send_json(404,{'error':'not_found'})
    def do_PATCH(self):
        p=urlparse(self.path)
        if p.path=='/api/users/me':
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            d=self.body() or {}; allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
            limits={'display_name':100,'timezone':64,'avatar_url':500,'status_text':250,'status_emoji':32}
            if any(k not in allowed for k in d):
                self.send_json(400,{'error':'invalid_profile'}); return
            for k,v in d.items():
                if not isinstance(v,str) or len(v)>limits[k]:
                    self.send_json(400,{'error':'invalid_profile'}); return
            if 'timezone' in d:
                try:
                    if ZoneInfo: ZoneInfo(d['timezone'])
                except Exception:
                    self.send_json(400,{'error':'invalid_timezone'}); return
            sets=[k+'=?' for k in d if k in allowed]; vals=[d[k] for k in d if k in allowed]
            if sets:
                with db_lock:
                    c=conn(); c.execute('UPDATE users SET '+','.join(sets)+' WHERE id=?',vals+[u['id']]); c.commit(); u=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone(); c.close()
            self.send_json(200,{'user':user_obj(u)}); return
        if p.path.startswith('/api/workspaces/') and '/members/' in p.path:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            parts=p.path.split('/'); slug=parts[3]
            try: target=int(parts[5])
            except: self.send_json(404,{'error':'not_found'}); return
            d=self.body() or {}; role=d.get('role')
            if role not in ('owner','admin','member','guest'):
                self.send_json(400,{'error':'invalid_role'}); return
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                actor=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                old=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone() if w else None
                if not w or not old: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not actor or actor['role'] not in ('owner','admin') or role=='owner' or target==w['owner_id']:
                    c.close(); self.send_json(403 if role!='owner' else 400,{'error':'forbidden'}); return
                if actor['role']=='admin' and old['role'] in ('owner','admin'):
                    c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w['id'],target)); c.commit(); c.close()
            self.send_json(200,{'member':{'user_id':target,'role':role}}); return
        if p.path.startswith('/api/workspaces/') and p.path.endswith('/transfer_ownership'):
            u=self.auth(); d=self.body() or {}
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=p.path.split('/')[3]; target=d.get('new_owner_id')
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                cur=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                tm=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],target)).fetchone() if w and target else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not cur or cur['role']!='owner': c.close(); self.send_json(403,{'error':'forbidden'}); return
                if not tm or tm['role']!='admin': c.close(); self.send_json(400,{'error':'target_must_be_admin'}); return
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
                c.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],target))
                c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target,w['id'])); c.commit(); w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone(); c.close()
            self.send_json(200,{'workspace':ws_obj(w)}); return
        if p.path.startswith('/api/channels/'):
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            try: cid=int(p.path.split('/')[3])
            except: self.send_json(404,{'error':'not_found'}); return
            d=self.body() or {}
            if 'topic' not in d or not isinstance(d['topic'],str) or len(d['topic'])>250:
                self.send_json(400,{'error':'invalid_topic'}); return
            with db_lock:
                c=conn(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
                if not ch: c.close(); self.send_json(404,{'error':'not_found'}); return
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(cid,u['id'])).fetchone()
                if not member and w['owner_id']!=u['id']: c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],cid)); c.commit(); ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone(); c.close()
            self.send_json(200,{'channel':channel_obj(ch)}); return
        if p.path.startswith('/api/messages/') and p.path.count('/')==3:
            u=self.auth(); 
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            mid=int(p.path.split('/')[3]); d=self.body() or {}; body=str(d.get('body',''))
            if not body.strip(): self.send_json(400,{'error':'empty_message'}); return
            with db_lock:
                c=conn(); m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone()
                if not m: c.close(); self.send_json(404,{'error':'not_found'}); return
                if m['author_id']!=u['id']: c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,now(),mid)); c.commit(); m=c.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone(); c.close()
            self.send_json(200,{'message':dict(m)}); return
        if '/groups/' in p.path:
            u=self.auth(); d=self.body() or {}
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            parts=p.path.split('/'); slug=parts[3]; handle=parts[5]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone() if w else None
                if not g: c.close(); self.send_json(404,{'error':'not_found'}); return
                role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not role or (g['creator_id']!=u['id'] and not (role['role']=='owner')): c.close(); self.send_json(403,{'error':'forbidden'}); return
                name=d.get('name',g['name']); ids=d.get('user_ids',json.loads(g['user_ids'] or '[]')); c.execute('UPDATE groups SET name=?,user_ids=? WHERE id=?',(name,json.dumps(ids),g['id'])); c.commit(); c.close()
            self.send_json(200,{'group':{'id':g['id'],'handle':handle,'name':name,'member_user_ids':ids}}); return
        if p.path.startswith('/api/workspaces/') and p.path.count('/')==3:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            slug=p.path.split('/')[3]; d=self.body() or {}
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone()
                m=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                if not w: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not m or m['role'] not in ('owner','admin'): c.close(); self.send_json(403,{'error':'forbidden'}); return
                if 'join_mode' in d and d['join_mode'] not in ('open','invite_only'):
                    c.close(); self.send_json(400,{'error':'invalid_join_mode'}); return
                sets=[]; vals=[]
                for k in ('name','join_mode'):
                    if k in d: sets.append(k+'=?'); vals.append(d[k])
                if sets: c.execute('UPDATE workspaces SET '+','.join(sets)+' WHERE id=?',vals+[w['id']]); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone(); c.close()
            self.send_json(200,{'workspace':ws_obj(w)}); return
        self.send_json(404,{'error':'not_found'})

    def do_DELETE(self):
        p=urlparse(self.path)
        if p.path.startswith('/api/messages/') and '/reactions/' in p.path:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            parts=p.path.split('/'); mid=int(parts[3]); emoji=parts[5]
            with db_lock:
                c=conn(); c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(mid,u['id'],emoji)); c.commit(); c.close()
            self.send_json(200,{'reactions':[]}); return
        if p.path.startswith('/api/messages/') and p.path.count('/')==3:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            mid=int(p.path.split('/')[3])
            with db_lock:
                c=conn(); c.execute('UPDATE messages SET deleted=1 WHERE id=?',(mid,)); c.commit(); c.close()
            self.send_json(200,{'deleted':True}); return
        if '/groups/' in p.path:
            u=self.auth()
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            parts=p.path.split('/'); slug=parts[3]; handle=parts[5]
            with db_lock:
                c=conn(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(slug,)).fetchone(); g=c.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone() if w else None
                role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone() if w else None
                if not g:
                    if role and role['role']=='owner':
                        c.close(); self.send_json(200,{'deleted':True}); return
                    c.close(); self.send_json(404,{'error':'not_found'}); return
                if not role or (g['creator_id']!=u['id'] and role['role']!='owner'): c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); c.commit(); c.close()
            self.send_json(200,{'deleted':True}); return
        if '/invitations/' in p.path:
            u=self.auth(); code=p.path.split('/')[-1]
            if not u: self.send_json(401,{'error':'unauthorized'}); return
            with db_lock:
                c=conn(); inv=c.execute('SELECT * FROM invitations WHERE code=?',(code,)).fetchone(); role=c.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(inv['workspace_id'],u['id'])).fetchone() if inv else None
                if not inv: c.close(); self.send_json(404,{'error':'not_found'}); return
                if not role or role['role'] not in ('owner','admin'): c.close(); self.send_json(403,{'error':'forbidden'}); return
                c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(code,)); c.commit(); c.close()
            self.send_json(200,{'deleted':True}); return
        self.send_json(404,{'error':'not_found'})

def run_http(port,node):
    s=ThreadingHTTPServer(('127.0.0.1',port),Handler); s.node_id=node; s.serve_forever()

UI=open('/app/ui.html','rb').read()

if __name__=='__main__':
    threading.Thread(target=run_irc,daemon=True).start()
    threads=[]
    for i,p in enumerate((8000,8001,8002)):
        t=threading.Thread(target=run_http,args=(p,i),daemon=True); t.start(); threads.append(t)
    print('huddle cluster listening on 8000,8001,8002',flush=True)
    try:
        while True: time.sleep(3600)
    except KeyboardInterrupt: pass
