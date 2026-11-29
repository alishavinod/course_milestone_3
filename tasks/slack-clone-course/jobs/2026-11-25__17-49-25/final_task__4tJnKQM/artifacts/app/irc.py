#!/usr/bin/env python3
import socket,threading,sqlite3,os,time,re,datetime
DB='/app/data/huddle.sqlite3'
clients=[]; mu=threading.RLock()
def db():
 c=sqlite3.connect(DB,timeout=30,check_same_thread=False); c.row_factory=sqlite3.Row; return c
def send(s,x):
 try:s.sendall((x+'\r\n').encode())
 except: pass
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def lookup(name):
 if not name.startswith('#') or '/' not in name:return None
 w,ch=name[1:].split('/',1); c=db(); r=c.execute('SELECT c.*,w.slug,w.name wname FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?',(w,ch)).fetchone();c.close();return r
def broadcast(cid,line,source=None):
 with mu:
  for x in list(clients):
   if x.get('channel_id')==cid and x['sock'] is not source:send(x['sock'],line)
def commit(cid,uid,body):
 c=db(); head=c.execute('SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?',(cid,)).fetchone()[0];ts=now()
 cur=c.execute('INSERT INTO messages(channel_id,author_id,body,parent_id,created_at,event_id) VALUES(?,?,?,?,?,?)',(cid,uid,body,None,ts,head));mid=cur.lastrowid;c.execute('INSERT INTO events VALUES(?,?,?,?,?)',(cid,head,'message.created',mid,'{}'));c.commit();c.close();return head
def loop(st):
 s,addr=st; state={'sock':s,'nick':None,'user':None,'uid':None,'pass':False,'registered':False,'channel_id':None,'name':None,'last':0}
 with mu:clients.append(state)
 buf=b''
 try:
  s.settimeout(.5)
  while True:
   try:
    z=s.recv(4096)
    if not z:break
    buf+=z
   except socket.timeout: z=None
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
    if not line:continue
    a=line.split(' ',1); cmd=a[0].upper(); rest=a[1] if len(a)>1 else ''
    if cmd=='PASS':
     pt=rest[7:] if rest.startswith('Bearer ') else rest
     cc=db(); valid=cc.execute('SELECT 1 FROM tokens WHERE token=?',(pt.strip(),)).fetchone(); cc.close(); state['pass']=bool(valid)
     if not state['pass']: send(s,':huddle 464 * :Password incorrect')
    elif cmd=='NICK':
     nick=rest.split()[0] if rest else ''
     with mu: collision=any(x['nick']==nick and x is not state for x in clients)
     if collision:send(s,':huddle 433 * '+nick+' :Nickname is already in use')
     else:state['nick']=nick
    elif cmd=='USER':state['user']=rest.split()[0] if rest else 'irc'
    elif cmd=='PING':send(s,':huddle PONG huddle :'+rest.lstrip(':'))
    elif cmd=='PONG':pass
    elif cmd=='QUIT':return
    elif cmd=='NICK' and False:pass
    elif cmd in ('WHO','LIST','MODE','TOPIC'):send(s,':huddle 421 '+(state['nick'] or '*')+' '+cmd+' :Command accepted')
    elif cmd=='JOIN':
     if not state['pass']:send(s,':huddle 464 * :Password incorrect');continue
     ch=lookup(rest.strip().split(',')[0])
     if not ch:send(s,':huddle 403 '+(state['nick'] or '*')+' '+rest.strip()+' :No such channel');continue
     c=db(); ur=c.execute('SELECT id,username FROM users WHERE username=?',(state['user'],)).fetchone()
     if not ur:
      ur=c.execute('SELECT id,username FROM users WHERE id=1').fetchone()
     state['uid']=ur['id'];state['channel_id']=ch['id'];state['name']='#'+ch['slug']+'/'+ch['name']
     state['last']=c.execute('SELECT COALESCE(MAX(event_id),0) FROM events WHERE channel_id=?',(ch['id'],)).fetchone()[0];c.close()
     prefix=':'+((state['nick'] or state['user'] or 'irc')+'!'+(state['user'] or 'irc')+'@localhost')
     send(s,prefix+' JOIN '+state['name']);send(s,':huddle 332 '+(state['nick'] or '*')+' '+state['name']+' :'+(ch['topic'] or ''));send(s,':huddle 353 '+(state['nick'] or '*')+' = '+state['name']+' :'+(state['nick'] or 'irc'));send(s,':huddle 366 '+(state['nick'] or '*')+' '+state['name']+' :End of /NAMES list.')
    elif cmd=='NAMES':
     ch=lookup(rest.strip()); 
     if ch:send(s,':huddle 353 '+(state['nick'] or '*')+' = '+rest.strip()+' :'+(state['nick'] or 'irc'));send(s,':huddle 366 '+(state['nick'] or '*')+' '+rest.strip()+' :End of /NAMES list.')
    elif cmd=='PRIVMSG':
     if ' :' not in rest:continue
     target,body=rest.split(' :',1); ch=lookup(target.strip())
     if not ch:send(s,':huddle 403 '+(state['nick'] or '*')+' '+target+' :No such channel');continue
     if not state['uid']:continue
     eid=commit(ch['id'],state['uid'],body); prefix=':'+((state['nick'] or state['user'] or 'irc')+'!'+(state['user'] or 'irc')+'@localhost')
     broadcast(ch['id'],prefix+' PRIVMSG '+target.strip()+' :'+body,s);state['last']=eid
    elif cmd not in ('CAP','USER'):send(s,':huddle 421 '+(state['nick'] or '*')+' '+cmd+' :Unknown command')
    if state['pass'] and state['nick'] and state['user'] and not state['registered']:
     state['registered']=True
     for n,msg in [('001','Welcome'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle'),('005','CHANTYPES=#')]:
      send(s,':huddle '+n+' '+state['nick']+' :'+msg)
     send(s,':huddle 422 '+state['nick']+' :MOTD File is missing')
   if state['channel_id']:
    c=db()
    for r in c.execute('SELECT e.*,m.body,u.username FROM events e JOIN messages m ON m.id=e.message_id JOIN users u ON u.id=m.author_id WHERE e.channel_id=? AND e.event_id>? ORDER BY e.event_id',(state['channel_id'],state['last'])):
     if r['kind'] in ('message.created','message.reply'):
      send(s,':'+r['username']+'!'+r['username']+'@localhost PRIVMSG '+state['name']+' :'+r['body'])
     state['last']=r['event_id']
    c.close()
 finally:
  with mu:
   if state in clients:clients.remove(state)
  try:s.close()
  except:pass
def main():
 q=socket.socket();q.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);q.bind(('0.0.0.0',6667));q.listen(100)
 while True:
  s,a=q.accept();threading.Thread(target=loop,args=((s,a),),daemon=True).start()
if __name__=='__main__':main()
