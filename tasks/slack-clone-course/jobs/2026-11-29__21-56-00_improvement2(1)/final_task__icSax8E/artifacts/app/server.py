#!/usr/bin/env python3
import hashlib, json, socket, os, re, secrets, sqlite3, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DB='/app/data/huddle.sqlite3'
os.makedirs('/app/data', exist_ok=True)
db_lock=threading.RLock()

def conn():
    c=sqlite3.connect(DB, timeout=10)
    c.row_factory=sqlite3.Row
    return c
def init_db():
    with db_lock, conn() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
          password TEXT NOT NULL, display_name TEXT NOT NULL,
          timezone TEXT NOT NULL DEFAULT 'UTC', avatar_url TEXT NOT NULL DEFAULT '',
          status_text TEXT NOT NULL DEFAULT '', status_emoji TEXT NOT NULL DEFAULT '')''')
        c.execute('''CREATE TABLE IF NOT EXISTS workspaces (
          id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE NOT NULL,
          name TEXT NOT NULL, owner_id INTEGER NOT NULL, join_mode TEXT NOT NULL DEFAULT 'open')''')
        c.execute('''CREATE TABLE IF NOT EXISTS workspace_members (
          workspace_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'member',
          PRIMARY KEY(workspace_id,user_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS channels (
          id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER NOT NULL, name TEXT NOT NULL,
          is_private INTEGER NOT NULL DEFAULT 0, is_dm INTEGER NOT NULL DEFAULT 0,
          topic TEXT NOT NULL DEFAULT '', is_archived INTEGER NOT NULL DEFAULT 0,
          UNIQUE(workspace_id,name))''')
        c.execute('''CREATE TABLE IF NOT EXISTS channel_members (
          channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          PRIMARY KEY(channel_id,user_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS messages (
          id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER NOT NULL,
          author_id INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
          deleted INTEGER NOT NULL DEFAULT 0, parent_id INTEGER)''')
        c.execute('''CREATE TABLE IF NOT EXISTS reactions (
          message_id INTEGER NOT NULL, user_id INTEGER NOT NULL, emoji TEXT NOT NULL,
          PRIMARY KEY(message_id,user_id,emoji))''')
        c.execute('''CREATE TABLE IF NOT EXISTS pins (
          message_id INTEGER PRIMARY KEY, pinned_by INTEGER NOT NULL, pinned_at TEXT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS tokens (
          token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS dm_pairs (
          user_a INTEGER NOT NULL, user_b INTEGER NOT NULL, channel_id INTEGER UNIQUE NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS read_states (
          user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, last_read_event_id INTEGER NOT NULL DEFAULT 0,
          unread_count INTEGER NOT NULL DEFAULT 0, mention_count INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(user_id,channel_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS ws_presence (
          user_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, PRIMARY KEY(user_id,channel_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS events (
          channel_id INTEGER NOT NULL, event_id INTEGER NOT NULL, type TEXT NOT NULL,
          payload TEXT NOT NULL, PRIMARY KEY(channel_id,event_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS global_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, payload TEXT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS files (
          id INTEGER PRIMARY KEY AUTOINCREMENT, uploader_id INTEGER NOT NULL,
          filename TEXT NOT NULL, content_type TEXT NOT NULL, size INTEGER NOT NULL,
          created_at TEXT NOT NULL, data BLOB NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS message_files (
          message_id INTEGER NOT NULL, file_id INTEGER UNIQUE NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS groups (
          id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id INTEGER NOT NULL, handle TEXT NOT NULL,
          name TEXT NOT NULL, creator_id INTEGER NOT NULL, UNIQUE(workspace_id,handle))''')
        c.execute('''CREATE TABLE IF NOT EXISTS group_members (
          group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY(group_id,user_id))''')
        c.execute('''CREATE TABLE IF NOT EXISTS invitations (
          code TEXT PRIMARY KEY, workspace_id INTEGER NOT NULL, creator_id INTEGER NOT NULL,
          invited_user_id INTEGER, expires_at TEXT, max_uses INTEGER NOT NULL DEFAULT 1,
          uses INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0)''')
        c.commit()
init_db()
try:
    with db_lock, conn() as c:
        c.execute('ALTER TABLE messages ADD COLUMN parent_id INTEGER')
        c.commit()
except Exception:
    pass
try:
    with db_lock, conn() as c:
        c.execute('ALTER TABLE messages ADD COLUMN mentions TEXT')
        c.commit()
except Exception:
    pass
try:
    with db_lock, conn() as c:
        c.execute('ALTER TABLE messages ADD COLUMN edited_at TEXT'); c.commit()
except Exception:
    pass

try:
    with db_lock, conn() as c:
        c.execute('ALTER TABLE read_states ADD COLUMN unread_count INTEGER NOT NULL DEFAULT 0')
        c.commit()
except Exception: pass
try:
    with db_lock, conn() as c:
        c.execute('ALTER TABLE read_states ADD COLUMN mention_count INTEGER NOT NULL DEFAULT 0')
        c.commit()
except Exception: pass

def user_obj(r):
    return {k:r[k] for k in ('id','username','display_name','timezone','avatar_url','status_text','status_emoji')}
def password_hash(p): return hashlib.sha256(p.encode()).hexdigest()
def ws_obj(r):
    return {'id':r['id'],'slug':r['slug'],'name':r['name'],'owner_id':r['owner_id'],'join_mode':r['join_mode']}
def emit_event(c, channel_id, kind, extra=None):
    if not channel_id: return 0
    eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(channel_id,)).fetchone()['n']
    payload={'type':kind,'event_id':eid,'channel_id':channel_id}
    if extra: payload.update(extra)
    c.execute('INSERT INTO events(channel_id,event_id,type,payload) VALUES(?,?,?,?)',(channel_id,eid,kind,json.dumps(payload)))
    return eid

def group_obj(r,c):
    ids=[x['user_id'] for x in c.execute('SELECT user_id FROM group_members WHERE group_id=? ORDER BY user_id',(r['id'],)).fetchall()]
    return {'id':r['id'],'handle':r['handle'],'name':r['name'],'member_user_ids':ids}
def ch_obj(r):
    return {'id':r['id'],'workspace_id':r['workspace_id'],'name':r['name'],'is_private':bool(r['is_private']),'is_dm':bool(r['is_dm']),'topic':r['topic'],'is_archived':bool(r['is_archived'])}

def msg_obj(r, c):
    author={'id':r['author_id'],'username':r['username'],'display_name':r['display_name']}
    rr=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(r['id'],)).fetchall()
    reactions=[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in (x['ids'] or '').split(',') if v]} for x in rr]
    count=c.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(r['id'],)).fetchone()[0]
    fr=c.execute('SELECT f.* FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(r['id'],)).fetchall()
    files=[{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':f['created_at']} for f in fr]
    return {'id':r['id'],'channel_id':r['channel_id'],'author_id':r['author_id'],'author':author,'body':r['body'],'parent_id':r['parent_id'],'reply_count':count,'created_at':r['created_at'],'edited_at':r['edited_at'] if 'edited_at' in r.keys() else None,'files':files,'reactions':reactions,'mentions':([int(x) for x in str(r['mentions']).split(',') if x] if 'mentions' in r.keys() and r['mentions'] else [])}
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def read_json(self):
        try:
            n=int(self.headers.get('Content-Length','0'))
            return json.loads(self.rfile.read(n) or b'{}')
        except Exception: return None
    def send_json(self,status,obj):
        raw=json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def error(self,status,msg='invalid_request'): self.send_json(status,{'error':msg})
    def auth(self):
        h=self.headers.get('Authorization','')
        if not h.startswith('Bearer '): return None
        tok=h[7:].strip()
        with db_lock, conn() as c:
            r=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone()
        return r
    def do_GET(self):
        if self.headers.get('Upgrade','').lower()=='websocket':
            from urllib.parse import parse_qs
            token=parse_qs(urlsplit(self.path).query).get('token',[''])[0]
            with db_lock, conn() as c:
                who=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()
            if not who:
                return self.error(401,'unauthorized')
            import base64, hashlib as _h, select, time
            key=self.headers.get('Sec-WebSocket-Key','')
            accept=base64.b64encode(_h.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols')
            self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade')
            self.send_header('Sec-WebSocket-Accept',accept); self.end_headers()
            def send_frame(payload):
                data=payload.encode(); n=len(data)
                head=bytes([0x81]) + (bytes([n]) if n<126 else bytes([126])+n.to_bytes(2,'big'))
                self.connection.sendall(head+data)
            def recv_exact(n):
                out=b''
                while len(out)<n:
                    part=self.connection.recv(n-len(out))
                    if not part: return None
                    out+=part
                return out
            def recv_frame():
                h=recv_exact(2)
                if not h: return None
                masked=bool(h[1]&128); n=h[1]&127
                if n==126:
                    q=recv_exact(2)
                    if not q: return None
                    n=int.from_bytes(q,'big')
                elif n==127:
                    q=recv_exact(8)
                    if not q: return None
                    n=int.from_bytes(q,'big')
                key2=recv_exact(4) if masked else b''
                data=recv_exact(n)
                if data is None: return None
                if masked: data=bytes(data[i]^key2[i%4] for i in range(len(data)))
                return data.decode(errors='replace')
            subscribed={}; last={}; global_last=0
            self.connection.settimeout(1.0)
            end=time.time()+60
            while time.time()<end:
                try:
                    ready,_,_=select.select([self.connection],[],[],.1)
                    frame=recv_frame() if ready else None
                    if frame:
                        obj=json.loads(frame); typ=obj.get('type'); cid=obj.get('channel_id')
                        if typ=='subscribe':
                            subscribed[cid]=True
                            with db_lock, conn() as c:
                                head=c.execute('SELECT COALESCE(MAX(event_id),0) n FROM events WHERE channel_id=?',(cid,)).fetchone()['n']
                                c.execute('INSERT OR REPLACE INTO ws_presence(user_id,channel_id) VALUES(?,?)',(who['user_id'],cid)); c.commit()
                            last[cid]=head
                            send_frame(json.dumps({'type':'subscribed','channel_id':cid,'head_event_id':head}))
                        elif typ=='resume':
                            since=int(obj.get('since_event_id',0)); subscribed[cid]=True; last[cid]=since
                            with db_lock, conn() as c:
                                ev=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,since)).fetchall()
                            for e in ev: send_frame(e['payload'])
                            head=(ev[-1]['event_id'] if ev else since)
                            send_frame(json.dumps({'type':'resumed','channel_id':cid,'head_event_id':head})); last[cid]=head
                except (TimeoutError, socket.timeout):
                    pass
                except Exception:
                    break
                try:
                    with db_lock, conn() as c:
                        ge=c.execute('SELECT * FROM global_events WHERE id>? ORDER BY id',(global_last,)).fetchall()
                        for e in ge: send_frame(e['payload']); global_last=e['id']
                        for cid in list(subscribed):
                            ev=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last.get(cid,0))).fetchall()
                            for e in ev: send_frame(e['payload']); last[cid]=e['event_id']
                except Exception: break
            return
        path=urlsplit(self.path).path
        if path=='/api/health':
            return self.send_json(200,{'status':'ok','node_id':self.server.server_port-8000})
        if path=='/':
            try:
                raw=open('/app/index.html','rb').read()
            except Exception:
                raw=b'<!doctype html><html><body>Huddle</body></html>'
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8'); self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw); return
        if path=='/api/workspaces':
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                rows=c.execute('SELECT w.* FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=?',(u['id'],)).fetchall()
            return self.send_json(200,{'workspaces':[ws_obj(x) for x in rows]})
        wm=re.fullmatch(r'/api/workspaces/([^/]+)(?:/(members))?',path)
        if wm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(wm.group(1),)).fetchone()
                if not w: return self.error(404,'not_found')
                if not c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone(): return self.error(403,'forbidden')
                if wm.group(2):
                    rows=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=?',(w['id'],)).fetchall()
                    return self.send_json(200,{'members':[dict(x) for x in rows]})
                inc='include_archived=1' in self.path or 'include_archived=true' in self.path
                cs=c.execute('''SELECT c.* FROM channels c LEFT JOIN channel_members cm ON cm.channel_id=c.id AND cm.user_id=?
                    WHERE c.workspace_id=? AND (c.is_archived=0 OR ?) AND (c.is_private=0 OR cm.user_id IS NOT NULL)''',(u['id'],w['id'],int(inc))).fetchall()
            return self.send_json(200,{'workspace':ws_obj(w),'channels':[ch_obj(x) for x in cs],'read_state':[]})
        mm=re.fullmatch(r'/api/channels/(\d+)/messages',path)
        rr=re.fullmatch(r'/api/messages/(\d+)/replies',path)
        if mm or rr:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            from urllib.parse import parse_qs
            q=parse_qs(urlsplit(self.path).query)
            try: lim=int(q.get('limit',['50'])[0])
            except: return self.error(400,'invalid_limit')
            if lim<1 or lim>200 or 'page' in q or 'offset' in q: return self.error(400,'invalid_limit')
            cur=q.get('cursor',[None])[0]
            if cur and not re.fullmatch(r'c\d+',cur): return self.error(400,'invalid_cursor')
            with db_lock, conn() as c:
                if mm:
                    ch=c.execute('SELECT * FROM channels WHERE id=?',(int(mm.group(1)),)).fetchone()
                    if not ch: return self.error(404,'not_found')
                    sql='SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.deleted=0'; args=[ch['id']]
                    if cur: sql+=' AND m.id<?'; args.append(int(cur[1:]))
                    sql+=' ORDER BY m.id DESC LIMIT ?'; args.append(lim+1)
                    rows=c.execute(sql,args).fetchall(); key='messages'
                else:
                    par=c.execute('SELECT * FROM messages WHERE id=?',(int(rr.group(1)),)).fetchone()
                    if not par: return self.error(404,'not_found')
                    sql='SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.parent_id=? AND m.deleted=0'; args=[par['id']]
                    if cur: sql+=' AND m.id>?'; args.append(int(cur[1:]))
                    sql+=' ORDER BY m.id ASC LIMIT ?'; args.append(lim+1)
                    rows=c.execute(sql,args).fetchall(); key='replies'
                more=len(rows)>lim; rows=rows[:lim]; out=[msg_obj(x,c) for x in rows]
            return self.send_json(200,{key:out,'next_cursor':('c'+str(rows[-1]['id']) if more and rows else None)})
        pinlist=re.fullmatch(r'/api/channels/(\d+)/pins',path)
        if pinlist:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(int(pinlist.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.error(403,'forbidden')
                rows=c.execute('SELECT p.*,m.*,u.username,u.display_name FROM pins p JOIN messages m ON m.id=p.message_id JOIN users u ON u.id=m.author_id WHERE m.channel_id=? ORDER BY p.pinned_at DESC',(ch['id'],)).fetchall()
                pins=[{'message':msg_obj(x,c),'pinned_by':x['pinned_by'],'pinned_at':x['pinned_at']} for x in rows]
            return self.send_json(200,{'pins':pins,'next_cursor':None})
        fm=re.fullmatch(r'/api/files/(\d+)(/download)?',path)
        if fm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c: f=c.execute('SELECT * FROM files WHERE id=?',(int(fm.group(1)),)).fetchone()
            if not f: return self.error(404,'not_found')
            if fm.group(2):
                self.send_response(200); self.send_header('Content-Type',f['content_type']); self.send_header('Content-Disposition','attachment; filename="'+f['filename']+'"'); self.send_header('Content-Length',str(f['size'])); self.end_headers(); self.wfile.write(f['data']); return
            return self.send_json(200,{'file':{'id':f['id'],'uploader_id':f['uploader_id'],'filename':f['filename'],'content_type':f['content_type'],'size':f['size'],'created_at':f['created_at']}})
        chm=re.fullmatch(r'/api/channels/(\d+)/members',path)
        if chm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(int(chm.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                if not c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone(): return self.error(403,'forbidden')
                rows=c.execute('SELECT u.* FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
            return self.send_json(200,{'members':[user_obj(x) for x in rows]})
        sm=re.fullmatch(r'/api/search',path)
        if sm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            from urllib.parse import parse_qs
            q=parse_qs(urlsplit(self.path).query); text=q.get('q',[''])[0].lower()
            try: lim=int(q.get('limit',['50'])[0])
            except: return self.error(400,'invalid_limit')
            if lim<1 or lim>200: return self.error(400,'invalid_limit')
            with db_lock, conn() as c:
                rows=c.execute('''SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id
                    JOIN channel_members cm ON cm.channel_id=m.channel_id AND cm.user_id=?
                    WHERE m.deleted=0 AND lower(m.body) LIKE ? ORDER BY m.id DESC LIMIT ?''',(u['id'],'%'+text+'%',lim)).fetchall()
                results=[msg_obj(x,c) for x in rows]
            return self.send_json(200,{'results':results,'next_cursor':None})
        rd=re.fullmatch(r'/api/channels/(\d+)/read',path)
        if rd:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT id FROM channels WHERE id=?',(int(rd.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                r=c.execute('SELECT * FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
                last=r['last_read_event_id'] if r else 0
                unread=r['unread_count'] if r else 0; mentions=r['mention_count'] if r else 0
            return self.send_json(200,{'read_state':{'channel_id':ch['id'],'last_read_event_id':last,'unread_count':unread,'mention_count':mentions}})
        gm=re.fullmatch(r'/api/workspaces/([^/]+)/groups',path)
        if gm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(gm.group(1),)).fetchone()
                mem=w and c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not w: return self.error(404,'not_found')
                if not mem: return self.error(403,'forbidden')
                rows=c.execute('SELECT * FROM groups WHERE workspace_id=?',(w['id'],)).fetchall()
                out=[group_obj(x,c) for x in rows]
            return self.send_json(200,{'groups':out})
        im=re.fullmatch(r'/api/workspaces/([^/]+)/invitations',path)
        if im:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(im.group(1),)).fetchone()
                role=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not w: return self.error(404,'not_found')
                if not role or role['role'] not in ('owner','admin'): return self.error(403,'forbidden')
                rows=c.execute('SELECT code,workspace_id,invited_user_id,expires_at,max_uses,uses FROM invitations WHERE workspace_id=? AND revoked=0',(w['id'],)).fetchall()
            return self.send_json(200,{'invitations':[dict(x) for x in rows]})
        if path=='/api/auth/me':
            u=self.auth()
            return self.error(401,'unauthorized') if u is None else self.send_json(200,{'user':user_obj(u)})
        m=re.fullmatch(r'/api/users/(\d+)',path)
        if m:
            with db_lock, conn() as c: u=c.execute('SELECT * FROM users WHERE id=?',(int(m.group(1)),)).fetchone()
            return self.error(404,'not_found') if u is None else self.send_json(200,{'user':user_obj(u)})
        self.send_json(404,{'error':'not_found'})
    def do_POST(self):
        path=urlsplit(self.path).path
        if path=='/api/workspaces':
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json()
            if not isinstance(d,dict) or not isinstance(d.get('slug'),str) or not re.fullmatch(r'[a-z0-9-]{2,32}',d.get('slug','')) or not isinstance(d.get('name'),str) or not d['name']:
                return self.error(400,'invalid_workspace')
            with db_lock, conn() as c:
                if c.execute('SELECT 1 FROM workspaces WHERE slug=?',(d['slug'],)).fetchone(): return self.error(409,'slug_exists')
                cur=c.execute('INSERT INTO workspaces(slug,name,owner_id) VALUES(?,?,?)',(d['slug'],d['name'],u['id']))
                wid=cur.lastrowid
                c.execute('INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)',(wid,u['id'],'owner'))
                cc=c.execute('INSERT INTO channels(workspace_id,name) VALUES(?,?)',(wid,'general'))
                cid=cc.lastrowid
                c.execute('INSERT INTO channel_members(channel_id,user_id) VALUES(?,?)',(cid,u['id']))
                c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()
                ch=c.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone()
            return self.send_json(201,{'workspace':ws_obj(w),'general_channel':ch_obj(ch)})
        m=re.fullmatch(r'/api/channels/(\d+)/join',path)
        if m:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT c.*,w.join_mode FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(int(m.group(1)),)).fetchone()
                if ch is None: return self.error(404,'not_found')
                mem=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
                cmem=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                if ch['is_private'] and not cmem: return self.error(403,'forbidden')
                if not mem:
                    if ch['join_mode']!='open' or ch['is_private']: return self.error(403,'forbidden')
                    c.execute('INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'))
                elif mem['role']=='guest': return self.error(403,'forbidden')
                c.execute('INSERT OR IGNORE INTO channel_members(channel_id,user_id) VALUES(?,?)',(ch['id'],u['id']))
                emit_event(c,ch['id'],'member.joined',{'user_id':u['id']})
                c.commit()
                out=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
            return self.send_json(200,{'channel':ch_obj(out)})
        tm=re.fullmatch(r'/api/workspaces/([^/]+)/transfer_ownership',path)
        if tm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(tm.group(1),)).fetchone()
                if not w: return self.error(404,'not_found')
                if w['owner_id']!=u['id']: return self.error(403,'forbidden')
                target=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],d.get('new_owner_id'))).fetchone()
                if not target or target['role']!='admin': return self.error(400,'target_must_be_admin')
                c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
                c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],d['new_owner_id']))
                c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(d['new_owner_id'],w['id'])); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()
            return self.send_json(200,{'workspace':ws_obj(w)})
        cm=re.fullmatch(r'/api/workspaces/([^/]+)/channels',path)
        if cm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; name=d.get('name','')
            if not isinstance(name,str) or not re.fullmatch(r'[a-z0-9-]{1,32}',name) or any(k not in ('name','is_private','topic') for k in d): return self.error(400,'invalid_channel')
            private=bool(d.get('is_private',False)); topic=d.get('topic','')
            if not isinstance(topic,str) or len(topic)>250: return self.error(400,'invalid_topic')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(cm.group(1),)).fetchone()
                role=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not w: return self.error(404,'not_found')
                if not role: return self.error(403,'forbidden')
                if role['role']=='guest' or (private and role['role'] not in ('owner','admin')): return self.error(403,'forbidden')
                if c.execute('SELECT 1 FROM channels WHERE workspace_id=? AND name=?',(w['id'],name)).fetchone(): return self.error(409,'channel_exists')
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_private,topic) VALUES(?,?,?,?)',(w['id'],name,int(private),topic))
                c.execute('INSERT INTO channel_members(channel_id,user_id) VALUES(?,?)',(cur.lastrowid,u['id']))
                c.commit()
                ch=c.execute('SELECT * FROM channels WHERE id=?',(cur.lastrowid,)).fetchone()
            return self.send_json(201,{'channel':ch_obj(ch)})
        am=re.fullmatch(r'/api/channels/(\d+)/(archive|unarchive)',path)
        if am:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(int(am.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                if ch['owner_id']!=u['id']: return self.error(403,'forbidden')
                archived=am.group(2)=='archive'
                c.execute('UPDATE channels SET is_archived=? WHERE id=?',(int(archived),ch['id'])); emit_event(c,ch['id'],'channel.archived' if archived else 'channel.unarchived'); c.commit()
                out=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
            return self.send_json(200,{'channel':ch_obj(out)})
        jm=re.fullmatch(r'/api/channels/(\d+)/join',path)
        if jm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(int(jm.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                mem=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(ch['workspace_id'],u['id'])).fetchone()
                cm=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                if ch['is_private'] and not cm: return self.error(403,'forbidden')
                if not mem:
                    w=c.execute('SELECT join_mode FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()
                    if w['join_mode']!='open' or ch['is_private']: return self.error(403,'forbidden')
                    c.execute('INSERT INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)',(ch['workspace_id'],u['id'],'member'))
                elif mem['role']=='guest': return self.error(403,'forbidden')
                c.execute('INSERT OR IGNORE INTO channel_members(channel_id,user_id) VALUES(?,?)',(ch['id'],u['id'])); c.commit()
            return self.send_json(200,{'channel':ch_obj(ch)})
        lm=re.fullmatch(r'/api/channels/(\d+)/leave',path)
        if lm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            with db_lock, conn() as c:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(int(lm.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                c.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])); emit_event(c,ch['id'],'member.left',{'user_id':u['id']}); c.commit()
            return self.send_json(200,{'channel':ch_obj(ch)})
        msgm=re.fullmatch(r'/api/channels/(\d+)/messages',path)
        if msgm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; body=d.get('body')
            if not isinstance(body,str) or not body.strip(): return self.error(400,'empty_body')
            if body.startswith('/') and not body.startswith('//'):
                parts=body.split(' ',1); cmd=parts[0]; arg=parts[1] if len(parts)>1 else ''
                if cmd=='/me' and not arg.strip(): return self.error(400,'invalid_command')
                if cmd=='/shrug': body=(arg+' ' if arg else '')+'¯\\_(ツ)_/¯'
                elif cmd=='/me': body=body
                elif cmd not in ('/topic','/invite','/archive','/unarchive'): return self.error(400,'unknown_command')
            elif body.startswith('//'): body=body
            from datetime import datetime, timezone
            with db_lock, conn() as c:
                ch=c.execute('SELECT * FROM channels WHERE id=?',(int(msgm.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                if ch['is_archived'] and not (body.startswith('/unarchive') and ch['workspace_id']): return self.error(423,'channel_archived')
                member=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                if not member: return self.error(403,'forbidden')
                if body.startswith('/') and not body.startswith('//') and parts[0] in ('/topic','/archive','/unarchive','/invite'):
                    cmd,arg=parts[0],(parts[1].strip() if len(parts)>1 else '')
                    if cmd=='/topic':
                        if not arg or len(arg)>250: return self.error(400,'invalid_topic')
                        c.execute('UPDATE channels SET topic=? WHERE id=?',(arg,ch['id'])); c.commit()
                        out=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
                        return self.send_json(201,{'message':None,'channel':ch_obj(out)})
                    if cmd in ('/archive','/unarchive'):
                        if ch['workspace_id'] and c.execute('SELECT owner_id FROM workspaces WHERE id=?',(ch['workspace_id'],)).fetchone()['owner_id']!=u['id']: return self.error(403,'forbidden')
                        c.execute('UPDATE channels SET is_archived=? WHERE id=?',(1 if cmd=='/archive' else 0,ch['id'])); c.commit()
                        out=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
                        return self.send_json(201,{'message':None,'channel':ch_obj(out)})
                    if cmd=='/invite':
                        target=arg[1:] if arg.startswith('@') else arg
                        inv=c.execute('SELECT * FROM users WHERE username=?',(target,)).fetchone()
                        if not inv: return self.error(400,'unknown_user')
                        if ch['workspace_id']: c.execute('INSERT OR IGNORE INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)',(ch['workspace_id'],inv['id'],'member'))
                        c.execute('INSERT OR IGNORE INTO channel_members(channel_id,user_id) VALUES(?,?)',(ch['id'],inv['id'])); c.commit()
                        return self.send_json(201,{'message':None,'invited_user':user_obj(inv)})
                file_ids=d.get('file_ids',[])
                if not isinstance(file_ids,list): return self.error(400,'invalid_files')
                for fid in file_ids:
                    f=c.execute('SELECT * FROM files WHERE id=? AND uploader_id=?',(fid,u['id'])).fetchone()
                    used=c.execute('SELECT 1 FROM message_files WHERE file_id=?',(fid,)).fetchone()
                    if not f or used: return self.error(400,'invalid_file')
                ids=[]
                for m0 in re.finditer(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]+)',body):
                    if m0.group(1) in ('channel','here'): continue
                    q0=c.execute('SELECT id FROM users WHERE username=?',(m0.group(1),)).fetchone()
                    if q0 and q0['id']!=u['id'] and c.execute('SELECT 1 FROM workspace_members wm JOIN channels cc ON cc.workspace_id=wm.workspace_id WHERE cc.id=? AND wm.user_id=?',(ch['id'],q0['id'])).fetchone():
                        ids.append(q0['id'])
                    if ch['workspace_id']:
                        grp=c.execute('SELECT g.id FROM groups g WHERE g.workspace_id=? AND g.handle=?',(ch['workspace_id'],m0.group(1))).fetchone()
                        if grp:
                            ids += [x['user_id'] for x in c.execute('SELECT cm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND cm.user_id!=?',(grp['id'],ch['id'],u['id'])).fetchall()]
                if '@channel' in body:
                    ids += [x['user_id'] for x in c.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(ch['id'],u['id'])).fetchall()]
                if '@here' in body:
                    ids += [x['user_id'] for x in c.execute('SELECT user_id FROM ws_presence WHERE channel_id=? AND user_id!=?',(ch['id'],u['id'])).fetchall()]
                ids=sorted(set(ids))
                for mid in ids:
                    c.execute('INSERT INTO read_states(user_id,channel_id,mention_count) VALUES(?,?,1) ON CONFLICT(user_id,channel_id) DO UPDATE SET mention_count=mention_count+1',(mid,ch['id']))
                ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
                cur=c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,parent_id,mentions) VALUES(?,?,?,?,?,?)',(ch['id'],u['id'],body,ts,d.get('parent_id'),','.join(map(str,ids))))
                for fid in file_ids: c.execute('INSERT INTO message_files(message_id,file_id) VALUES(?,?)',(cur.lastrowid,fid))
                eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(ch['id'],)).fetchone()['n']
                kind='message.reply' if d.get('parent_id') else 'message.created'
                c.execute('INSERT INTO events(channel_id,event_id,type,payload) VALUES(?,?,?,?)',(ch['id'],eid,kind,json.dumps({'type':kind,'event_id':eid,'channel_id':ch['id'],'message_id':cur.lastrowid,'body':body})))
                c.commit()
                r=c.execute('SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=?',(cur.lastrowid,)).fetchone()
            obj=msg_obj(r,c)
            return self.send_json(201,{'message':obj})
        rm=re.fullmatch(r'/api/messages/(\d+)/reactions',path)
        if rm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; emoji=d.get('emoji')
            if not isinstance(emoji,str) or not emoji: return self.error(400,'invalid_emoji')
            with db_lock, conn() as c:
                m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(int(rm.group(1)),)).fetchone()
                if not m: return self.error(404,'not_found')
                c.execute('INSERT OR IGNORE INTO reactions(message_id,user_id,emoji) VALUES(?,?,?)',(m['id'],u['id'],emoji)); emit_event(c,m['channel_id'],'reaction.added',{'message_id':m['id'],'emoji':emoji}); c.commit()
                rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(m['id'],)).fetchall()
            return self.send_json(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in (x['ids'] or '').split(',')]} for x in rs]})
        pm=re.fullmatch(r'/api/messages/(\d+)/pin',path)
        if pm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            from datetime import datetime,timezone
            ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
            with db_lock, conn() as c:
                m=c.execute('SELECT * FROM messages WHERE id=? AND deleted=0',(int(pm.group(1)),)).fetchone()
                if not m: return self.error(404,'not_found')
                ok=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(m['channel_id'],u['id'])).fetchone()
                if not ok: return self.error(403,'forbidden')
                c.execute('INSERT OR IGNORE INTO pins(message_id,pinned_by,pinned_at) VALUES(?,?,?)',(m['id'],u['id'],ts)); c.commit()
                pin=c.execute('SELECT * FROM pins WHERE message_id=?',(m['id'],)).fetchone()
            return self.send_json(200,{'pin':{'message_id':pin['message_id'],'pinned_by':pin['pinned_by'],'pinned_at':pin['pinned_at']}})
        if path=='/api/dms':
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; other=d.get('user_id')
            with db_lock, conn() as c:
                target=c.execute('SELECT id FROM users WHERE id=?',(other,)).fetchone()
                if not target or other==u['id']: return self.error(404,'not_found')
                a,b=sorted((u['id'],int(other)))
                row=c.execute('SELECT channel_id FROM dm_pairs WHERE user_a=? AND user_b=?',(a,b)).fetchone()
                if row: return self.send_json(200,{'channel_id':row['channel_id']})
                cur=c.execute('INSERT INTO channels(workspace_id,name,is_dm) VALUES(0,?,1)',(f'dm-{a}-{b}',))
                cid=cur.lastrowid
                c.execute('INSERT INTO dm_pairs(user_a,user_b,channel_id) VALUES(?,?,?)',(a,b,cid))
                c.execute('INSERT INTO channel_members(channel_id,user_id) VALUES(?,?),(?,?)',(cid,a,cid,b)); c.commit()
            return self.send_json(200,{'channel_id':cid})
        if path=='/api/files':
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            import cgi
            length=int(self.headers.get('Content-Length','0'))
            if length>10*1024*1024+1024: return self.error(413,'file_too_large')
            body=self.rfile.read(length)
            ctype=self.headers.get('Content-Type','')
            try:
                env={'REQUEST_METHOD':'POST','CONTENT_TYPE':ctype,'CONTENT_LENGTH':str(length)}
                fs=cgi.FieldStorage(fp=__import__('io').BytesIO(body),headers=self.headers,environ=env)
                part=fs['file']; data=part.file.read(); filename=part.filename or 'file'; typ=part.type or 'application/octet-stream'
            except Exception: return self.error(400,'invalid_file')
            if len(data)>10*1024*1024: return self.error(413,'file_too_large')
            from datetime import datetime,timezone
            ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
            with db_lock, conn() as c:
                cur=c.execute('INSERT INTO files(uploader_id,filename,content_type,size,created_at,data) VALUES(?,?,?,?,?,?)',(u['id'],filename,typ,len(data),ts,data)); c.commit()
                fid=cur.lastrowid
            return self.send_json(201,{'file':{'id':fid,'uploader_id':u['id'],'filename':filename,'content_type':typ,'size':len(data),'created_at':ts}})
        rd=re.fullmatch(r'/api/channels/(\d+)/read',path)
        if rd:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; val=d.get('last_read_event_id',0)
            if not isinstance(val,int) or val<0: return self.error(400,'invalid_read_state')
            with db_lock, conn() as c:
                ch=c.execute('SELECT id FROM channels WHERE id=?',(int(rd.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                old=c.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
                val=max(val,old['last_read_event_id'] if old else 0)
                c.execute('INSERT INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?) ON CONFLICT(user_id,channel_id) DO UPDATE SET last_read_event_id=CASE WHEN excluded.last_read_event_id>read_states.last_read_event_id THEN excluded.last_read_event_id ELSE read_states.last_read_event_id END',(u['id'],ch['id'],val))
                c.commit()
                saved=c.execute('SELECT * FROM read_states WHERE user_id=? AND channel_id=?',(u['id'],ch['id'])).fetchone()
            return self.send_json(200,{'read_state':{'channel_id':ch['id'],'last_read_event_id':saved['last_read_event_id'],'unread_count':saved['unread_count'],'mention_count':saved['mention_count']}})
        gm=re.fullmatch(r'/api/workspaces/([^/]+)/groups',path)
        if gm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; handle=d.get('handle'); name=d.get('name'); users=d.get('user_ids',[])
            if not isinstance(handle,str) or not re.fullmatch(r'[A-Za-z0-9_-]{2,64}',handle) or not isinstance(name,str) or not isinstance(users,list): return self.error(400,'invalid_group')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(gm.group(1),)).fetchone()
                mem=w and c.execute('SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not w: return self.error(404,'not_found')
                if not mem: return self.error(403,'forbidden')
                if c.execute('SELECT 1 FROM groups WHERE workspace_id=? AND handle=?',(w['id'],handle)).fetchone(): return self.error(409,'group_exists')
                cur=c.execute('INSERT INTO groups(workspace_id,handle,name,creator_id) VALUES(?,?,?,?)',(w['id'],handle,name,u['id']))
                for uid in set(users): c.execute('INSERT OR IGNORE INTO group_members(group_id,user_id) VALUES(?,?)',(cur.lastrowid,uid))
                c.commit(); row=c.execute('SELECT * FROM groups WHERE id=?',(cur.lastrowid,)).fetchone()
                out=group_obj(row,c)
            return self.send_json(201,{'group':out})
        im=re.fullmatch(r'/api/workspaces/([^/]+)/invitations',path)
        if im:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            from datetime import datetime,timezone,timedelta
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(im.group(1),)).fetchone()
                role=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if not w: return self.error(404,'not_found')
                if not role or role['role'] not in ('owner','admin'): return self.error(403,'forbidden')
                target=None
                if d.get('invited_user_id') is not None: target=int(d['invited_user_id'])
                elif d.get('invited_username'):
                    z=c.execute('SELECT id FROM users WHERE username=?',(d['invited_username'],)).fetchone()
                    target=z['id'] if z else None
                uses=int(d.get('max_uses',1))
                if uses<1: return self.error(400,'invalid_max_uses')
                code=secrets.token_urlsafe(12)
                exp=d.get('expires_in_seconds')
                expires=(datetime.now(timezone.utc)+timedelta(seconds=int(exp))).isoformat() if exp else None
                c.execute('INSERT INTO invitations(code,workspace_id,creator_id,invited_user_id,expires_at,max_uses) VALUES(?,?,?,?,?,?)',(code,w['id'],u['id'],target,expires,uses)); c.commit()
            return self.send_json(201,{'invitation':{'code':code,'workspace_id':w['id'],'invited_user_id':target,'max_uses':uses,'uses':0,'expires_at':expires}})
        ac=re.fullmatch(r'/api/invitations/([^/]+)/accept',path)
        if ac:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            from datetime import datetime,timezone
            with db_lock, conn() as c:
                inv=c.execute('SELECT * FROM invitations WHERE code=? AND revoked=0',(ac.group(1),)).fetchone()
                if not inv or inv['uses']>=inv['max_uses'] or (inv['expires_at'] and inv['expires_at']<datetime.now(timezone.utc).isoformat()): return self.error(404,'not_found')
                if inv['invited_user_id'] and inv['invited_user_id']!=u['id']: return self.error(403,'forbidden')
                c.execute('INSERT OR IGNORE INTO workspace_members(workspace_id,user_id,role) VALUES(?,?,?)',(inv['workspace_id'],u['id'],'member'))
                c.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(inv['code'],)); c.commit()
            return self.send_json(200,{'accepted':True,'workspace_id':inv['workspace_id']})
        if path=='/api/auth/register':
            d=self.read_json()
            if not isinstance(d,dict): return self.error(400)
            username=d.get('username'); password=d.get('password'); display=d.get('display_name') or username
            if not isinstance(username,str) or not re.fullmatch(r'[A-Za-z0-9_]+',username) or not isinstance(password,str) or len(password)<8:
                return self.error(400,'invalid_credentials')
            if not isinstance(display,str) or not display or len(display)>100: return self.error(400,'invalid_display_name')
            with db_lock, conn() as c:
                if c.execute('SELECT 1 FROM users WHERE username=?',(username,)).fetchone(): return self.error(409,'username_exists')
                cur=c.execute('INSERT INTO users(username,password,display_name) VALUES(?,?,?)',(username,password_hash(password),display))
                uid=cur.lastrowid; tok=secrets.token_urlsafe(32)
                c.execute('INSERT INTO tokens(token,user_id) VALUES(?,?)',(tok,uid)); c.commit()
                u=c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            return self.send_json(201,{'user':user_obj(u),'token':tok})
        if path=='/api/auth/login':
            d=self.read_json()
            if not isinstance(d,dict): return self.error(401,'invalid_credentials')
            with db_lock, conn() as c: u=c.execute('SELECT * FROM users WHERE username=? AND password=?',(d.get('username'),password_hash(d.get('password','')))).fetchone()
            if u is None: return self.error(401,'invalid_credentials')
            tok=secrets.token_urlsafe(32)
            with db_lock, conn() as c: c.execute('INSERT INTO tokens(token,user_id) VALUES(?,?)',(tok,u['id'])); c.commit()
            return self.send_json(200,{'user':user_obj(u),'token':tok})
        return self.error(404,'not_found')
    def do_DELETE(self):
        path=urlsplit(self.path).path; m=re.fullmatch(r'/api/messages/(\d+)',path)
        rm=re.fullmatch(r'/api/messages/(\d+)/reactions/(.+)',path)
        pm=re.fullmatch(r'/api/messages/(\d+)/pin',path)
        u=self.auth()
        if u is None: return self.error(401,'unauthorized')
        if pm:
            with db_lock, conn() as c: c.execute('DELETE FROM pins WHERE message_id=?',(int(pm.group(1)),)); c.commit()
            return self.send_json(200,{'unpinned':True})
        if rm:
            with db_lock, conn() as c:
                from urllib.parse import unquote
                c.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(int(rm.group(1)),u['id'],unquote(rm.group(2)))); mm=c.execute('SELECT channel_id FROM messages WHERE id=?',(int(rm.group(1)),)).fetchone(); emit_event(c,mm['channel_id'],'reaction.removed',{'message_id':int(rm.group(1))}); c.commit()
                rs=c.execute('SELECT emoji,COUNT(*) n,GROUP_CONCAT(user_id) ids FROM reactions WHERE message_id=? GROUP BY emoji',(int(rm.group(1)),)).fetchall()
            return self.send_json(200,{'reactions':[{'emoji':x['emoji'],'count':x['n'],'user_ids':[int(v) for v in (x['ids'] or '').split(',') if v]} for x in rs]})
        gd=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',path)
        if gd:
            with db_lock, conn() as c:
                g=c.execute('SELECT g.*,w.owner_id FROM groups g JOIN workspaces w ON w.id=g.workspace_id WHERE w.slug=? AND g.handle=?',(gd.group(1),gd.group(2))).fetchone()
                if not g: return self.send_json(200,{'deleted':True})
                if not u or u['id'] not in (g['creator_id'],g['owner_id']): return self.error(403,'forbidden')
                c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],)); c.execute('DELETE FROM groups WHERE id=?',(g['id'],)); c.commit()
            return self.send_json(200,{'deleted':True})
        iv=re.fullmatch(r'/api/workspaces/([^/]+)/invitations/([^/]+)',path)
        if iv:
            with db_lock, conn() as c:
                row=c.execute('SELECT i.*,w.owner_id FROM invitations i JOIN workspaces w ON w.id=i.workspace_id WHERE w.slug=? AND i.code=?',(iv.group(1),iv.group(2))).fetchone()
                if not row: return self.send_json(200,{'deleted':True})
                if not u or u['id']!=row['owner_id']: return self.error(403,'forbidden')
                c.execute('UPDATE invitations SET revoked=1 WHERE code=?',(row['code'],)); c.commit()
            return self.send_json(200,{'deleted':True})
        if not m: return self.error(404,'not_found')
        with db_lock, conn() as c:
            r=c.execute('SELECT m.*,w.owner_id FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN workspaces w ON w.id=ch.workspace_id WHERE m.id=?',(int(m.group(1)),)).fetchone()
            if not r: return self.send_json(200,{'deleted':True})
            if r['author_id']!=u['id'] and r['owner_id']!=u['id']: return self.error(403,'forbidden')
            c.execute('UPDATE messages SET deleted=1 WHERE id=?',(r['id'],)); c.execute('DELETE FROM reactions WHERE message_id=?',(r['id'],)); emit_event(c,r['channel_id'],'message.deleted',{'message_id':r['id']}); c.commit()
        return self.send_json(200,{'deleted':True})
    def do_PATCH(self):
        path=urlsplit(self.path).path
        mm=re.fullmatch(r'/api/workspaces/([^/]+)/members/(\d+)',path)
        if mm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}; newrole=d.get('role')
            if newrole not in ('owner','admin','member','guest'): return self.error(400,'invalid_role')
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(mm.group(1),)).fetchone()
                actor=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                target=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],int(mm.group(2)))).fetchone()
                if not w or not target: return self.error(404,'not_found')
                if not actor or actor['role'] not in ('owner','admin'): return self.error(403,'forbidden')
                if newrole=='owner' or int(mm.group(2))==w['owner_id'] or (actor['role']=='admin' and target['role'] in ('admin','owner')): return self.error(403 if newrole!='owner' else 400,'forbidden')
                c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',(newrole,w['id'],int(mm.group(2)))); c.commit()
                row=c.execute('SELECT m.user_id,m.role,u.username,u.display_name FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? AND m.user_id=?',(w['id'],int(mm.group(2)))).fetchone()
            return self.send_json(200,{'member':dict(row)})
        tm=re.fullmatch(r'/api/workspaces/([^/]+)/transfer_ownership',path)
        if tm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(tm.group(1),)).fetchone()
                if not w: return self.error(404,'not_found')
                if w['owner_id']!=u['id']: return self.error(403,'forbidden')
                target=c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],d.get('new_owner_id'))).fetchone()
                if not target or target['role']!='admin': return self.error(400,'target_must_be_admin')
                c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',('admin',w['id'],u['id']))
                c.execute('UPDATE workspace_members SET role=? WHERE workspace_id=? AND user_id=?',('owner',w['id'],d['new_owner_id']))
                c.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(d['new_owner_id'],w['id'])); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()
            return self.send_json(200,{'workspace':ws_obj(w)})
        msgp=re.fullmatch(r'/api/messages/(\d+)',path)
        if msgp:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            if not isinstance(d.get('body'),str) or not d['body'].strip(): return self.error(400,'empty_body')
            from datetime import datetime,timezone
            ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
            with db_lock, conn() as c:
                r=c.execute('SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=?',(int(msgp.group(1)),)).fetchone()
                if not r: return self.error(404,'not_found')
                if r['deleted']: return self.error(409,'deleted')
                if r['author_id']!=u['id']: return self.error(403,'forbidden')
                c.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(d['body'],ts,r['id'])); emit_event(c,r['channel_id'],'message.updated',{'message_id':r['id']}); c.commit()
                r=c.execute('SELECT m.*,u.username,u.display_name FROM messages m JOIN users u ON u.id=m.author_id WHERE m.id=?',(r['id'],)).fetchone()
                obj=msg_obj(r,c)
            return self.send_json(200,{'message':obj})
        gp=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',path)
        if gp:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            with db_lock, conn() as c:
                g=c.execute('SELECT g.*,w.owner_id FROM groups g JOIN workspaces w ON w.id=g.workspace_id WHERE w.slug=? AND g.handle=?',(gp.group(1),gp.group(2))).fetchone()
                if not g: return self.error(404,'not_found')
                if u['id'] not in (g['creator_id'],g['owner_id']): return self.error(403,'forbidden')
                if 'name' in d: c.execute('UPDATE groups SET name=? WHERE id=?',(d['name'],g['id']))
                if 'user_ids' in d:
                    c.execute('DELETE FROM group_members WHERE group_id=?',(g['id'],))
                    for uid in d['user_ids']: c.execute('INSERT OR IGNORE INTO group_members(group_id,user_id) VALUES(?,?)',(g['id'],uid))
                c.commit(); g=c.execute('SELECT * FROM groups WHERE id=?',(g['id'],)).fetchone()
                out=group_obj(g,c)
            return self.send_json(200,{'group':out})
        cm=re.fullmatch(r'/api/channels/(\d+)',path)
        if cm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            if set(d)-{'topic'} or not isinstance(d.get('topic'),str) or len(d.get('topic',''))>250: return self.error(400,'invalid_topic')
            with db_lock, conn() as c:
                ch=c.execute('SELECT c.*,w.owner_id FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(int(cm.group(1)),)).fetchone()
                if not ch: return self.error(404,'not_found')
                ok=c.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(ch['id'],u['id'])).fetchone()
                if not ok and ch['owner_id']!=u['id']: return self.error(403,'forbidden')
                c.execute('UPDATE channels SET topic=? WHERE id=?',(d['topic'],ch['id'])); emit_event(c,ch['id'],'channel.updated'); c.commit()
                out=c.execute('SELECT * FROM channels WHERE id=?',(ch['id'],)).fetchone()
            return self.send_json(200,{'channel':ch_obj(out)})
        wm=re.fullmatch(r'/api/workspaces/([^/]+)',path)
        if wm:
            u=self.auth()
            if u is None: return self.error(401,'unauthorized')
            d=self.read_json() or {}
            with db_lock, conn() as c:
                w=c.execute('SELECT * FROM workspaces WHERE slug=?',(wm.group(1),)).fetchone()
                role=w and c.execute('SELECT role FROM workspace_members WHERE workspace_id=? AND user_id=?',(w['id'],u['id'])).fetchone()
                if w is None: return self.error(404,'not_found')
                if not role or role['role'] not in ('owner','admin'): return self.error(403,'forbidden')
                if set(d)-{'name','join_mode'} or ('join_mode' in d and d['join_mode'] not in ('open','invite_only')): return self.error(400,'invalid_workspace')
                vals=[]; sets=[]
                for k in ('name','join_mode'):
                    if k in d: sets.append(k+'=?'); vals.append(d[k])
                if sets: c.execute('UPDATE workspaces SET '+','.join(sets)+' WHERE id=?',vals+[w['id']]); c.commit()
                w=c.execute('SELECT * FROM workspaces WHERE id=?',(w['id'],)).fetchone()
            return self.send_json(200,{'workspace':ws_obj(w)})
        if path!='/api/users/me': return self.error(404,'not_found')
        u=self.auth()
        if u is None: return self.error(401,'unauthorized')
        d=self.read_json()
        if not isinstance(d,dict): return self.error(400)
        allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
        if any(k not in allowed for k in d): return self.error(400,'invalid_field')
        limits={'display_name':100,'avatar_url':500,'status_text':250,'status_emoji':32,'timezone':128}
        for k,v in d.items():
            if not isinstance(v,str) or len(v)>limits[k]: return self.error(400,'invalid_field')
        if 'timezone' in d:
            try: ZoneInfo(d['timezone'])
            except ZoneInfoNotFoundError: return self.error(400,'invalid_timezone')
        if d:
            sets=', '.join(k+'=?' for k in d); vals=list(d.values())+[u['id']]
            with db_lock, conn() as c:
                c.execute('UPDATE users SET '+sets+' WHERE id=?',vals); c.commit()
                fresh0=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone()
                c.execute('INSERT INTO global_events(type,payload) VALUES(?,?)',('user.updated',json.dumps({'type':'user.updated','user':user_obj(fresh0)}))); c.commit()
        with db_lock, conn() as c: fresh=c.execute('SELECT * FROM users WHERE id=?',(u['id'],)).fetchone()
        self.send_json(200,{'user':user_obj(fresh)})
def main():
    ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),Handler).serve_forever()
if __name__=='__main__': main()
