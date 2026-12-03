import socket,threading,sqlite3,time,re,os
DB='/app/huddle.db'
def conn():
 c=sqlite3.connect(DB,check_same_thread=False); c.row_factory=sqlite3.Row; return c
def send(s,x):
 try:s.sendall((x+'\r\n').encode())
 except:pass
class Client:
 def __init__(self,s,a):
  self.s=s; self.a=a; self.nick=None; self.uid=None; self.token=None; self.channels=set(); self.alive=True
  threading.Thread(target=self.run,daemon=True).start(); threading.Thread(target=self.watch,daemon=True).start()
 def watch(self):
  seen={}
  while self.alive:
   try:
    c=conn()
    for cid in list(self.channels):
     r=c.execute('SELECT event_id,body,author_id FROM messages WHERE channel_id=? ORDER BY event_id DESC LIMIT 1',(cid,)).fetchone()
     if not r: continue
     if cid not in seen: seen[cid]=r['event_id']; continue
     if r['event_id']>seen[cid]:
      rows=c.execute('SELECT w.slug,ch.name,u.username,m.body FROM messages m JOIN channels ch ON ch.id=m.channel_id JOIN workspaces w ON w.id=ch.workspace_id JOIN users u ON u.id=m.author_id WHERE m.channel_id=? AND m.event_id>? ORDER BY m.event_id',(cid,seen[cid])).fetchall()
      for x in rows:
       if x['author_id'] if False else True:
        send(self.s,':'+x['username']+'!u@huddle PRIVMSG #'+x['slug']+'/'+x['name']+' :'+x['body'])
      seen[cid]=r['event_id']
   except Exception: pass
   time.sleep(.03)

 def run(self):
  buf=b''
  while self.alive:
   try:
    z=self.s.recv(4096)
    if not z:break
    buf+=z
    while b'\n' in buf:
     line,buf=buf.split(b'\n',1); self.cmd(line.decode(errors='ignore').strip('\r'))
   except:break
  self.alive=False
  try:self.s.close()
  except:pass
 def cmd(self,line):
  if not line:return
  a=line.split(' '); cmd=a[0].upper(); rest=line[len(a[0]):].lstrip()
  if cmd=='PASS':
   self.token=rest; c=conn(); r=c.execute('SELECT user_id FROM tokens WHERE token=?',(self.token,)).fetchone(); self.uid=r[0] if r else None
   if not self.uid:send(self.s,':huddle 464 * :Password incorrect')
  elif cmd=='NICK':
   n=a[1] if len(a)>1 else ''
   if any(x.nick==n and x.alive for x in clients if x is not self):send(self.s,':huddle 433 * '+n+' :Nickname in use');return
   self.nick=n; self.register()
  elif cmd=='USER':
   if self.nick:self.register()
  elif cmd=='PING':send(self.s,':huddle PONG '+(a[1] if len(a)>1 else 'huddle'))
  elif cmd=='QUIT':self.alive=False
  elif cmd=='JOIN' and len(a)>1:self.join(a[1])
  elif cmd=='NAMES' and len(a)>1:self.names(a[1])
  elif cmd=='PRIVMSG' and len(a)>2:self.msg(a[1],line.split(' :',1)[1] if ' :' in line else ' '.join(a[2:]))
  elif cmd not in ('USER','CAP','PONG'):send(self.s,':huddle 421 '+(self.nick or '*')+' '+cmd+' :Unknown command')
 def register(self):
  if not self.uid or not self.nick:return
  if getattr(self,'done',False):return
  self.done=True
  for n,t in [('001','Welcome'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle 1 iw'),('005','CHANTYPES=# :are supported')]:send(self.s,':huddle '+n+' '+self.nick+' :'+t)
  send(self.s,':huddle 422 '+self.nick+' :MOTD File is missing')
 def channel(self,name):
  if not name.startswith('#') or '/' not in name:return None
  w,ch=name[1:].split('/',1); c=conn(); return c.execute('SELECT c.* FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(w,ch)).fetchone()
 def join(self,name):
  ch=self.channel(name)
  if not ch:return send(self.s,':huddle 403 '+self.nick+' '+name+' :No such channel')
  c=conn(); c.execute('INSERT OR IGNORE INTO channel_members VALUES(?,?)',(ch['id'],self.uid)); c.commit(); self.channels.add(ch['id'])
  send(self.s,':'+self.nick+'!u@huddle JOIN '+name); self.names(name)
 def names(self,name):
  ch=self.channel(name)
  if not ch:return
  c=conn(); ns=[self.nick] if ch['id'] in self.channels else []
  for x in c.execute('SELECT u.username FROM channel_members m JOIN users u ON u.id=m.user_id WHERE m.channel_id=?',(ch['id'],)):
   if x[0] not in ns:ns.append(x[0])
  send(self.s,':huddle 353 '+self.nick+' = '+name+' : '+' '.join(ns)); send(self.s,':huddle 366 '+self.nick+' '+name+' :End of NAMES list')
 def msg(self,name,body):
  ch=self.channel(name)
  if not ch or ch['id'] not in self.channels:return send(self.s,':huddle 404 '+self.nick+' '+name+' :Cannot send')
  c=conn(); eid=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM messages WHERE channel_id=?',(ch['id'],)).fetchone()[0]
  c.execute('INSERT INTO messages(channel_id,author_id,body,created_at,event_id) VALUES(?,?,?,?,?)',(ch['id'],self.uid,body,time.strftime('%Y-%m-%dT%H:%M:%S.000Z'),eid));c.commit()
  broadcast(ch['id'],':'+self.nick+'!u@huddle PRIVMSG '+name+' :'+body)
clients=[]
def broadcast(cid,line):
 for x in list(clients):
  if x.alive and cid in x.channels:send(x.s,line)
def main():
 global clients
 z=socket.socket();z.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);z.bind(('0.0.0.0',6667));z.listen()
 while 1:
  s,a=z.accept(); x=Client(s,a); clients.append(x)
if __name__=='__main__':main()
