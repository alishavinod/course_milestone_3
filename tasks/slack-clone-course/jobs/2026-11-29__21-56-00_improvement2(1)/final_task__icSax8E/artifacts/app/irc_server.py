import json, re, secrets, socket, sqlite3, threading, time
from datetime import datetime, timezone
DB='/app/data/huddle.sqlite3'
clients=[]; nicks=set(); lock=threading.RLock()
def db():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
def send(s,line):
    try: s.sendall((line+'\r\n').encode())
    except: pass
def user_for(tok):
    with db() as c: return c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(tok,)).fetchone()
def channel_for(name):
    if not name.startswith('#') or '/' not in name: return None
    slug,cn=name[1:].split('/',1)
    with db() as c: return c.execute('SELECT c.*,w.slug,w.name workspace_name FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(slug,cn)).fetchone()
def cname(ch): return '#%s/%s'%(ch['slug'],ch['name'])
def add_message(ch,u,body):
    ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
    with db() as c:
        cur=c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,parent_id,mentions) VALUES(?,?,?,?,?,?)',(ch['id'],u['id'],body,ts,None,''))
        eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?',(ch['id'],)).fetchone()['n']
        payload=json.dumps({'type':'message.created','event_id':eid,'channel_id':ch['id'],'message_id':cur.lastrowid,'body':body})
        c.execute('INSERT INTO events(channel_id,event_id,type,payload) VALUES(?,?,?,?)',(ch['id'],eid,'message.created',payload)); c.commit()
    return cur.lastrowid
def worker(s,addr):
    nick=None; user=None; registered=False; joined={}; event_heads={}; alive=[True]
    def bridge():
        while alive[0]:
            try:
                with db() as c:
                    for cid,ch in list(joined.items()):
                        last=event_heads.get(cid,0)
                        evs=c.execute('SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last)).fetchall()
                        for ev in evs:
                            payload=json.loads(ev['payload'])
                            if payload.get('type') in ('message.created','message.reply') and payload.get('body') is not None:
                                author=c.execute('SELECT username FROM users WHERE id=(SELECT author_id FROM messages WHERE id=?)',(payload.get('message_id'),)).fetchone()
                                if author:
                                    send(s,':%s!%s@host PRIVMSG %s :%s'%(author['username'],author['username'],cname(ch),payload['body']))
                            event_heads[cid]=ev['event_id']
            except Exception:
                pass
            time.sleep(.05)
    threading.Thread(target=bridge,daemon=True).start()
    send(s,':huddle NOTICE AUTH :PASS required')
    with lock: clients.append((s,lambda: joined))
    try:
        while True:
            raw=s.recv(8192)
            if not raw: break
            for line in raw.decode(errors='replace').splitlines():
                with db() as c:
                    for cid,ch in list(joined.items()):
                        last=event_heads.get(cid,0)
                        evs=c.execute("SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,last)).fetchall()
                        for ev in evs:
                            try:
                                payload=json.loads(ev['payload'])
                                if payload.get('type')=='message.created' and payload.get('body') is not None and user:
                                    author=c.execute('SELECT username FROM users WHERE id=(SELECT author_id FROM messages WHERE id=?)',(payload.get('message_id'),)).fetchone()
                                    if author:
                                        send(s,':%s!%s@host PRIVMSG %s :%s'%(author['username'],author['username'],cname(ch),payload['body']))
                            except Exception: pass
                            event_heads[cid]=ev['event_id']
                parts=line.split(' ',2); cmd=parts[0].upper()
                if cmd=='PASS':
                    tok=parts[1] if len(parts)>1 else ''
                    user=user_for(tok)
                    if not user: send(s,':huddle 464 * :Password incorrect')
                elif cmd=='NICK':
                    nn=parts[1] if len(parts)>1 else ''
                    with lock: collision=nn.lower() in nicks
                    if collision: send(s,':huddle 433 * %s :Nickname is already in use'%nn)
                    else:
                        nick=nn
                        with lock: nicks.add(nn.lower())
                elif cmd=='USER':
                    if user and nick and not registered:
                        registered=True
                        for n in range(1,6): send(s,':huddle %03d %s :huddle'%(n,nick))
                        send(s,':huddle 422 %s :MOTD File is missing'%nick)
                elif cmd=='PING': send(s,':huddle PONG '+(parts[1] if len(parts)>1 else 'huddle'))
                elif cmd=='PONG': pass
                elif cmd=='QUIT': return
                elif cmd=='JOIN':
                    target=parts[1] if len(parts)>1 else ''
                    ch=channel_for(target)
                    if not ch: send(s,':huddle 403 %s %s :No such channel'%(nick or '*',target)); continue
                    joined[ch['id']]=ch
                    prefix='%s!%s@localhost'%(nick,user['username'])
                    send(s,':%s JOIN %s'%(prefix,target))
                    with db() as c: rows=c.execute('SELECT u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(ch['id'],)).fetchall()
                    names=' '.join([nick]+[r['username'] for r in rows if r['username']!=nick])
                    send(s,':huddle 353 %s = %s :%s'%(nick,target,names)); send(s,':huddle 366 %s %s :End of NAMES list'%(nick,target))
                    send(s,':huddle 331 %s %s :No topic is set'%(nick,target))
                elif cmd=='NAMES':
                    ch=channel_for(parts[1] if len(parts)>1 else '')
                    if ch: send(s,':huddle 366 %s %s :End of NAMES list'%(nick,parts[1]))
                elif cmd=='PRIVMSG':
                    if len(parts)<3: continue
                    target=parts[1]; body=parts[2][1:] if parts[2].startswith(':') else parts[2]
                    ch=channel_for(target)
                    if not ch: send(s,':huddle 403 %s %s :No such channel'%(nick,target)); continue
                    add_message(ch,user,body)
                    prefix='%s!%s@localhost'%(nick,user['username'])
                    with lock:
                        for other,_ in clients:
                            if other is not s: send(other,':%s PRIVMSG %s :%s'%(prefix,target,body))
                elif cmd in ('WHO','LIST','TOPIC','MODE'): pass
                else: send(s,':huddle 421 %s %s :Unknown command'%(nick or '*',cmd))
    finally:
        alive[0]=False
        with lock:
            clients[:]=[x for x in clients if x[0] is not s]
            if nick: nicks.discard(nick.lower())
        try:s.close()
        except:pass
def main():
    q=socket.socket(); q.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); q.bind(('0.0.0.0',6667)); q.listen(100)
    while True:
        s,a=q.accept(); threading.Thread(target=worker,args=(s,a),daemon=True).start()
if __name__=='__main__': main()
