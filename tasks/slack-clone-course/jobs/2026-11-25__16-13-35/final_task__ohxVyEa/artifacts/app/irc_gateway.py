import socket,threading,sqlite3,datetime,time,sys
DB='/app/data/huddle.db'; clients=[]; lock=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row; c.execute('PRAGMA busy_timeout=30000'); return c
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
def send(s,line):
 try:s.sendall((line+'\r\n').encode())
 except: pass
def find_channel(name):
 c=db(); q=c.execute("SELECT c.*,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE '#'||w.slug||'/'||c.name=?",(name,)).fetchone();c.close();return q
def client_loop(s,addr):
 nick=None; user=None; token=None; registered=False; joined={}; last_events={}; alive=True
 send(s,':huddle NOTICE * :IRC gateway')
 s.settimeout(0.5)
 try:
  while alive:
   try:data=s.recv(4096)
   except socket.timeout:data=b''
   if data:
    for raw in data.decode(errors='replace').splitlines():
     line=raw.strip(); parts=line.split(' ',1); cmd=parts[0].upper(); rest=parts[1] if len(parts)>1 else ''
     args=rest.split()
     if cmd=='PASS': token=rest.strip()
     elif cmd=='NICK':
      new=args[0] if args else ''
      with lock:
       collision=any(x[1]==new and x[0] is not s for x in clients)
      if collision:send(s,f':huddle 433 * {new} :Nickname is already in use')
      else:nick=new
     elif cmd=='USER':
      user=(args[0] if args else nick or 'user')
      if not token or not db().execute('SELECT 1 FROM tokens WHERE token=?',(token,)).fetchone():
       send(s,':huddle 464 * :Password incorrect')
      elif nick and not registered:
       registered=True
       for n in range(1,6):send(s,f':huddle {n:03d} {nick} :huddle')
       send(s,f':huddle 422 {nick} :MOTD File is missing')
     elif cmd=='PING':send(s,':huddle PONG huddle')
     elif cmd=='PONG':pass
     elif cmd=='QUIT': alive=False; break
     elif cmd=='JOIN':
      if not token or not db().execute('SELECT 1 FROM tokens WHERE token=?',(token,)).fetchone():send(s,':huddle 464 * :Password incorrect');continue
      if not nick or not user:continue
      chname=args[0] if args else ''; ch=find_channel(chname)
      if not ch:send(s,f':huddle 403 {nick} {chname} :No such channel');continue
      joined[chname]=ch['id']
      with lock:
       clients[:]=[(cs,nick if cs is s else nm,j if cs is not s else joined) for cs,nm,j in clients]
      pref=f':{nick}!{user}@localhost';send(s,f'{pref} JOIN {chname}')
      c=db(); names=[nick]
      for z in c.execute('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(ch['id'],)).fetchall(): names.append(z['username'])
      c.close();send(s,f':huddle 353 {nick} = {chname} :{" ".join(names)}');send(s,f':huddle 366 {nick} {chname} :End of NAMES list')
     elif cmd=='NAMES':
      chname=args[0] if args else ''; ch=find_channel(chname)
      if ch:send(s,f':huddle 353 {nick} = {chname} :{nick}');send(s,f':huddle 366 {nick} {chname} :End of NAMES list')
      else:send(s,f':huddle 403 {nick} {chname} :No such channel')
     elif cmd=='PRIVMSG':
      if not token or not args:continue
      chname=args[0]; body=rest.split(' :',1)[1] if ' :' in rest else ''
      ch=find_channel(chname)
      if not ch:send(s,f':huddle 403 {nick} {chname} :No such channel');continue
      c=db(); uid=c.execute('SELECT user_id FROM tokens WHERE token=?',(token,)).fetchone()['user_id']; n=c.execute('SELECT n FROM seq WHERE channel_id=?',(ch['id'],)).fetchone(); ev=n['n']+1 if n else 1;c.execute('INSERT OR REPLACE INTO seq VALUES(?,?)',(ch['id'],ev));c.execute('INSERT INTO messages(channel_id,author_id,body,created,event_id) VALUES(?,?,?,?,?)',(ch['id'],uid,body,now(),ev));c.commit();c.close()
      with lock:
       for cs,nm,j in clients:
        if chname in j: send(cs,f':{nick}!{user}@localhost PRIVMSG {chname} :{body}')
     elif cmd in ('WHO','LIST','TOPIC','MODE'): pass
     else:send(s,f':huddle 421 {nick or "*"} {cmd} :Unknown command')
   # poll web messages for joined channels
   c=db()
   for chname,cid in list(joined.items()):
    last=last_events.get(cid,0)
    rows=c.execute('SELECT m.*,u.username FROM messages m JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id',(cid,last)).fetchall()
    for r in rows:
     last_events[cid]=r['event_id']
     send(s,f":{r['username']}!{r['username']}@localhost PRIVMSG {chname} :{r['body']}")
   c.close()
 finally:
  with lock: clients[:]=[x for x in clients if x[0] is not s]
  try:s.close()
  except:pass
def main():
 srv=socket.socket();srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);srv.bind(('0.0.0.0',6667));srv.listen(50)
 while True:
  s,a=srv.accept()
  with lock:clients.append((s,None,{}))
  threading.Thread(target=client_loop,args=(s,a),daemon=True).start()
main()
