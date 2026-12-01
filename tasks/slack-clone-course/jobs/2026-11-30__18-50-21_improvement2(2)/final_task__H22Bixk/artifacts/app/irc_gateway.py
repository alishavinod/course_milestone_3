import socket,threading,sqlite3,os,time,re
DB='/app/data/huddle.db'
clients=[]; lock=threading.RLock()
def db():
 c=sqlite3.connect(DB,timeout=30,check_same_thread=False);c.row_factory=sqlite3.Row;return c
def send(c,line):
 try:c.sendall((line+'\r\n').encode())
 except: pass
def findchan(name):
 c=db();r=c.execute("select ch.*,w.slug from channels ch join workspaces w on w.id=ch.workspace_id where '#'||w.slug||'/'||ch.name=?",(name,)).fetchone();c.close();return r
def worker(s,addr):
 s.settimeout(.5); token=None; nick=None; user=None; registered=False; joined={}; last={}
 with lock:clients.append((s,lambda: nick))
 try:
  buf=b''
  while True:
   try:
    x=s.recv(4096)
    if not x:break
    buf+=x
   except socket.timeout: pass
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
    if not line:continue
    a=line.split(); cmd=a[0].upper()
    if cmd=='PASS':
     token=line[5:].strip(); cc=db(); valid=cc.execute('select 1 from tokens where token=?',(token,)).fetchone(); cc.close()
     if not valid: send(s,':irc 464 * :Password incorrect')
    elif cmd=='NICK':
     nn=a[1] if len(a)>1 else ''
     with lock:
      used=any(fn()!=nn for _,fn in []) and False
      collision=any(fn()==nn for _,fn in clients if fn()!=nick)
     if collision:send(s,':irc 433 * '+nn+' :Nickname is already in use')
     else:nick=nn
    elif cmd=='USER':user=a[1] if len(a)>1 else 'user'
    elif cmd=='PING':send(s,':irc PONG irc :'+(a[-1] if a else 'irc'))
    elif cmd=='PONG':pass
    elif cmd=='QUIT':return
    elif cmd=='NICK' and False:pass
    elif cmd=='JOIN':
     if not token or not nick or not user: continue
     c=findchan(a[1] if len(a)>1 else '')
     if not c:send(s,':irc 403 '+(nick or '*')+' '+(a[1] if len(a)>1 else '')+' :No such channel');continue
     cc=db();ok=cc.execute('select 1 from tokens where token=?',(token,)).fetchone();cc.close()
     if not ok:continue
     ch=a[1];joined[c['id']]=ch;last[c['id']]=0
     send(s,':'+nick+'!'+user+'@localhost JOIN '+ch)
     cc=db(); names=[x['username'] for x in cc.execute('select u.username from channel_members cm join users u on u.id=cm.user_id where cm.channel_id=?',(c['id'],))];cc.close()
     send(s,':irc 353 '+nick+' = '+ch+' :'+(' '.join(names)))
     send(s,':irc 366 '+nick+' '+ch+' :End of /NAMES list')
    elif cmd=='NAMES':
     ch=findchan(a[1] if len(a)>1 else '')
     if ch:
      cc=db();names=[x['username'] for x in cc.execute('select u.username from channel_members cm join users u on u.id=cm.user_id where cm.channel_id=?',(ch['id'],))];cc.close();send(s,':irc 353 '+nick+' = '+a[1]+' :'+(' '.join(names)));send(s,':irc 366 '+nick+' '+a[1]+' :End of /NAMES list')
    elif cmd=='PRIVMSG':
     chname=a[1] if len(a)>1 else ''; body=line.split(' :',1)[1] if ' :' in line else ''
     ch=findchan(chname)
     if ch:
      cc=db();u=cc.execute('select id from users where username=?',(user,)).fetchone()
      if not u: u=cc.execute('select user_id from tokens where token=?',(token,)).fetchone()
      if u:
       cc.execute('insert into messages(channel_id,author_id,body,created_at) values(?,?,?,?)',(ch['id'],u[0],body,time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime())))
       mid=cc.execute('select last_insert_rowid()').fetchone()[0];seq=cc.execute('select coalesce(max(event_id),0)+1 from events where channel_id=?',(ch['id'],)).fetchone()[0];cc.execute('insert into events values(?,?,?,?,?)',(ch['id'],seq,'message.created',mid,time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime())));cc.commit();cc.close()
    elif cmd in ('WHO','LIST','TOPIC','MODE'):pass
    elif cmd in ('CAP','AUTH'):pass
    elif cmd not in ('USER','PASS'):send(s,':irc 421 '+(nick or '*')+' '+cmd+' :Unknown command')
   if token and nick and user and not registered:
    cc=db();ok=cc.execute('select 1 from tokens where token=?',(token,)).fetchone();cc.close()
    if ok:
     registered=True
     for code,text in [('001','Welcome'),('002','Your host is irc'),('003','This server was created today'),('004','irc huddle'),('005','CHANTYPES=# :are supported')]:send(s,':irc '+code+' '+nick+' :'+text)
     send(s,':irc 422 '+nick+' :MOTD File is missing')
   for cid,chname in list(joined.items()):
    cc=db();rows=cc.execute("select e.event_id,e.message_id,m.body,u.username from events e join messages m on m.id=e.message_id join users u on u.id=m.author_id where e.channel_id=? and e.event_id>? order by e.event_id",(cid,last[cid])).fetchall();cc.close()
    for r in rows:
     last[cid]=r['event_id']
     if r['username']!=user:send(s,':'+r['username']+'!'+r['username']+'@localhost PRIVMSG '+chname+' :'+r['body'])
 finally:
  with lock:
   if any(x[0] is s for x in clients):clients[:]=[x for x in clients if x[0] is not s]
  try: s.close()
  except Exception: pass
def main():
 srv=socket.socket();srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);srv.bind(('0.0.0.0',6667));srv.listen(100)
 while True:
  s,a=srv.accept();threading.Thread(target=worker,args=(s,a),daemon=True).start()
if __name__=='__main__':main()
