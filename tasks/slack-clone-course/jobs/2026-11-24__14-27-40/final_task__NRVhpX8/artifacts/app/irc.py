#!/usr/bin/env python3
import socket,threading,sqlite3,hashlib,secrets,time,os
from datetime import datetime,timezone
DB='/app/data/huddle.sqlite'
def now(): return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def db():
 c=sqlite3.connect(DB,check_same_thread=False); c.row_factory=sqlite3.Row; return c
def send(s,x):
 try:s.sendall((x+'\r\n').encode())
 except:pass
clients=[]; lock=threading.RLock()
def emit(ch, line, skip=None):
 with lock:
  for x in list(clients):
   if x is not skip and ch in x['channels']: send(x['sock'],line)
def worker(sock,addr):
 sock.settimeout(.5)
 x={'sock':sock,'channels':set(),'last':{},'nick':'guest','user':None,'token':None}
 with lock:clients.append(x)
 buf=''; registered=False
 try:
  while True:
   with lock:
    joined=list(x['channels'])
   c0=db()
   for chid in joined:
    last=x['last'].get(chid,0)
    for r in c0.execute('SELECT m.*,w.slug,c.name FROM messages m JOIN channels c ON c.id=m.channel_id JOIN workspaces w ON w.id=c.workspace_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id',(chid,last,)):
     author=c0.execute('SELECT username FROM users WHERE id=?',(r['author_id'],)).fetchone()
     nick=author['username'] if author else 'huddle'
     send(sock,':'+nick+'!web@localhost PRIVMSG #'+r['slug']+'/'+r['name']+' :'+r['body'])
     x['last'][chid]=r['event_id']
   c0.close()
   try:q=sock.recv(4096)
   except socket.timeout: continue
   if not q:break
   buf+=q.decode(errors='ignore')
   while '\n' in buf:
    line,buf=buf.split('\n',1); line=line.strip('\r')
    a=line.split(); cmd=a[0].upper() if a else ''
    if cmd=='PASS' and len(a)>1:
     c=db(); x['user']=c.execute('SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?',(a[1],)).fetchone(); c.close()
     if not x['user']:send(sock,':irc 464 '+x['nick']+' :Password incorrect')
    elif cmd=='NICK' and len(a)>1:
     x['nick']=a[1]
     if x['user'] and not registered:
      registered=True
      for n,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1.0'),('005','CHANTYPES=#')]:send(sock,':irc '+n+' '+x['nick']+' :'+text)
      send(sock,':irc 422 '+x['nick']+' :MOTD File is missing')
    elif cmd=='USER' and x['user'] is None: pass
    elif cmd=='PING':send(sock,':irc PONG '+(' '.join(a[1:]) if len(a)>1 else 'huddle'))
    elif cmd in ('JOIN','NAMES') and len(a)>1:
     name=a[1]; m=name[1:].split('/',1) if name.startswith('#') else []
     if len(m)!=2:send(sock,':irc 403 '+x['nick']+' '+name+' :No such channel');continue
     c=db(); w=c.execute('SELECT * FROM workspaces WHERE slug=?',(m[0],)).fetchone(); ch=c.execute('SELECT * FROM channels WHERE workspace_id=? AND name=?',(w['id'],m[1])).fetchone() if w else None
     if not ch: send(sock,':irc 403 '+x['nick']+' '+name+' :No such channel'); c.close();continue
     x['channels'].add(ch['id']); x['last'][ch['id']]=c.execute('SELECT COALESCE((SELECT event_id FROM seq WHERE channel_id=?),0)',(ch['id'],)).fetchone()[0]
     if cmd=='JOIN':
      send(sock,':'+x['nick']+'!irc@localhost JOIN '+name)
     names=[]
     for r in c.execute('SELECT u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?',(ch['id'],)): names.append(r['username'])
     send(sock,':irc 353 '+x['nick']+' = '+name+' :'+(' '.join(names) or x['nick']))
     send(sock,':irc 366 '+x['nick']+' '+name+' :End of NAMES list'); c.close()
    elif cmd=='PRIVMSG' and len(a)>2:
     name=a[1]; text=line.split(' :',1)[1] if ' :' in line else ' '.join(a[2:]).lstrip(':')
     m=name[1:].split('/',1) if name.startswith('#') else []; c=db()
     ch=c.execute('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(m[0],m[1])).fetchone() if len(m)==2 else None
     if ch and x['user']:
      c.execute('INSERT INTO channel_members VALUES(?,?) ON CONFLICT DO NOTHING',(ch['id'],x['user']['id']))
      c.execute('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(ch['id'],x['user']['id'],text,now())); mid=c.execute('SELECT last_insert_rowid()').fetchone()[0]
      c.execute('INSERT INTO seq(channel_id,event_id) VALUES(?,1) ON CONFLICT(channel_id) DO UPDATE SET event_id=event_id+1',(ch['id'],)); eid=c.execute('SELECT event_id FROM seq WHERE channel_id=?',(ch['id'],)).fetchone()[0]; c.execute('UPDATE messages SET event_id=? WHERE id=?',(eid,mid));c.commit()
      emit(ch['id'],':'+x['nick']+'!irc@localhost PRIVMSG '+name+' :'+text)
     c.close()
    elif cmd=='QUIT':break
    elif cmd in ('WHO','LIST','TOPIC','MODE'): pass
    elif cmd and cmd not in ('USER',):send(sock,':irc 421 '+x['nick']+' '+cmd+' :Unknown command')
 finally:
  with lock:
   if x in clients:clients.remove(x)
  try:sock.close()
  except:pass
def main():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen()
 while True:
  q,a=s.accept();threading.Thread(target=worker,args=(q,a),daemon=True).start()
if __name__=='__main__':main()
