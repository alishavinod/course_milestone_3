import socket,threading,sqlite3,time,re,os
DB='/app/data/huddle.sqlite3'; clients=[]; lock=threading.RLock()
def db():
 c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row; return c
def send(s,x):
 try:s.sendall((x+'\r\n').encode())
 except: pass
def user_token(t):
 c=db(); r=c.execute('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(t,)).fetchone(); c.close(); return r
def channel(name):
 if not name.startswith('#') or '/' not in name:return None
 ws,ch=name[1:].split('/',1); c=db(); r=c.execute('SELECT c.*,w.slug,w.name wname FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(ws,ch)).fetchone();c.close();return r
def event_loop():
 last={}
 while True:
  time.sleep(.15); c=db()
  with lock: xs=list(clients)
  for cl in xs:
   for cid in list(cl['channels']):
    n=last.get(cid,0); rows=c.execute('SELECT e.*,m.body FROM channel_events e LEFT JOIN messages m ON m.id=e.message_id WHERE e.channel_id=? AND e.event_id>? ORDER BY e.event_id',(cid,n)).fetchall()
    for e in rows:
     last[cid]=e['event_id']
     if e['kind'] in ('message.created','message.reply') and e['message_id'] not in cl['sent']:
      for other in xs:
       if other is not cl and cid in other['channels']:
        send(other['sock'],':'+cl['nick']+'!'+str(cl['user']['id'])+'@localhost PRIVMSG #'+channel_name(cid)+' :'+e['body'])
  c.close()
def channel_name(cid):
 c=db();r=c.execute('SELECT w.slug,c.name FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?',(cid,)).fetchone();c.close();return r['slug']+'/'+r['name'] if r else ''
def handle(sock,addr):
 cl={'sock':sock,'nick':None,'user':None,'channels':set(),'sent':set()}; password=None; registered=False
 buf=b''
 try:
  while True:
   q=sock.recv(4096)
   if not q:break
   buf+=q
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
    if not line:continue
    a=line.split(' ',2); cmd=a[0].upper(); rest=a[1:]
    if cmd=='PASS': password=rest[0] if rest else ''; 
    elif cmd=='NICK':
     nick=rest[0] if rest else ''
     with lock: collision=any(x['nick']==nick for x in clients if x['nick'])
     if collision: send(sock,':irc 433 * '+nick+' :Nickname is already in use');continue
     cl['nick']=nick
    elif cmd=='USER':
     if not password or not user_token(password): send(sock,':irc 464 * :Password incorrect');continue
     cl['user']=user_token(password)
     if cl['nick'] and not registered:
      registered=True
      with lock: clients.append(cl)
      for n in range(1,6):send(sock,':irc %03d %s :Huddle'% (n,cl['nick']))
      send(sock,':irc 422 %s :MOTD File is missing'%cl['nick'])
    elif cmd=='PING':send(sock,':irc PONG '+(rest[-1] if rest else 'irc'))
    elif cmd=='PONG':pass
    elif cmd=='JOIN':
     name=(rest[0] if rest else '').split(',')[0]; ch=channel(name)
     if not ch:send(sock,':irc 403 '+str(cl['nick'])+' '+name+' :No such channel');continue
     cl['channels'].add(ch['id']); send(sock,':'+str(cl['nick'])+'!'+str(cl['user']['id'])+'@localhost JOIN '+name)
     send(sock,':irc 353 '+str(cl['nick'])+' = '+name+' :'+str(cl['nick']));send(sock,':irc 366 '+str(cl['nick'])+' '+name+' :End of /NAMES list.')
    elif cmd in ('NAMES','WHO','LIST','TOPIC','MODE'): 
     if cmd=='NAMES' and rest and channel(rest[0]):send(sock,':irc 353 '+str(cl['nick'])+' = '+rest[0]+' :'+str(cl['nick']))
    elif cmd=='PRIVMSG':
     if len(rest)<2:continue
     name=rest[0]; body=rest[1][1:] if rest[1].startswith(':') else rest[1]; ch=channel(name)
     if not ch:send(sock,':irc 403 '+str(cl['nick'])+' '+name+' :No such channel');continue
     c=db(); now=time.time(); c.execute('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(ch['id'],cl['user']['id'],body,now));mid=c.execute('SELECT last_insert_rowid()').fetchone()[0]; ev=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM channel_events WHERE channel_id=?',(ch['id'],)).fetchone()[0];c.execute('INSERT INTO channel_events VALUES(?,?,?,?,?)',(ch['id'],ev,'message.created',mid,now));c.commit();c.close();cl['sent'].add(mid)
    elif cmd=='QUIT':break
    else:send(sock,':irc 421 '+str(cl['nick'] or '*')+' '+cmd+' :Unknown command')
 finally:
  with lock:
   if cl in clients:clients.remove(cl)
  try:sock.close()
  except:pass
threading.Thread(target=event_loop,daemon=True).start()
srv=socket.socket();srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);srv.bind(('0.0.0.0',6667));srv.listen(50)
while True:
 s,a=srv.accept();threading.Thread(target=handle,args=(s,a),daemon=True).start()
