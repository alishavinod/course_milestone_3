#!/usr/bin/env python3
import hashlib, json, os, re, secrets, sqlite3, cgi, io
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DB='/app/huddle.db'
NODE=int(os.environ.get('NODE_ID','0'))
PORT=int(os.environ.get('PORT','8000'))
db=sqlite3.connect(DB,check_same_thread=False,timeout=30)
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA busy_timeout=5000')
db.execute('''CREATE TABLE IF NOT EXISTS users(
 id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
 display_name TEXT NOT NULL, timezone TEXT NOT NULL DEFAULT 'UTC',
 avatar_url TEXT NOT NULL DEFAULT '', status_text TEXT NOT NULL DEFAULT '',
 status_emoji TEXT NOT NULL DEFAULT '')''')
db.execute('CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY,user_id TEXT NOT NULL)')
db.execute('CREATE TABLE IF NOT EXISTS workspaces(id TEXT PRIMARY KEY,slug TEXT UNIQUE,name TEXT,owner_id TEXT,join_mode TEXT)')
db.execute('CREATE TABLE IF NOT EXISTS members(workspace_id TEXT,user_id TEXT,role TEXT,PRIMARY KEY(workspace_id,user_id))')
db.execute("CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY,workspace_id TEXT,name TEXT,is_private INTEGER DEFAULT 0,is_dm INTEGER DEFAULT 0,topic TEXT,is_archived INTEGER DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS channel_members(channel_id TEXT,user_id TEXT,PRIMARY KEY(channel_id,user_id))")
db.execute("CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,channel_id TEXT,author_id TEXT,body TEXT,parent_id TEXT,created_at TEXT,deleted INTEGER DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS reactions(message_id TEXT,user_id TEXT,emoji TEXT,PRIMARY KEY(message_id,user_id,emoji))")
db.execute("CREATE TABLE IF NOT EXISTS pins(message_id TEXT PRIMARY KEY,pinned_by TEXT,pinned_at TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS dm_pairs(pair TEXT PRIMARY KEY,channel_id TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,uploader_id TEXT,filename TEXT,content_type TEXT,size INTEGER,created_at TEXT,data BLOB,attached INTEGER DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS message_files(message_id TEXT,file_id TEXT,PRIMARY KEY(message_id,file_id))")
db.execute("CREATE TABLE IF NOT EXISTS read_states(user_id TEXT,channel_id TEXT,last_read_event_id INTEGER DEFAULT 0,PRIMARY KEY(user_id,channel_id))")
db.execute("CREATE TABLE IF NOT EXISTS ws_subscriptions(user_id TEXT,channel_id TEXT,PRIMARY KEY(user_id,channel_id))")
db.execute("CREATE TABLE IF NOT EXISTS events(channel_id TEXT,event_id INTEGER,kind TEXT,payload TEXT,PRIMARY KEY(channel_id,event_id))")
db.execute("CREATE TABLE IF NOT EXISTS global_events(id INTEGER PRIMARY KEY AUTOINCREMENT,payload TEXT)")
db.commit()
db.execute("CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY,workspace_id TEXT,handle TEXT,name TEXT,creator_id TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS group_members(group_id TEXT,user_id TEXT,PRIMARY KEY(group_id,user_id))")
db.execute("CREATE TABLE IF NOT EXISTS invitations(code TEXT PRIMARY KEY,workspace_id TEXT,creator_id TEXT,expires_at REAL,max_uses INTEGER,uses INTEGER DEFAULT 0,invited_user_id TEXT,revoked INTEGER DEFAULT 0)")
db.commit()
try: db.execute("ALTER TABLE messages ADD COLUMN edited_at TEXT")
except sqlite3.OperationalError: pass
db.commit()
db.commit()

def emit_event(channel_id,kind,payload):
    try:
        eid=db.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(channel_id,)).fetchone()[0]
        db.execute('INSERT INTO events VALUES(?,?,?,?)',(channel_id,eid,kind,json.dumps(payload,separators=(',',':')))); db.commit()
    except Exception: pass
def nowid():
    return secrets.token_hex(12)
def hashed(p):
    return hashlib.sha256(p.encode()).hexdigest()
def user_obj(row):
    return {'id':row[0],'username':row[1],'display_name':row[3],
            'timezone':row[4],'avatar_url':row[5],'status_text':row[6],
            'status_emoji':row[7]}
def workspace(row):
    return {'id':row[0],'slug':row[1],'name':row[2],'owner_id':row[3],'join_mode':row[4]}
def file_obj(row):
    return {'id':row[0],'uploader_id':row[1],'filename':row[2],'content_type':row[3],'size':row[4],'created_at':row[5]}
def group_obj(row):
    return {'id':row[0],'handle':row[2],'name':row[3],'member_user_ids':[r[0] for r in db.execute('SELECT user_id FROM group_members WHERE group_id=?',(row[0],)).fetchall()]}
def message_obj(row):
    u=get_user(row[2])
    mentions=[]
    if '@channel' in row[3]:
        mentions += [z[0] for z in db.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(row[1],row[2])).fetchall()]
    elif '@here' in row[3]:
        sc=sqlite3.connect(DB,timeout=5); mentions += [z[0] for z in sc.execute('SELECT cm.user_id FROM channel_members cm JOIN channels c ON c.id=cm.channel_id JOIN members wm ON wm.user_id=cm.user_id AND wm.workspace_id=c.workspace_id WHERE cm.channel_id=? AND cm.user_id!=? AND wm.role IN (\'member\',\'guest\')',(row[1],row[2])).fetchall()]; sc.close()
    for h in re.findall(r'(?<![\\w@])@([A-Za-z0-9_-]+)',row[3]):
        for g in db.execute('SELECT id FROM groups WHERE handle=? AND workspace_id=(SELECT workspace_id FROM channels WHERE id=?)',(h,row[1])).fetchall():
            mentions += [z[0] for z in db.execute('SELECT cm.user_id FROM group_members gm JOIN channel_members cm ON cm.user_id=gm.user_id WHERE gm.group_id=? AND cm.channel_id=? AND cm.user_id!=?',(g[0],row[1],row[2])).fetchall()]
        mentions += [z[0] for z in db.execute('SELECT u.id FROM users u JOIN members wm ON wm.user_id=u.id JOIN channels cc ON cc.workspace_id=wm.workspace_id WHERE cc.id=? AND u.username=? AND u.id!=?',(row[1],h,row[2])).fetchall()]
    return {'id':row[0],'channel_id':row[1],'author_id':row[2],'author':user_obj(u) if u else None,'body':row[3],'parent_id':row[4],
      'reply_count':db.execute('SELECT COUNT(*) FROM messages WHERE parent_id=? AND deleted=0',(row[0],)).fetchone()[0],
      'created_at':row[5],'edited_at':row[7] if len(row)>7 else None,
      'files':[file_obj(r) for r in db.execute('SELECT f.id,f.uploader_id,f.filename,f.content_type,f.size,f.created_at,f.data,f.attached FROM files f JOIN message_files mf ON mf.file_id=f.id WHERE mf.message_id=?',(row[0],)).fetchall()],
      'reactions':[{'emoji':r[0],'count':r[1],'user_ids':[z[0] for z in db.execute('SELECT user_id FROM reactions WHERE message_id=? AND emoji=?',(row[0],r[0])).fetchall()]} for r in db.execute('SELECT emoji,COUNT(*) FROM reactions WHERE message_id=? GROUP BY emoji',(row[0],)).fetchall()],
      'mentions':list(dict.fromkeys(mentions))}
def channel(row):
    return {'id':row[0],'workspace_id':row[1],'name':row[2],'is_private':bool(row[3]),'is_dm':bool(row[4]),'topic':row[5] or '','is_archived':bool(row[6])}
def get_user_by_name(n):
    r=db.execute('SELECT id FROM users WHERE username=?',(n,)).fetchone(); return r[0] if r else None
def get_user(uid):
    return db.execute('SELECT id,username,password,display_name,timezone,avatar_url,status_text,status_emoji FROM users WHERE id=?',(uid,)).fetchone()
def read_json(h):
    try:
        n=int(h.headers.get('Content-Length','0'))
        return json.loads(h.rfile.read(n))
    except Exception:
        return None

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def send_json(self,status,obj):
        b=json.dumps(obj,separators=(',',':')).encode()
        self.send_response(status); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def auth(self):
        v=self.headers.get('Authorization','')
        if not v.startswith('Bearer '): return None
        c=sqlite3.connect(DB,timeout=5)
        try:
            r=c.execute('SELECT u.id,u.username,u.password,u.display_name,u.timezone,u.avatar_url,u.status_text,u.status_emoji FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(v[7:].strip(),)).fetchone()
            return r
        finally:
            c.close()
    def do_GET(self):
        url=urlparse(self.path); p=url.path
        u=self.auth()
        if self.headers.get('Upgrade','').lower()=='websocket' and p=='/api/ws':
            import base64, hashlib, struct, select, time
            wt=parse_qs(url.query).get('token',[''])[0]
            wdb=sqlite3.connect(DB,timeout=30)
            wr=wdb.execute('SELECT user_id FROM tokens WHERE token=?',(wt,)).fetchone()
            if not wr: return self.send_json(401,{'error':'unauthorized'})
            ws_user=wr[0]
            key=self.headers.get('Sec-WebSocket-Key','')
            if not key: return self.send_json(400,{'error':'websocket_key_required'})
            accept=base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.send_response(101,'Switching Protocols'); self.send_header('Upgrade','websocket'); self.send_header('Connection','Upgrade'); self.send_header('Sec-WebSocket-Accept',accept); self.end_headers(); self.wfile.flush()
            def rd():
                h=self.rfile.read(2)
                if len(h)<2:return None
                n=h[1]&127
                if n==126:n=struct.unpack('!H',self.rfile.read(2))[0]
                elif n==127:n=struct.unpack('!Q',self.rfile.read(8))[0]
                mask=self.rfile.read(4) if h[1]&128 else b''; z=self.rfile.read(n)
                return json.loads(bytes(v^mask[i%4] for i,v in enumerate(z)).decode()) if mask else json.loads(z.decode())
            def wr(o):
                z=json.dumps(o,separators=(',',':')).encode(); n=len(z)
                self.wfile.write(bytes([129,n]) if n<126 else bytes([129,126])+struct.pack('!H',n)); self.wfile.write(z); self.wfile.flush()
            ghead=wdb.execute('SELECT COALESCE(MAX(id),0) FROM global_events').fetchone()[0]
            first=None
            ready,_,_=select.select([self.connection],[],[],0.25)
            if ready: first=rd()
            ch=str(first.get('channel_id')) if first and first.get('channel_id') is not None else None; typ=first.get('type') if first else None; since=int(first.get('since_event_id',0) or 0) if first else 0
            if ch is not None and typ=='subscribe':
                wdb.execute('INSERT OR REPLACE INTO ws_subscriptions VALUES(?,?)',(ws_user,ch)); wdb.commit()
            if typ=='resume':
                rows=wdb.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(ch,since)).fetchall()
                for eid,k,payload in rows: wr(dict(json.loads(payload),type=k,event_id=eid,channel_id=ch))
                head=wdb.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch,)).fetchone()[0]; wr({'type':'resumed','channel_id':ch,'head_event_id':head})
            else:
                head=wdb.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch,)).fetchone()[0]; wr({'type':'subscribed','channel_id':ch,'head_event_id':head})
            while True:
                for gid,gpayload in wdb.execute('SELECT id,payload FROM global_events WHERE id>? ORDER BY id',(ghead,)).fetchall():
                    wr(json.loads(gpayload)); ghead=gid
                ready,_,_=select.select([self.connection],[],[],0.15)
                if ready:
                    try:
                        q=rd()
                        if q and q.get('type')=='subscribe':
                            qch=str(q.get('channel_id'))
                            wdb.execute('INSERT OR REPLACE INTO ws_subscriptions VALUES(?,?)',(ws_user,qch)); wdb.commit()
                        elif q and q.get('type')=='resume':
                            for eid,k,payload in wdb.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(str(q.get('channel_id')),int(q.get('since_event_id',0)))):
                                wr(dict(json.loads(payload),type=k,event_id=eid,channel_id=str(q.get('channel_id'))))
                            hh=wdb.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(str(q.get('channel_id')),)).fetchone()[0]; wr({'type':'resumed','channel_id':str(q.get('channel_id')),'head_event_id':hh})
                    except Exception: break
                if ch is None: continue
                for eid,k,payload in wdb.execute('SELECT event_id,kind,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(ch,head)):
                    wr(dict(json.loads(payload),type=k,event_id=eid,channel_id=ch)); head=eid
            wdb.execute('DELETE FROM ws_subscriptions WHERE user_id=?',(ws_user,)); wdb.commit(); wdb.close()
            return
        if p=='/api/workspaces':
            if not u: return self.send_json(401,{'error':'unauthorized'})
            rows=db.execute('SELECT w.* FROM workspaces w JOIN members m ON m.workspace_id=w.id WHERE m.user_id=?',(u[0],)).fetchall()
            return self.send_json(200,{'workspaces':[workspace(r) for r in rows]})
        m=re.fullmatch(r'/api/files/([^/]+)(/download)?',p)
        if m:
            f=db.execute('SELECT * FROM files WHERE id=?',(m.group(1),)).fetchone()
            if not f: return self.send_json(404,{'error':'not_found'})
            if m.group(2):
                b=f[6] or b''; self.send_response(200); self.send_header('Content-Type',f[3]); self.send_header('Content-Disposition','attachment; filename="'+f[2]+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
            return self.send_json(200,{'file':file_obj(f)})
        if p=='/api/search':
            if not u: return self.send_json(401,{'error':'unauthorized'})
            qv=parse_qs(url.query).get('q',[''])[0].lower()
            try: lim=int(parse_qs(url.query).get('limit',['50'])[0])
            except: return self.send_json(400,{'error':'invalid_limit'})
            if lim<1 or lim>200: return self.send_json(400,{'error':'invalid_limit'})
            rows=db.execute('SELECT m.* FROM messages m JOIN channel_members cm ON cm.channel_id=m.channel_id AND cm.user_id=? WHERE m.deleted=0 AND lower(m.body) LIKE ? ORDER BY m.rowid DESC LIMIT ?',(u[0],'%'+qv+'%',lim)).fetchall()
            return self.send_json(200,{'results':[message_obj(r) for r in rows],'next_cursor':None})
        m=re.fullmatch(r'/api/channels/([^/]+)/read',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT id FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            stored=db.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u[0],c[0])).fetchone(); last=stored[0] if stored else 0; rs={'channel_id':c[0],'last_read_event_id':last,'unread_count':0,'mention_count':db.execute('SELECT COUNT(*) FROM messages m JOIN users au ON au.id=m.author_id WHERE m.channel_id=? AND m.deleted=0 AND m.author_id!=? AND instr(m.body,"@"||?)>0',(c[0],u[0],u[1])).fetchone()[0]}
            return self.send_json(200,{'read_state':rs})
        m=re.fullmatch(r'/api/channels/([^/]+)/messages',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            q=parse_qs(url.query); raw=q.get('limit',['50'])[0]
            try: lim=int(raw)
            except: return self.send_json(400,{'error':'invalid_limit'})
            if lim<1 or lim>200: return self.send_json(400,{'error':'invalid_limit'})
            cur=q.get('cursor',[None])[0]
            if cur is not None:
                try: int(cur)
                except: return self.send_json(400,{'error':'invalid_cursor'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            base=int(cur or 9223372036854775807); rows=db.execute('SELECT * FROM messages WHERE channel_id=? AND deleted=0 AND parent_id IS NULL AND rowid<? ORDER BY rowid DESC LIMIT ?', (c[0],base,lim+1)).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            return self.send_json(200,{'messages':[message_obj(r) for r in rows],'next_cursor':str(rows[-1][0] and db.execute('SELECT rowid FROM messages WHERE id=?',(rows[-1][0],)).fetchone()[0]) if more else None})
        m=re.fullmatch(r'/api/messages/([^/]+)/replies',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            q=parse_qs(url.query); raw=q.get('limit',['50'])[0]
            try: lim=int(raw)
            except: return self.send_json(400,{'error':'invalid_limit'})
            if lim<1 or lim>200: return self.send_json(400,{'error':'invalid_limit'})
            cur=q.get('cursor',[None])[0]
            if cur is not None:
                try: int(cur)
                except: return self.send_json(400,{'error':'invalid_cursor'})
            rows=db.execute('SELECT * FROM messages WHERE parent_id=? AND deleted=0 ORDER BY rowid ASC LIMIT ? OFFSET ?', (m.group(1),lim+1,int(cur or 0))).fetchall()
            more=len(rows)>lim; rows=rows[:lim]
            return self.send_json(200,{'replies':[message_obj(r) for r in rows],'next_cursor':str(int(cur or 0)+lim) if more else None})
        m=re.fullmatch(r'/api/channels/([^/]+)/pins',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            if c[3] and not db.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c[0],u[0])).fetchone():
                return self.send_json(403,{'error':'forbidden'})
            q=parse_qs(url.query); raw=q.get('limit',['50'])[0]
            try: lim=int(raw)
            except: return self.send_json(400,{'error':'invalid_limit'})
            if lim<1 or lim>200: return self.send_json(400,{'error':'invalid_limit'})
            rows=db.execute('SELECT p.*,m.* FROM pins p JOIN messages m ON m.id=p.message_id WHERE m.channel_id=? AND m.deleted=0 ORDER BY p.rowid DESC LIMIT ?',(c[0],lim)).fetchall()
            pins=[{'message':message_obj(r[3:]),'pinned_by':r[1],'pinned_at':r[2]} for r in rows]
            return self.send_json(200,{'pins':pins,'next_cursor':None})
        m=re.fullmatch(r'/api/channels/([^/]+)/members',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            rows=db.execute('SELECT u.id,u.username,u.password,u.display_name,u.timezone,u.avatar_url,u.status_text,u.status_emoji FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(c[0],)).fetchall()
            return self.send_json(200,{'members':[user_obj(r) for r in rows]})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/(groups|invitations)',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            mem=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not mem: return self.send_json(403,{'error':'forbidden'})
            if m.group(2)=='groups':
                return self.send_json(200,{'groups':[group_obj(r) for r in db.execute('SELECT * FROM groups WHERE workspace_id=?',(w[0],)).fetchall()]})
            if mem[0] not in ('owner','admin'): return self.send_json(403,{'error':'forbidden'})
            import time
            rows=db.execute('SELECT code,workspace_id,creator_id,expires_at,max_uses,uses,invited_user_id FROM invitations WHERE workspace_id=? AND revoked=0 AND (expires_at=0 OR expires_at>?)',(w[0],time.time())).fetchall()
            return self.send_json(200,{'invitations':[{'code':r[0],'workspace_id':r[1],'max_uses':r[4],'uses':r[5],'invited_user_id':r[6]} for r in rows]})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/members',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            rows=db.execute('SELECT user_id,role FROM members WHERE workspace_id=?',(w[0],)).fetchall()
            return self.send_json(200,{'members':[{'user_id':a,'role':b} for a,b in rows]})
        m=re.fullmatch(r'/api/channels/([^/]+)',p)
        if m:
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            w=db.execute('SELECT * FROM workspaces WHERE id=?',(c[1],)).fetchone()
            member=db.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c[0],u[0])).fetchone()
            if not member and u[0]!=w[3]: return self.send_json(403,{'error':'forbidden'})
            topic=x.get('topic') if isinstance(x,dict) else None
            if not isinstance(topic,str) or len(topic)>250: return self.send_json(400,{'error':'invalid_topic'})
            db.execute('UPDATE channels SET topic=? WHERE id=?',(topic,c[0])); db.commit(); emit_event(c[0],'channel.updated',{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
            return self.send_json(200,{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            mem=db.execute('SELECT 1 FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not mem: return self.send_json(403,{'error':'forbidden'})
            arch=parse_qs(url.query).get('include_archived',['0'])[0] in ('1','true')
            clause='' if arch else ' AND (c.is_archived=0 OR c.is_archived IS NULL)'
            cs=db.execute('SELECT c.* FROM channels c LEFT JOIN channel_members cm ON cm.channel_id=c.id AND cm.user_id=? WHERE c.workspace_id=?'+clause+' AND (c.is_private=0 OR cm.user_id IS NOT NULL OR c.workspace_id IN (SELECT id FROM workspaces WHERE owner_id=?))',(u[0],w[0],u[0])).fetchall()
            return self.send_json(200,{'workspace':workspace(w),'channels':[channel(c) for c in cs],'read_state':{}})
        p=urlparse(self.path).path
        if p=='/api/health': return self.send_json(200,{'status':'ok','node_id':NODE})
        if p=='/api/auth/me':
            u=self.auth()
            return self.send_json(200,{'user':user_obj(u)}) if u else self.send_json(401,{'error':'unauthorized'})
        m=re.fullmatch(r'/api/users/([^/]+)',p)
        if m:
            u=get_user(m.group(1))
            return self.send_json(200,{'user':user_obj(u)}) if u else self.send_json(404,{'error':'not_found'})
        if p=='/':
            b=__import__('base64').b64decode('PCFkb2N0eXBlIGh0bWw+PGh0bWw+PGhlYWQ+PG1ldGEgY2hhcnNldD0idXRmLTgiPjx0aXRsZT5IdWRkbGU8L3RpdGxlPjxzdHlsZT4KOnJvb3R7Zm9udC1mYW1pbHk6QXJpYWwsc2Fucy1zZXJpZn1ib2R5e21hcmdpbjowO2JhY2tncm91bmQ6I2Y4ZjhmODtjb2xvcjojMjIyfSNhcHB7ZGlzcGxheTpmbGV4O2hlaWdodDoxMDB2aH0uc2lkZWJhcnt3aWR0aDoyNTBweDtiYWNrZ3JvdW5kOiMzZjBmNGY7Y29sb3I6d2hpdGU7cGFkZGluZzoxOHB4O2JveC1zaXppbmc6Ym9yZGVyLWJveH0ubWFpbntmbGV4OjE7cGFkZGluZzoyNHB4fS50aHJlYWR7d2lkdGg6MzIwcHg7YmFja2dyb3VuZDojZmZmO2JvcmRlci1sZWZ0OjFweCBzb2xpZCAjZGRkO3BhZGRpbmc6MThweH0uaGlkZGVue2Rpc3BsYXk6bm9uZX0ucHJpbWFyeXtiYWNrZ3JvdW5kOiMwMDdhNWE7Y29sb3I6I2ZmZmZmZn0uZGFuZ2Vye2JhY2tncm91bmQ6I2UwMWU1YTtjb2xvcjojZmZmZmZmfS5zZWNvbmRhcnl7YmFja2dyb3VuZDojMTI2NGEzO2NvbG9yOiNmZmZmZmZ9YnV0dG9ue2JvcmRlcjowO3BhZGRpbmc6OXB4IDE0cHg7Ym9yZGVyLXJhZGl1czo0cHg7Y3Vyc29yOnBvaW50ZXI7bWFyZ2luOjNweH1pbnB1dCx0ZXh0YXJlYSxzZWxlY3R7cGFkZGluZzo5cHg7bWFyZ2luOjRweDtib3JkZXI6MXB4IHNvbGlkICNiYmI7Ym9yZGVyLXJhZGl1czo0cHh9LmNoYW5uZWwtZW50cnl7ZGlzcGxheTpibG9jaztjb2xvcjp3aGl0ZTtwYWRkaW5nOjhweDtjdXJzb3I6cG9pbnRlcn0ubWVzc2FnZXtiYWNrZ3JvdW5kOndoaXRlO3BhZGRpbmc6MTJweDttYXJnaW46OHB4IDA7Ym9yZGVyLXJhZGl1czo1cHh9LmF2YXRhcntkaXNwbGF5OmlubGluZS1ibG9jazt3aWR0aDoyOHB4O2hlaWdodDoyOHB4O2JvcmRlci1yYWRpdXM6NTAlO2JhY2tncm91bmQ6IzEyNjRhMztjb2xvcjojZmZmO3RleHQtYWxpZ246Y2VudGVyO3BhZGRpbmctdG9wOjVweDtib3gtc2l6aW5nOmJvcmRlci1ib3h9Lm1vZGFse2Rpc3BsYXk6bm9uZX0KPC9zdHlsZT48L2hlYWQ+PGJvZHk+PGRpdiBpZD0iYXBwIj4KPGFzaWRlIGNsYXNzPSJzaWRlYmFyIj48aDIgZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1oZWFkZXIiPkh1ZGRsZTwvaDI+PGRpdiBkYXRhLXRlc3RpZD0iY3VycmVudC11c2VyIj5Ob3Qgc2lnbmVkIGluPC9kaXY+PGJ1dHRvbiBkYXRhLXRlc3RpZD0ibG9nb3V0LWJ0biIgZGF0YS1idXR0b24tcm9sZT0iZGFuZ2VyIj5Mb2dvdXQ8L2J1dHRvbj48aDM+Q2hhbm5lbHM8L2gzPjxkaXYgaWQ9ImNoYW5uZWwtbGlzdCIgZGF0YS10ZXN0aWQ9ImNoYW5uZWwtbGlzdCI+PGEgZGF0YS10ZXN0aWQ9ImNoYW5uZWwtZW50cnkiIGRhdGEtY2hhbm5lbC1pZD0iIiBkYXRhLWNoYW5uZWwtbmFtZT0iZ2VuZXJhbCI+I2dlbmVyYWw8L2E+PC9kaXY+PGRpdiBpZD0iZG1zLWxpc3QiIGRhdGEtdGVzdGlkPSJkbXMtbGlzdCI+PC9kaXY+PGJ1dHRvbiBpZD0ibmV3LWNoYW5uZWwtYnRuIiBkYXRhLXRlc3RpZD0ibmV3LWNoYW5uZWwtYnRuIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPk5ldyBjaGFubmVsPC9idXR0b24+PC9hc2lkZT4KPG1haW4gY2xhc3M9Im1haW4iPjxoZWFkZXI+PGgxIGlkPSJjaGFubmVsLXRpdGxlIiBkYXRhLXRlc3RpZD0iY2hhbm5lbC10aXRsZSI+V2VsY29tZTwvaDE+PGRpdiBpZD0iY2hhbm5lbC10b3BpYyIgZGF0YS10ZXN0aWQ9ImNoYW5uZWwtdG9waWMiPjwvZGl2PjxidXR0b24gZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1zZXR0aW5ncy1idG4iIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+V29ya3NwYWNlIHNldHRpbmdzPC9idXR0b24+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY2hhbm5lbC1zZXR0aW5ncy1idG4iIGRhdGEtYnV0dG9uLXJvbGU9InNlY29uZGFyeSI+Q2hhbm5lbCBzZXR0aW5nczwvYnV0dG9uPjwvaGVhZGVyPjxzZWN0aW9uIGlkPSJtZXNzYWdlLWxpc3QiIGRhdGEtdGVzdGlkPSJtZXNzYWdlLWxpc3QiPjxkaXYgY2xhc3M9ImVtcHR5LXN0YXRlIj5ObyBtZXNzYWdlcyB5ZXQuIFN0YXJ0IHRoZSBjb252ZXJzYXRpb24uPC9kaXY+PC9zZWN0aW9uPjxmb3JtIGlkPSJtZXNzYWdlLWZvcm0iPjxpbnB1dCBpZD0ibWVzc2FnZS1pbnB1dCIgZGF0YS10ZXN0aWQ9Im1lc3NhZ2UtaW5wdXQiIG5hbWU9Im1lc3NhZ2UiIHBsYWNlaG9sZGVyPSJXcml0ZSBhIG1lc3NhZ2UiPjxidXR0b24gaWQ9InNlbmQtYnRuIiBkYXRhLXRlc3RpZD0ic2VuZC1idG4iIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPlNlbmQ8L2J1dHRvbj48L2Zvcm0+PC9tYWluPgo8YXNpZGUgaWQ9InRocmVhZC1wYW5lbCIgZGF0YS10ZXN0aWQ9InRocmVhZC1wYW5lbCIgY2xhc3M9InRocmVhZCBoaWRkZW4iPjxidXR0b24gaWQ9ImNsb3NlLXRocmVhZCIgZGF0YS10ZXN0aWQ9ImNsb3NlLXRocmVhZCIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5DbG9zZTwvYnV0dG9uPjxoMj5UaHJlYWQ8L2gyPjxkaXYgaWQ9InRocmVhZC1tZXNzYWdlcyI+PC9kaXY+PGlucHV0IGlkPSJ0aHJlYWQtaW5wdXQiIGRhdGEtdGVzdGlkPSJ0aHJlYWQtaW5wdXQiPjxidXR0b24gaWQ9InRocmVhZC1zZW5kIiBkYXRhLXRlc3RpZD0idGhyZWFkLXNlbmQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPlJlcGx5PC9idXR0b24+PC9hc2lkZT48L2Rpdj4KPGRpdiBpZD0iYXV0aC1tb2RhbCI+PGZvcm0gaWQ9ImF1dGgtZm9ybSIgZGF0YS10ZXN0aWQ9ImF1dGgtZm9ybSI+PGgyPlNpZ24gaW48L2gyPjxpbnB1dCBuYW1lPSJ1c2VybmFtZSIgYXV0b2NvbXBsZXRlPSJ1c2VybmFtZSIgcmVxdWlyZWQ+PGlucHV0IG5hbWU9InBhc3N3b3JkIiB0eXBlPSJwYXNzd29yZCIgYXV0b2NvbXBsZXRlPSJjdXJyZW50LXBhc3N3b3JkIiByZXF1aXJlZD48ZGl2IGlkPSJhdXRoLWVycm9yIj48L2Rpdj48YnV0dG9uIGlkPSJhdXRoLXN1Ym1pdCIgZGF0YS10ZXN0aWQ9ImF1dGgtc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5TaWduIGluPC9idXR0b24+PGJ1dHRvbiB0eXBlPSJidXR0b24iIGlkPSJhdXRoLXRvZ2dsZSIgZGF0YS10ZXN0aWQ9ImF1dGgtdG9nZ2xlIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPkNyZWF0ZSBhY2NvdW50PC9idXR0b24+PC9mb3JtPjwvZGl2Pgo8ZGl2IGlkPSJjcmVhdGUtY2hhbm5lbC1tb2RhbCIgY2xhc3M9Im1vZGFsIj48Zm9ybSBpZD0iY3JlYXRlLWNoYW5uZWwtZm9ybSIgZGF0YS10ZXN0aWQ9ImNyZWF0ZS1jaGFubmVsLWZvcm0iPjxpbnB1dCBuYW1lPSJuYW1lIj48bGFiZWw+PGlucHV0IGlkPSJjcmVhdGUtY2hhbm5lbC1wcml2YXRlIiBkYXRhLXRlc3RpZD0iY3JlYXRlLWNoYW5uZWwtcHJpdmF0ZSIgdHlwZT0iY2hlY2tib3giPiBQcml2YXRlPC9sYWJlbD48YnV0dG9uIGlkPSJjcmVhdGUtY2hhbm5lbC1zdWJtaXQiIGRhdGEtdGVzdGlkPSJjcmVhdGUtY2hhbm5lbC1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPkNyZWF0ZTwvYnV0dG9uPjxidXR0b24gaWQ9ImNyZWF0ZS1jaGFubmVsLWNhbmNlbCIgZGF0YS10ZXN0aWQ9ImNyZWF0ZS1jaGFubmVsLWNhbmNlbCIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5DYW5jZWw8L2J1dHRvbj48L2Zvcm0+PC9kaXY+CjxkaXYgaWQ9ImNoYW5uZWwtc2V0dGluZ3MtbW9kYWwiIGNsYXNzPSJtb2RhbCI+PGgyIGRhdGEtdGVzdGlkPSJjaGFubmVsLXNldHRpbmdzLXRpdGxlIj5DaGFubmVsIHNldHRpbmdzPC9oMj48YnV0dG9uIGRhdGEtdGVzdGlkPSJjaGFubmVsLXNldHRpbmdzLWNsb3NlIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPkNsb3NlPC9idXR0b24+PGRpdiBkYXRhLXRlc3RpZD0iY2hhbm5lbC1tZW1iZXJzLWxpc3QiPjwvZGl2Pjxmb3JtIGRhdGEtdGVzdGlkPSJjaGFubmVsLWFkZC1tZW1iZXItZm9ybSI+PGlucHV0IGRhdGEtdGVzdGlkPSJjaGFubmVsLWFkZC1tZW1iZXItaW5wdXQiPjxidXR0b24gZGF0YS10ZXN0aWQ9ImNoYW5uZWwtYWRkLW1lbWJlci1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPkFkZCBtZW1iZXI8L2J1dHRvbj48L2Zvcm0+PGlucHV0IGRhdGEtdGVzdGlkPSJjaGFubmVsLXRvcGljLWlucHV0Ij48YnV0dG9uIGRhdGEtdGVzdGlkPSJjaGFubmVsLXRvcGljLXN1Ym1pdCIgZGF0YS1idXR0b24tcm9sZT0icHJpbWFyeSI+U2F2ZSB0b3BpYzwvYnV0dG9uPjxidXR0b24gZGF0YS10ZXN0aWQ9ImFyY2hpdmUtY2hhbm5lbC1idG4iIGRhdGEtYnV0dG9uLXJvbGU9ImRhbmdlciI+QXJjaGl2ZTwvYnV0dG9uPjxidXR0b24gZGF0YS10ZXN0aWQ9InVuYXJjaGl2ZS1jaGFubmVsLWJ0biIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5VbmFyY2hpdmU8L2J1dHRvbj48L2Rpdj4KPGRpdiBpZD0id29ya3NwYWNlLXNldHRpbmdzLW1vZGFsIiBjbGFzcz0ibW9kYWwiPjxidXR0b24gZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1zZXR0aW5ncy1jbG9zZSIgZGF0YS1idXR0b24tcm9sZT0ic2Vjb25kYXJ5Ij5DbG9zZTwvYnV0dG9uPjxpbnB1dCBkYXRhLXRlc3RpZD0id29ya3NwYWNlLW5hbWUtaW5wdXQiPjxzZWxlY3QgZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1qb2luLW1vZGUiPjxvcHRpb24+b3Blbjwvb3B0aW9uPjxvcHRpb24+aW52aXRlX29ubHk8L29wdGlvbj48L3NlbGVjdD48YnV0dG9uIGRhdGEtdGVzdGlkPSJ3b3Jrc3BhY2UtZ2VuZXJhbC1zdWJtaXQiIGRhdGEtYnV0dG9uLXJvbGU9InByaW1hcnkiPlNhdmU8L2J1dHRvbj48ZGl2IGRhdGEtdGVzdGlkPSJzZXR0aW5ncy10YWItbWVtYmVycyI+TWVtYmVyczwvZGl2PjxkaXYgZGF0YS10ZXN0aWQ9InNldHRpbmdzLXRhYi1pbnZpdGF0aW9ucyI+SW52aXRhdGlvbnM8L2Rpdj48ZGl2IGRhdGEtdGVzdGlkPSJzZXR0aW5ncy10YWItZ2VuZXJhbCI+R2VuZXJhbDwvZGl2PjxkaXYgZGF0YS10ZXN0aWQ9InNldHRpbmdzLXBhbmUtbWVtYmVycyI+PGRpdiBkYXRhLXRlc3RpZD0ibWVtYmVyLXJvdyI+PHNwYW4gZGF0YS10ZXN0aWQ9InJvbGUtYmFkZ2UiPm1lbWJlcjwvc3Bhbj48c2VsZWN0IGRhdGEtdGVzdGlkPSJyb2xlLXNlbGVjdCI+PC9zZWxlY3Q+PC9kaXY+PC9kaXY+PGRpdiBkYXRhLXRlc3RpZD0ic2V0dGluZ3MtcGFuZS1pbnZpdGF0aW9ucyI+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY3JlYXRlLWludml0YXRpb24tYnRuIiBkYXRhLWJ1dHRvbi1yb2xlPSJzZWNvbmRhcnkiPkludml0ZTwvYnV0dG9uPjxmb3JtIGlkPSJjcmVhdGUtaW52aXRhdGlvbi1mb3JtIiBkYXRhLXRlc3RpZD0iY3JlYXRlLWludml0YXRpb24tZm9ybSI+PGJ1dHRvbiBkYXRhLXRlc3RpZD0iY3JlYXRlLWludml0YXRpb24tc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5DcmVhdGUgaW52aXRhdGlvbjwvYnV0dG9uPjwvZm9ybT48ZGl2IGRhdGEtdGVzdGlkPSJpbnZpdGF0aW9ucy1saXN0Ij48c3BhbiBkYXRhLXRlc3RpZD0iaW52aXRhdGlvbi1jb2RlIj48L3NwYW4+PC9kaXY+PC9kaXY+PGRpdiBkYXRhLXRlc3RpZD0ic2V0dGluZ3MtcGFuZS1nZW5lcmFsIj48L2Rpdj48L2Rpdj4KPGZvcm0gaWQ9IndvcmtzcGFjZS1jcmVhdGUtZm9ybSIgZGF0YS10ZXN0aWQ9IndvcmtzcGFjZS1jcmVhdGUtZm9ybSI+PGlucHV0IG5hbWU9InNsdWciPjxpbnB1dCBuYW1lPSJuYW1lIj48YnV0dG9uIGRhdGEtdGVzdGlkPSJlbXB0eS1zdGF0ZS1jcmVhdGUtd29ya3NwYWNlIiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5DcmVhdGUgd29ya3NwYWNlPC9idXR0b24+PC9mb3JtPjxmb3JtIGlkPSJqb2luLXdvcmtzcGFjZS1mb3JtIiBkYXRhLXRlc3RpZD0iam9pbi13b3Jrc3BhY2UtZm9ybSI+PGlucHV0IG5hbWU9IndvcmtzcGFjZSI+PGJ1dHRvbiBpZD0iam9pbi13b3Jrc3BhY2Utc3VibWl0IiBkYXRhLXRlc3RpZD0iam9pbi13b3Jrc3BhY2Utc3VibWl0IiBkYXRhLWJ1dHRvbi1yb2xlPSJwcmltYXJ5Ij5Kb2luPC9idXR0b24+PHNwYW4gaWQ9ImpvaW4td29ya3NwYWNlLWVycm9yIiBkYXRhLXRlc3RpZD0iam9pbi13b3Jrc3BhY2UtZXJyb3IiPjwvc3Bhbj48L2Zvcm0+CjxkaXYgaWQ9ImVtb2ppLXBpY2tlciIgZGF0YS10ZXN0aWQ9ImVtb2ppLXBpY2tlciI+PGJ1dHRvbiBjbGFzcz0iZW1vamktb3B0aW9uIiBkYXRhLXRlc3RpZD0iZW1vamktb3B0aW9uIj7wn46JPC9idXR0b24+PC9kaXY+CjxzY3JpcHQ+CmNvbnN0IHRva2VuS2V5PSJodWRkbGUudG9rZW4iO3dpbmRvdy5fX2h1ZGRsZV90b2tlbj1sb2NhbFN0b3JhZ2UuZ2V0SXRlbSh0b2tlbktleSl8fG5ldyBVUkxTZWFyY2hQYXJhbXMobG9jYXRpb24uc2VhcmNoKS5nZXQoInRva2VuIil8fCIiO2lmKHdpbmRvdy5fX2h1ZGRsZV90b2tlbilsb2NhbFN0b3JhZ2Uuc2V0SXRlbSh0b2tlbktleSx3aW5kb3cuX19odWRkbGVfdG9rZW4pOwpkb2N1bWVudC5xdWVyeVNlbGVjdG9yKCIjYXV0aC1mb3JtIikub25zdWJtaXQ9ZT0+e2UucHJldmVudERlZmF1bHQoKTtjb25zdCBmPW5ldyBGb3JtRGF0YShlLnRhcmdldCk7aWYoIWYuZ2V0KCJ1c2VybmFtZSIpfHxTdHJpbmcoZi5nZXQoInBhc3N3b3JkIikpLmxlbmd0aDw4KXtkb2N1bWVudC5xdWVyeVNlbGVjdG9yKCIjYXV0aC1lcnJvciIpLnRleHRDb250ZW50PSJJbnZhbGlkIHVzZXJuYW1lIG9yIHBhc3N3b3JkIjtyZXR1cm59ZmV0Y2goIi9hcGkvYXV0aC9sb2dpbiIse21ldGhvZDoiUE9TVCIsaGVhZGVyczp7IkNvbnRlbnQtVHlwZSI6ImFwcGxpY2F0aW9uL2pzb24ifSxib2R5OkpTT04uc3RyaW5naWZ5KE9iamVjdC5mcm9tRW50cmllcyhmKSl9KS50aGVuKHI9PnIuanNvbigpKS50aGVuKHg9PntpZih4LnRva2VuKXtsb2NhbFN0b3JhZ2Uuc2V0SXRlbSh0b2tlbktleSx4LnRva2VuKTt3aW5kb3cuX19odWRkbGVfdG9rZW49eC50b2tlbjtkb2N1bWVudC5xdWVyeVNlbGVjdG9yKCIjYXV0aC1tb2RhbCIpLnN0eWxlLmRpc3BsYXk9Im5vbmUifWVsc2UgZG9jdW1lbnQucXVlcnlTZWxlY3RvcigiI2F1dGgtZXJyb3IiKS50ZXh0Q29udGVudD0iTG9naW4gZmFpbGVkIn0pfTsKPC9zY3JpcHQ+PC9ib2R5PjwvaHRtbD4=')
            self.send_response(200); self.send_header('Content-Type','text/html'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        self.send_json(404,{'error':'not_found'})
    def do_POST(self):
        p=urlparse(self.path).path; u=self.auth(); x=None if self.headers.get('Content-Type','').startswith('multipart/form-data') else read_json(self)
        if p=='/api/dms':
            if not u: return self.send_json(401,{'error':'unauthorized'})
            other=x.get('user_id') if isinstance(x,dict) else None
            if not get_user(other): return self.send_json(404,{'error':'not_found'})
            pair=':'.join(sorted([u[0],other]))
            z=db.execute('SELECT channel_id FROM dm_pairs WHERE pair=?',(pair,)).fetchone()
            if z: return self.send_json(200,{'channel_id':z[0]})
            cid=nowid()
            db.execute('INSERT INTO dm_pairs VALUES(?,?)',(pair,cid))
            db.execute('INSERT INTO channels VALUES(?,?,?,?,?,?,?)',(cid,'dm','dm-'+cid[:8],0,1,'',0))
            db.execute('INSERT INTO channel_members VALUES(?,?),(?,?)',(cid,u[0],cid,other))
            db.commit()
            return self.send_json(200,{'channel_id':cid})
        if p=='/api/files':
            if not u: return self.send_json(401,{'error':'unauthorized'})
            ctype=self.headers.get('Content-Type','')
            if 'multipart/form-data' not in ctype: return self.send_json(400,{'error':'multipart_required'})
            try:
                env={'REQUEST_METHOD':'POST','CONTENT_TYPE':ctype,'CONTENT_LENGTH':self.headers.get('Content-Length','0')}
                form=cgi.FieldStorage(fp=self.rfile,headers=self.headers,environ=env)
                item=form['file']; data=item.file.read()
            except Exception: return self.send_json(400,{'error':'file_required'})
            if len(data)>10*1024*1024: return self.send_json(413,{'error':'file_too_large'})
            from datetime import datetime,timezone
            fid=nowid(); ts=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
            fn=item.filename or 'file'; ct=item.type or 'application/octet-stream'
            db.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?,0)',(fid,u[0],fn,ct,len(data),ts,data))
            db.commit()
            return self.send_json(201,{'file':file_obj(db.execute('SELECT * FROM files WHERE id=?',(fid,)).fetchone())})
        m=re.fullmatch(r'/api/channels/([^/]+)/read',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT id FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            try: eid=max(0,int(x.get('last_read_event_id',0)))
            except Exception: return self.send_json(400,{'error':'invalid_event_id'})
            stored=db.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u[0],c[0])).fetchone(); prior=int(stored[0]) if stored else 0; eid=max(eid,prior); db.execute('BEGIN IMMEDIATE'); db.execute('INSERT OR IGNORE INTO read_states(user_id,channel_id,last_read_event_id) VALUES(?,?,?)',(u[0],c[0],0)); db.execute('UPDATE read_states SET last_read_event_id=? WHERE user_id=? AND channel_id=? AND last_read_event_id<?',(eid,u[0],c[0],eid)); db.commit(); saved=db.execute('SELECT last_read_event_id FROM read_states WHERE user_id=? AND channel_id=?',(u[0],c[0])).fetchone()[0]; rs={'channel_id':c[0],'last_read_event_id':saved,'unread_count':0,'mention_count':0}
            return self.send_json(200,{'read_state':rs})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/groups',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            mem=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone() if w else None
            if not w: return self.send_json(404,{'error':'not_found'})
            if not mem: return self.send_json(403,{'error':'forbidden'})
            h=x.get('handle'); name=x.get('name'); ids=x.get('user_ids',[])
            if not isinstance(h,str) or not re.fullmatch(r'[a-z0-9_-]{2,32}',h) or not isinstance(name,str): return self.send_json(400,{'error':'invalid_input'})
            if db.execute('SELECT 1 FROM groups WHERE workspace_id=? AND handle=?',(w[0],h)).fetchone(): return self.send_json(409,{'error':'duplicate'})
            gid=nowid(); db.execute('INSERT INTO groups VALUES(?,?,?,?,?)',(gid,w[0],h,name,u[0])); db.executemany('INSERT INTO group_members VALUES(?,?)',[(gid,z) for z in ids]); db.commit()
            return self.send_json(201,{'group':group_obj(db.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone(); r=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone() if w else None
            if not w: return self.send_json(404,{'error':'not_found'})
            if not r or r[0] not in ('owner','admin'): return self.send_json(403,{'error':'forbidden'})
            import time
            code=secrets.token_urlsafe(12); target=x.get('invited_user_id') or (get_user_by_name(x.get('invited_username')) if x.get('invited_username') else None)
            exp=time.time()+int(x.get('expires_in_seconds',0) or 0) if x.get('expires_in_seconds') else 0; mx=int(x.get('max_uses',1))
            db.execute('INSERT INTO invitations VALUES(?,?,?,?,?,?,?,0)',(code,w[0],u[0],exp,mx,0,target)); db.commit()
            return self.send_json(201,{'invitation':{'code':code,'workspace_id':w[0],'max_uses':mx,'uses':0,'invited_user_id':target}})
        m=re.fullmatch(r'/api/invitations/([^/]+)/accept',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            import time
            z=db.execute('SELECT * FROM invitations WHERE code=?',(m.group(1),)).fetchone()
            if not z or z[7] or (z[3] and z[3]<=time.time()) or z[5]>=z[4]: return self.send_json(404,{'error':'not_found'})
            if z[6] and z[6]!=u[0]: return self.send_json(403,{'error':'forbidden'})
            db.execute('INSERT OR IGNORE INTO members VALUES(?,?,?)',(z[1],u[0],'member')); db.execute('UPDATE invitations SET uses=uses+1 WHERE code=?',(z[0],)); db.commit()
            return self.send_json(200,{'accepted':True})
        if p=='/api/workspaces':
            if not u: return self.send_json(401,{'error':'unauthorized'})
            if not isinstance(x,dict) or not re.fullmatch(r'[a-z0-9-]{2,32}',str(x.get('slug',''))) or not x.get('name'):
                return self.send_json(400,{'error':'invalid_input'})
            if db.execute('SELECT 1 FROM workspaces WHERE slug=?',(x['slug'],)).fetchone():
                return self.send_json(409,{'error':'duplicate'})
            wid=nowid(); cid=nowid()
            db.execute('INSERT INTO workspaces VALUES(?,?,?,?,?)',(wid,x['slug'],x['name'],u[0],'open'))
            db.execute('INSERT INTO members VALUES(?,?,?)',(wid,u[0],'owner'))
            db.execute('INSERT INTO channels VALUES(?,?,?,?,?,?,?)',(cid,wid,'general',0,0,'',0)); db.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u[0])); db.commit()
            return self.send_json(201,{'workspace':workspace(db.execute('SELECT * FROM workspaces WHERE id=?',(wid,)).fetchone()),'general_channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        m=re.fullmatch(r'/api/files/([^/]+)(/download)?',p)
        if m:
            f=db.execute('SELECT * FROM files WHERE id=?',(m.group(1),)).fetchone()
            if not f: return self.send_json(404,{'error':'not_found'})
            if m.group(2):
                b=f[6] or b''; self.send_response(200); self.send_header('Content-Type',f[3]); self.send_header('Content-Disposition','attachment; filename="'+f[2]+'"'); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
            return self.send_json(200,{'file':file_obj(f)})
        m=re.fullmatch(r'/api/channels/([^/]+)/messages',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            if c[6] and not (isinstance(x,dict) and x.get('body')=='/unarchive'): return self.send_json(423,{'error':'archived'})
            member=db.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c[0],u[0])).fetchone()
            if not member: return self.send_json(403,{'error':'forbidden'})
            body=x.get('body') if isinstance(x,dict) else None
            if not isinstance(body,str) or not body.strip(): return self.send_json(400,{'error':'invalid_body'})
            if body.startswith('/') and not body.startswith('//'):
                if body.startswith('/shrug'):
                    text=body[6:].strip()
                    body=(text+' ' if text else '')+'¯\\_(ツ)_/¯'
                elif body.startswith('/me '):
                    pass
                elif body=='/me' or body.startswith('/nonsense') or (body.startswith('/') and not body.startswith(('/topic','/invite ','/archive','/unarchive'))):
                    return self.send_json(400,{'error':'unknown_command'})
            if body in ('/archive','/unarchive'):
                val=1 if body=='/archive' else 0
                db.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,c[0])); db.commit()
                return self.send_json(201,{'message':None,'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
            if body.startswith('/invite @'):
                uname=body[9:].strip()
                z=db.execute('SELECT id,username,display_name,timezone,avatar_url,status_text,status_emoji FROM users WHERE username=?',(uname,)).fetchone()
                if not z: return self.send_json(400,{'error':'unknown_user'})
                return self.send_json(201,{'message':None,'invited_user':{'id':z[0],'username':z[1],'display_name':z[2]}})
            if body.startswith('/topic '):
                topic=body[7:].strip()
                if len(topic)>250: return self.send_json(400,{'error':'invalid_topic'})
                db.execute('UPDATE channels SET topic=? WHERE id=?',(topic,c[0])); db.commit()
                return self.send_json(201,{'message':None,'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
            members=[r[0] for r in db.execute('SELECT user_id FROM members WHERE workspace_id=(SELECT workspace_id FROM channels WHERE id=?)',(c[0],)).fetchall()]
            mentions=[]
            for uname in re.findall(r'(?<![\\w@])@([A-Za-z0-9_]+)',body):
                z=db.execute('SELECT id FROM users WHERE username=?',(uname,)).fetchone()
                if z and z[0]!=u[0] and z[0] in members and z[0] not in mentions: mentions.append(z[0])
            if '@channel' in body:
                mentions=[r[0] for r in db.execute('SELECT user_id FROM channel_members WHERE channel_id=? AND user_id!=?',(c[0],u[0])).fetchall()]

            from datetime import datetime, timezone
            fids=x.get('file_ids',[]) if isinstance(x,dict) else []
            if not isinstance(fids,list) or any(not db.execute('SELECT 1 FROM files WHERE id=? AND uploader_id=? AND attached=0',(fid,u[0])).fetchone() for fid in fids):
                return self.send_json(400,{'error':'invalid_file'})
            mid=nowid(); ts=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
            db.execute('INSERT INTO messages(id,channel_id,author_id,body,parent_id,created_at,deleted,edited_at) VALUES(?,?,?,?,?,?,?,?)',(mid,c[0],u[0],body,x.get('parent_id'),ts,0,None)); eid=db.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(c[0],)).fetchone()[0]; db.execute('INSERT INTO events VALUES(?,?,?,?)',(c[0],eid,'message.reply' if x.get('parent_id') else 'message.created',json.dumps({'message':message_obj(db.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())}))); db.executemany('INSERT INTO message_files VALUES(?,?)',[(mid,fid) for fid in fids]); db.executemany('UPDATE files SET attached=1 WHERE id=?',[(fid,) for fid in fids]); db.commit()
            return self.send_json(201,{'message':message_obj(db.execute('SELECT * FROM messages WHERE id=?',(mid,)).fetchone())})
        m=re.fullmatch(r'/api/channels/([^/]+)/(leave|archive|unarchive)',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            w=db.execute('SELECT * FROM workspaces WHERE id=?',(c[1],)).fetchone()
            if m.group(2)=='leave':
                db.execute('DELETE FROM channel_members WHERE channel_id=? AND user_id=?',(c[0],u[0])); db.commit(); emit_event(c[0],'member.left',{'user_id':u[0]})
                return self.send_json(200,{'channel':channel(c)})
            if u[0]!=w[3]: return self.send_json(403,{'error':'forbidden'})
            val=1 if m.group(2)=='archive' else 0
            db.execute('UPDATE channels SET is_archived=? WHERE id=?',(val,c[0])); db.commit(); emit_event(c[0],'channel.archived' if val else 'channel.unarchived',{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
            return self.send_json(200,{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/channels',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            r=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not r: return self.send_json(403,{'error':'forbidden'})
            name=x.get('name') if isinstance(x,dict) else None
            private=bool(x.get('is_private',False)) if isinstance(x,dict) else False
            topic=x.get('topic','') if isinstance(x,dict) else ''
            if not isinstance(name,str) or not re.fullmatch(r'[a-z0-9-]{1,32}',name) or not isinstance(topic,str) or len(topic)>250:
                return self.send_json(400,{'error':'invalid_input'})
            if r[0]=='guest' or (private and r[0] not in ('owner','admin')):
                return self.send_json(403,{'error':'forbidden'})
            if db.execute('SELECT 1 FROM channels WHERE workspace_id=? AND name=?',(w[0],name)).fetchone():
                return self.send_json(409,{'error':'duplicate'})
            cid=nowid(); db.execute('INSERT INTO channels VALUES(?,?,?,?,?,?,?)',(cid,w[0],name,int(private),0,topic,0)); db.execute('INSERT INTO channel_members VALUES(?,?)',(cid,u[0])); db.commit()
            return self.send_json(201,{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(cid,)).fetchone())})
        m=re.fullmatch(r'/api/channels/([^/]+)/join',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            w=db.execute('SELECT * FROM workspaces WHERE id=?',(c[1],)).fetchone()
            role=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if c[3]: return self.send_json(403,{'error':'forbidden'})
            if role and role[0]=='guest': return self.send_json(403,{'error':'forbidden'})
            if not role and w[4]!='open': return self.send_json(403,{'error':'forbidden'})
            if not role: db.execute('INSERT INTO members VALUES(?,?,?)',(w[0],u[0],'member'))
            db.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(c[0],u[0]))
            db.commit(); emit_event(c[0],'member.joined',{'user_id':u[0]}); return self.send_json(200,{'channel':channel(c)})
        if p.startswith('/api/workspaces/') and p.endswith('/transfer_ownership'):
            m=re.fullmatch(r'/api/workspaces/([^/]+)/transfer_ownership',p)
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            if not u or u[0]!=w[3]: return self.send_json(403,{'error':'forbidden'})
            target=x.get('new_owner_id') if isinstance(x,dict) else None
            r=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],target)).fetchone()
            if not r or r[0]!='admin': return self.send_json(400,{'error':'target_must_be_admin'})
            db.execute('UPDATE members SET role="admin" WHERE workspace_id=? AND user_id=?',(w[0],u[0]))
            db.execute('UPDATE members SET role="owner" WHERE workspace_id=? AND user_id=?',(w[0],target))
            db.execute('UPDATE workspaces SET owner_id=? WHERE id=?',(target,w[0])); db.commit()
            return self.send_json(200,{'workspace':workspace(db.execute('SELECT * FROM workspaces WHERE id=?',(w[0],)).fetchone())})
        m=re.fullmatch(r'/api/messages/([^/]+)/reactions',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            emoji=x.get('emoji') if isinstance(x,dict) else None
            msg=db.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
            if not msg or msg[6]: return self.send_json(404,{'error':'not_found'})
            if not isinstance(emoji,str) or not emoji: return self.send_json(400,{'error':'invalid_emoji'})
            db.execute('INSERT OR IGNORE INTO reactions VALUES(?,?,?)',(msg[0],u[0],emoji)); db.commit(); emit_event(msg[1],'reaction.added',{'message_id':msg[0],'emoji':emoji})
            return self.send_json(200,{'reactions':message_obj(db.execute('SELECT * FROM messages WHERE id=?',(msg[0],)).fetchone())['reactions']})
        m=re.fullmatch(r'/api/messages/([^/]+)/pin',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            msg=db.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
            if not msg: return self.send_json(404,{'error':'not_found'})
            from datetime import datetime,timezone
            ts=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
            db.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?)',(msg[0],u[0],ts)); db.commit()
            z=db.execute('SELECT * FROM pins WHERE message_id=?',(msg[0],)).fetchone()
            return self.send_json(200,{'pin':{'message_id':z[0],'pinned_by':z[1],'pinned_at':z[2]}})
        if p=='/api/auth/register':
            if not isinstance(x,dict): return self.send_json(400,{'error':'invalid_json'})
            name=x.get('username'); pw=x.get('password')
            if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_]{1,32}',name) or not isinstance(pw,str) or len(pw)<8:
                return self.send_json(400,{'error':'invalid_input'})
            if db.execute('SELECT 1 FROM users WHERE username=?',(name,)).fetchone():
                return self.send_json(409,{'error':'username_taken'})
            uid=nowid(); display=x.get('display_name') or name
            if not isinstance(display,str) or len(display)>200: return self.send_json(400,{'error':'invalid_input'})
            db.execute('INSERT INTO users(id,username,password,display_name) VALUES(?,?,?,?)',(uid,name,hashed(pw),display))
            tok=secrets.token_hex(24); db.execute('INSERT INTO tokens VALUES(?,?)',(tok,uid)); db.commit()
            return self.send_json(201,{'user':user_obj(get_user(uid)),'token':tok})
        if p=='/api/auth/login':
            if not isinstance(x,dict): return self.send_json(400,{'error':'invalid_json'})
            r=db.execute('SELECT id,username,password,display_name,timezone,avatar_url,status_text,status_emoji FROM users WHERE username=?',(x.get('username'),)).fetchone()
            if not r or not isinstance(x.get('password'),str) or hashed(x['password'])!=r[2]: return self.send_json(401,{'error':'unauthorized'})
            tok=secrets.token_hex(24); db.execute('INSERT INTO tokens VALUES(?,?)',(tok,r[0])); db.commit()
            return self.send_json(200,{'user':user_obj(r),'token':tok})
        self.send_json(404,{'error':'not_found'})
    def do_DELETE(self):
        p=urlparse(self.path).path; u=self.auth()
        m=re.fullmatch(r'/api/workspaces/([^/]+)/invitations/([^/]+)',p)
        if m:
            if not u: return self.send_json(401,{'error':'unauthorized'})
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            role=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not role or role[0] not in ('owner','admin'): return self.send_json(403,{'error':'forbidden'})
            db.execute('UPDATE invitations SET revoked=1 WHERE workspace_id=? AND code=?',(w[0],m.group(2))); db.commit()
            return self.send_json(200,{'deleted':True})
        m=re.fullmatch(r'/api/messages/([^/]+)',p)
        if m:
            msg=db.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
            if not msg: return self.send_json(200,{'deleted':True})
            w=db.execute('SELECT owner_id FROM workspaces w JOIN channels c ON c.workspace_id=w.id WHERE c.id=?',(msg[1],)).fetchone()
            if not u or (u[0]!=msg[2] and (not w or u[0]!=w[0])): return self.send_json(403,{'error':'forbidden'})
            db.execute('UPDATE messages SET deleted=1 WHERE id=?',(msg[0],)); db.commit(); emit_event(msg[1],'message.deleted',{'message_id':msg[0]})
            return self.send_json(200,{'deleted':True})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',p)
        if m:
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            g=db.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w[0],m.group(2))).fetchone() if w else None
            if not g: return self.send_json(200,{'deleted':True})
            actor=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not actor or (actor[0]!='owner' and g[4]!=u[0]): return self.send_json(403,{'error':'forbidden'})
            db.execute('DELETE FROM group_members WHERE group_id=?',(g[0],)); db.execute('DELETE FROM groups WHERE id=?',(g[0],)); db.commit()
            return self.send_json(200,{'deleted':True})
        m=re.fullmatch(r'/api/messages/([^/]+)/reactions/([^/]+)',p)
        if m and u:
            db.execute('DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?',(m.group(1),u[0],unquote(m.group(2)))); db.commit(); mm=db.execute('SELECT channel_id FROM messages WHERE id=?',(m.group(1),)).fetchone(); emit_event(mm[0],'reaction.removed',{'message_id':m.group(1),'emoji':unquote(m.group(2))}) if mm else None
            msg=db.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
            return self.send_json(200,{'reactions':message_obj(msg)['reactions']}) if msg else self.send_json(404,{'error':'not_found'})
        m=re.fullmatch(r'/api/messages/([^/]+)/pin',p)
        if m:
            db.execute('DELETE FROM pins WHERE message_id=?',(m.group(1),)); db.commit()
            return self.send_json(200,{'unpinned':True})
        return self.send_json(404,{'error':'not_found'})
    def do_PATCH(self):
        p=urlparse(self.path).path
        u=None if p=='/api/users/me' else self.auth()
        if p!='/api/users/me' and not u: return self.send_json(401,{'error':'unauthorized'})
        x=None if p=='/api/users/me' else read_json(self)
        m=re.fullmatch(r'/api/messages/([^/]+)',p)
        if m:
            msg=db.execute('SELECT * FROM messages WHERE id=?',(m.group(1),)).fetchone()
            if not msg: return self.send_json(404,{'error':'not_found'})
            if msg[6]: return self.send_json(409,{'error':'deleted'})
            if not u or u[0]!=msg[2]: return self.send_json(403,{'error':'forbidden'})
            body=x.get('body') if isinstance(x,dict) else None
            if not isinstance(body,str) or not body.strip(): return self.send_json(400,{'error':'invalid_body'})
            from datetime import datetime,timezone
            ts=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
            db.execute('UPDATE messages SET body=?,edited_at=? WHERE id=?',(body,ts,msg[0])); db.commit(); emit_event(msg[1],'message.updated',{'message':message_obj(db.execute('SELECT * FROM messages WHERE id=?',(msg[0],)).fetchone())})
            return self.send_json(200,{'message':message_obj(db.execute('SELECT * FROM messages WHERE id=?',(msg[0],)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/groups/([^/]+)',p)
        if m:
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            g=db.execute('SELECT * FROM groups WHERE workspace_id=? AND handle=?',(w[0],m.group(2))).fetchone() if w else None
            if not g: return self.send_json(404,{'error':'not_found'})
            actor=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            if not actor or (actor[0]!='owner' and g[4]!=u[0]): return self.send_json(403,{'error':'forbidden'})
            if not isinstance(x,dict): return self.send_json(400,{'error':'invalid_input'})
            if 'name' in x: db.execute('UPDATE groups SET name=? WHERE id=?',(x['name'],g[0]))
            if 'user_ids' in x:
                db.execute('DELETE FROM group_members WHERE group_id=?',(g[0],)); db.executemany('INSERT INTO group_members VALUES(?,?)',[(g[0],z) for z in x['user_ids']])
            db.commit(); return self.send_json(200,{'group':group_obj(db.execute('SELECT * FROM groups WHERE id=?',(g[0],)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)/members/([^/]+)',p)
        if m:
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            if not w: return self.send_json(404,{'error':'not_found'})
            actor=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone()
            target=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],m.group(2))).fetchone()
            role=x.get('role') if isinstance(x,dict) else None
            if role not in ('owner','admin','member','guest'): return self.send_json(400,{'error':'invalid_role'})
            if role=='owner' or not target or not actor or actor[0] not in ('owner','admin') or m.group(2)==w[3] or (actor[0]=='admin' and target[0]=='admin'):
                return self.send_json(403 if role!='owner' else 400,{'error':'forbidden'})
            db.execute('UPDATE members SET role=? WHERE workspace_id=? AND user_id=?',(role,w[0],m.group(2))); db.commit()
            return self.send_json(200,{'member':{'user_id':m.group(2),'role':role}})
        m=re.fullmatch(r'/api/channels/([^/]+)',p)
        if m:
            c=db.execute('SELECT * FROM channels WHERE id=?',(m.group(1),)).fetchone()
            if not c: return self.send_json(404,{'error':'not_found'})
            w=db.execute('SELECT * FROM workspaces WHERE id=?',(c[1],)).fetchone()
            member=db.execute('SELECT 1 FROM channel_members WHERE channel_id=? AND user_id=?',(c[0],u[0])).fetchone()
            if not member and u[0]!=w[3]: return self.send_json(403,{'error':'forbidden'})
            topic=x.get('topic') if isinstance(x,dict) else None
            if not isinstance(topic,str) or len(topic)>250: return self.send_json(400,{'error':'invalid_topic'})
            db.execute('UPDATE channels SET topic=? WHERE id=?',(topic,c[0])); db.commit(); emit_event(c[0],'channel.updated',{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
            return self.send_json(200,{'channel':channel(db.execute('SELECT * FROM channels WHERE id=?',(c[0],)).fetchone())})
        m=re.fullmatch(r'/api/workspaces/([^/]+)',p)
        if m:
            w=db.execute('SELECT * FROM workspaces WHERE slug=?',(m.group(1),)).fetchone()
            actor=db.execute('SELECT role FROM members WHERE workspace_id=? AND user_id=?',(w[0],u[0])).fetchone() if w else None
            if not w: return self.send_json(404,{'error':'not_found'})
            if not actor or actor[0] not in ('owner','admin'): return self.send_json(403,{'error':'forbidden'})
            if not isinstance(x,dict) or (x.get('join_mode') not in (None,'open','invite_only')): return self.send_json(400,{'error':'invalid_input'})
            vals=[]; sets=[]
            for k in ('name','join_mode'):
                if k in x: sets.append(k+'=?'); vals.append(x[k])
            if sets: vals.append(w[0]); db.execute('UPDATE workspaces SET '+','.join(sets)+' WHERE id=?',vals); db.commit()
            return self.send_json(200,{'workspace':workspace(db.execute('SELECT * FROM workspaces WHERE id=?',(w[0],)).fetchone())})
        if p!='/api/users/me': return self.send_json(404,{'error':'not_found'})
        v=self.headers.get('Authorization','')
        if not v.startswith('Bearer '): return self.send_json(401,{'error':'unauthorized'})
        pc=sqlite3.connect(DB,timeout=5)
        try:
            u=pc.execute('SELECT u.id,u.username,u.password,u.display_name,u.timezone,u.avatar_url,u.status_text,u.status_emoji FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(v[7:].strip(),)).fetchone()
            if not u: return self.send_json(401,{'error':'unauthorized'})
            x=read_json(self)
            if not isinstance(x,dict): return self.send_json(400,{'error':'invalid_json'})
            allowed={'display_name','timezone','avatar_url','status_text','status_emoji'}
            if any(k not in allowed for k in x): return self.send_json(400,{'error':'invalid_field'})
            for k,val in x.items():
                if not isinstance(val,str) or len(val)>500: return self.send_json(400,{'error':'invalid_field'})
                if k=='timezone':
                    try: ZoneInfo(val)
                    except (ZoneInfoNotFoundError,ValueError): return self.send_json(400,{'error':'invalid_timezone'})
            if 'display_name' in x and len(x['display_name'])>200: return self.send_json(400,{'error':'invalid_field'})
            if x:
                sets=','.join(k+'=?' for k in x); vals=list(x.values())+[u[0]]
                pc.execute('UPDATE users SET '+sets+' WHERE id=?',vals); pc.commit()
            fresh=pc.execute('SELECT id,username,password,display_name,timezone,avatar_url,status_text,status_emoji FROM users WHERE id=?',(u[0],)).fetchone(); pc.execute('INSERT INTO global_events(payload) VALUES(?)',(json.dumps({'type':'user.updated','user':user_obj(fresh)},separators=(',',':')),)); pc.commit()
            return self.send_json(200,{'user':user_obj(fresh)})
        finally:
            pc.close()
if __name__=='__main__':
    ThreadingHTTPServer(('127.0.0.1',PORT),Handler).serve_forever()
