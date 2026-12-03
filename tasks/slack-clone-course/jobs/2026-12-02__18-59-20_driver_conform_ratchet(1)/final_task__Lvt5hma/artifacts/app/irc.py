import socket,threading,sqlite3,json,os,time
DB='/app/huddle.db'
clients=[]; lock=threading.Lock(); nicknames=set()
def q(sql,args=()):
 c=sqlite3.connect(DB,timeout=10); r=c.execute(sql,args).fetchall(); c.commit(); c.close(); return r
def send(s,x):
    try:
        s.sendall((x+"\r\n").encode())
    except Exception:
        pass
def client(c,addr):
 token=None; nick=None; uid=None; registered=False; joined={}
 with lock: clients.append((c,joined))
 c.settimeout(0.2)
 seen={}
 try:
  buf=b''
  while True:
   for cname,cid in list(joined.items()):
    last=seen.get(cid,0)
    rows=q('SELECT event_id,payload FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id',(cid,last))
    for eid,payload in rows:
     seen[cid]=eid
     try:
      ev=json.loads(payload); mm=ev.get('message',{})
      if mm.get('author_id') != uid and mm.get('body') is not None:
       au=q('SELECT username FROM users WHERE id=?',(mm.get('author_id'),))
       prefix=au[0][0] if au else 'user'
       send(c,':'+prefix+'!'+str(mm.get('author_id'))+'@host PRIVMSG '+cname+' :'+mm['body'])
     except Exception: pass
   try:
    z=c.recv(4096)
   except socket.timeout:
    continue
   if not z: break
   buf+=z
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r')
    if not line: continue
    a=line.split(' ',2); cmd=a[0].upper(); rest=a[1:]
    if cmd=='PASS':
     token=rest[0] if rest else ''; uidr=q('SELECT user_id FROM tokens WHERE token=?',(token,))
     if not uidr: send(c,':huddle 464 * :Password incorrect')
     else: uid=uidr[0][0]
    elif cmd=='NICK':
     n=rest[0] if rest else ''
     with lock:
      taken=n in nicknames
      if not taken:
       nicknames.add(n); nick=n
     if taken: send(c,':huddle 433 * '+n+' :Nickname is already in use')
    elif cmd=='USER':
     if token and nick and not registered:
      registered=True
      for num,text in [('001','Welcome'),('002','Your host is huddle'),('003','This server'),('004','huddle huddle'),('005','CHANTYPES=#')]:
       send(c,':huddle '+num+' '+nick+' :'+text)
      send(c,':huddle 422 '+nick+' :MOTD File is missing')
    elif cmd=='PING': send(c,'PONG :'+(rest[-1] if rest else 'huddle'))
    elif cmd=='QUIT':
     try: c.shutdown(socket.SHUT_RDWR)
     except Exception: pass
     try: c.close()
     except Exception: pass
     return
    elif cmd=='JOIN':
     name=rest[0].lstrip(':') if rest else ''
     if '/' not in name or not name.startswith('#'): send(c,':huddle 403 '+nick+' '+name+' :No such channel'); continue
     slug,chname=name[1:].split('/',1)
     rows=q('SELECT c.id,c.topic FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(slug,chname))
     if not rows: send(c,':huddle 403 '+nick+' '+name+' :No such channel'); continue
     cid,topic=rows[0]; joined[name]=cid
     send(c,':'+(nick or '*')+'!'+str(uid)+'@host JOIN '+name)
     names=[r[0] for r in q('SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?',(cid,))]
     send(c,':huddle 353 '+str(nick)+' = '+name+' :'+(' '.join(names)))
     send(c,':huddle 366 '+str(nick)+' '+name+' :End of /NAMES list')
    elif cmd=='NAMES':
     send(c,':huddle 366 '+str(nick)+' '+(rest[0] if rest else '')+' :End of /NAMES list')
    elif cmd=='PRIVMSG':
     if len(rest)<2: continue
     chan=rest[0]; body=rest[1].lstrip(':'); cid=joined.get(chan)
     if not cid: continue
     mid=os.urandom(12).hex(); ts=time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime())
     cdb=sqlite3.connect(DB,timeout=10)
     cdb.execute('INSERT INTO messages(id,channel_id,author_id,body,parent_id,created_at,deleted,edited_at) VALUES(?,?,?,?,?,?,?,?)',(mid,cid,uid,body,None,ts,0,None))
     eid=cdb.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(cid,)).fetchone()[0]
     cdb.execute('INSERT INTO events VALUES(?,?,?,?)',(cid,eid,'message.created',json.dumps({'message_id':mid,'body':body}))); cdb.commit(); cdb.close()
     with lock:
      for other,j in clients:
       if other is not c and chan in j: send(other,':'+str(nick)+'!'+str(uid)+'@host PRIVMSG '+chan+' :'+body)
    elif cmd in ('WHO','LIST','TOPIC','MODE'): send(c,':huddle 421 '+str(nick)+' '+cmd+' :Command accepted')
    else: send(c,':huddle 421 '+str(nick)+' '+cmd+' :Unknown command')
 finally:
  with lock:
   if nick in nicknames:
    nicknames.remove(nick)
   if (c,joined) in clients:
    clients.remove((c,joined))
  try:
   c.shutdown(socket.SHUT_RDWR)
  except Exception:
   pass
  try:
   c.close()
  except Exception:
   pass
nicknames=set()
def main():
 s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('0.0.0.0',6667)); s.listen(100)
 while True:
  c,a=s.accept(); threading.Thread(target=client,args=(c,a),daemon=True).start()
main()
