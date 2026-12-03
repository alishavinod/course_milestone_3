import socket,threading,sqlite3,json,datetime,os
DB='/app/huddle.sqlite3'; clients=[]; nicks=set(); lock=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=10);c.row_factory=sqlite3.Row;return c
def send(s,x):
 try:s.sendall((x+'\r\n').encode())
 except:pass
def user(token):
 c=db();r=c.execute('SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?',(token,)).fetchone();c.close();return r
def chan(name):
 if not name.startswith('#') or '/' not in name:return None
 slug,n=name[1:].split('/',1);c=db();r=c.execute('SELECT c.*,w.slug,w.name wname FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(slug,n)).fetchone();c.close();return r
def msg(ch,u,body):
 c=db();now=datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00','Z')
 mid=c.execute('INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)',(ch['id'],u['id'],body,now)).lastrowid
 eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(ch['id'],)).fetchone()[0]
 payload=json.dumps({'type':'message.created','event_id':eid,'channel_id':ch['id'],'message_id':mid,'body':body})
 c.execute('INSERT INTO events VALUES(?,?,?,?)',(ch['id'],eid,'message.created',payload));c.commit();c.close()
 return mid
def client(s,addr):
 token=None;nick=None;u=None;registered=False; joined={}
 with lock:clients.append((s,joined))
 try:
  f=s.makefile('r',encoding='utf8',errors='ignore')
  for line in f:
   line=line.rstrip('\r\n'); parts=line.split(' ',2); cmd=parts[0].upper()
   if cmd=='PASS':
    token=parts[1] if len(parts)>1 else '';u=user(token)
    if not u:send(s,':huddle 464 * :Password incorrect')
   elif cmd=='NICK':
    n=parts[1] if len(parts)>1 else ''
    with lock: collision=n in nicks
    if collision:send(s,f':huddle 433 * {n} :Nickname is already in use')
    else:
     nick=n
     with lock:nicks.add(n)
   elif cmd=='USER':
    if u and nick and not registered:
     registered=True
     for code,text in [('001','Welcome'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle 1'),('005','CHANTYPES=#')]:send(s,f':huddle {code} {nick} :{text}')
     send(s,f':huddle 422 {nick} :MOTD File is missing')
   elif cmd=='PING':send(s,':huddle PONG '+(parts[1] if len(parts)>1 else ':'))
   elif cmd=='PONG':pass
   elif cmd=='JOIN':
    name=parts[1] if len(parts)>1 else '';ch=chan(name)
    if not ch:send(s,f':huddle 403 {nick or "*"} {name} :No such channel');continue
    joined[ch['id']]=ch
    def watch(ch0,name0):
     last=0
     import time
     while ch0['id'] in joined:
      try:
       c0=db();evs=c0.execute("SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(ch0['id'],last)).fetchall();c0.close()
       for ev0 in evs:
        if ev0['kind'] in ('message.created','message.reply'):
         d0=json.loads(ev0['payload']);a0=db();ar0=a0.execute('SELECT username FROM users WHERE id=(SELECT author_id FROM messages WHERE id=?)',(d0.get('message_id'),)).fetchone();a0.close()
         if ar0:send(s,f':{ar0["username"]}!{ar0["username"]}@localhost PRIVMSG {name0} :{d0.get("body","")}')
        last=ev0['event_id']
       time.sleep(.05)
      except Exception:
       break
    threading.Thread(target=watch,args=(ch,name),daemon=True).start()
    send(s,f':{nick}!{u["username"]}@localhost JOIN :{name}')
    send(s,f':huddle 353 {nick} = {name} :{nick}')
    send(s,f':huddle 366 {nick} {name} :End of /NAMES list.')
   elif cmd=='NAMES':
    name=parts[1] if len(parts)>1 else '';send(s,f':huddle 353 {nick} = {name} :{nick}');send(s,f':huddle 366 {nick} {name} :End of /NAMES list.')
   elif cmd=='PRIVMSG':
    if len(parts)<3:continue
    name=parts[1];body=parts[2][1:] if parts[2].startswith(':') else parts[2];ch=chan(name)
    if ch:msg(ch,u,body)
    else:send(s,f':huddle 403 {nick} {name} :No such channel')
   elif cmd in ('WHO','LIST','TOPIC','MODE'):pass
   elif cmd=='QUIT':break
   elif cmd in ('CAP','USERHOST'):pass
   else:send(s,f':huddle 421 {nick or "*"} {cmd} :Unknown command')
 finally:
  with lock:
   clients[:]=[x for x in clients if x[0] is not s]
   if nick:nicks.discard(nick)
  try:s.close()
  except:pass
def main():
 z=socket.socket();z.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);z.bind(('0.0.0.0',6667));z.listen(100)
 while True:
  s,a=z.accept();threading.Thread(target=client,args=(s,a),daemon=True).start()
if __name__=='__main__':main()
