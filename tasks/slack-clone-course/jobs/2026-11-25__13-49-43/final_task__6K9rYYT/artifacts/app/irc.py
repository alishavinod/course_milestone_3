import socket, threading, sys, os, re, json
sys.path.insert(0,'/app')
from server import db, getuser, msgobj, now
clients=[]; mu=threading.RLock()
def send(c,s):
 try:c.sendall((s+'\r\n').encode())
 except:pass
def broadcast(chan,line,skip=None):
 with mu:
  for x in clients[:]:
   if x.get('channel')==chan and x is not skip: send(x['sock'],line)
def client(sock,addr):
 st={'sock':sock,'nick':None,'uid':None,'channel':None,'pass':None}
 with mu:clients.append(st)
 buf=b''
 try:
  while True:
   z=sock.recv(4096)
   if not z:break
   buf+=z
   while b'\n' in buf:
    raw,buf=buf.split(b'\n',1); line=raw.decode(errors='ignore').strip('\r ')
    if not line:continue
    a=line.split(' ',2); cmd=a[0].upper(); rest=a[1:]
    if cmd=='PASS':
     st['pass']=rest[0] if rest else ''
     with db() as c: good=c.execute('select 1 from tokens where token=?',(st['pass'],)).fetchone()
     if not good: send(sock,':irc 464 * :Password incorrect')
    elif cmd=='NICK':
     nick=rest[0] if rest else ''
     with mu:
      if any(x.get('nick')==nick for x in clients if x is not st):send(sock,':irc 433 * '+nick+' :Nickname in use');continue
     st['nick']=nick
    elif cmd=='USER':
     if st['pass']:
      with db() as c:
       r=c.execute('select user_id from tokens where token=?',(st['pass'],)).fetchone()
       if r:st['uid']=r['user_id']
     if st['uid'] and st['nick']:
      for n,msg in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle oiw oiws'),('005','CHANTYPES=# :are supported'),('422','MOTD File is missing')]:send(sock,':irc '+n+' '+st['nick']+' :'+msg)
    elif cmd=='PING':send(sock,':irc PONG '+(rest[-1] if rest else 'irc'))
    elif cmd in ('JOIN','NAMES'):
     name=(rest[0].lstrip(':') if rest else '')
     m=re.match(r'^#([^/]+)/(.+)$',name)
     if not m:send(sock,':irc 403 '+(st['nick'] or '*')+' '+name+' :No such channel');continue
     with db() as c:
      ch=c.execute('select c.*,w.slug from channels c join workspaces w on w.id=c.workspace_id where w.slug=? and c.name=?',(m.group(1),m.group(2))).fetchone()
     if not ch:send(sock,':irc 403 '+(st['nick'] or '*')+' '+name+' :No such channel');continue
     st['channel']=ch['id']; st['channame']=name
     if cmd=='JOIN':broadcast(st['channel'],':'+(st['nick'] or '*')+'!user@localhost JOIN '+name)
     send(sock,':irc 353 '+(st['nick'] or '*')+' = '+name+' :'+(st['nick'] or '*'));send(sock,':irc 366 '+(st['nick'] or '*')+' '+name+' :End of /NAMES list')
    elif cmd=='PRIVMSG':
     target=rest[0] if rest else ''; body=rest[1].lstrip(':') if len(rest)>1 else ''
     if not st.get('uid') or not st.get('channel'):continue
     with db() as c:
      cur=c.execute('insert into messages(channel_id,author_id,body,created_at) values(?,?,?,?)',(st['channel'],st['uid'],body,now()));c.commit()
     broadcast(st['channel'],':'+(st['nick'] or 'user')+'!user@localhost PRIVMSG '+target+' :'+body)
    elif cmd=='QUIT':break
    elif cmd=='WHO':
     send(sock,':irc 352 '+(st['nick'] or '*')+' * * huddle '+(st['nick'] or '*')+' H :0 '+(st['nick'] or '*'))
     send(sock,':irc 315 '+(st['nick'] or '*')+' * :End of /WHO list')
    elif cmd=='LIST':
     send(sock,':irc 321 '+(st['nick'] or '*')+' Channel :Users Name')
     if st.get('channel'): send(sock,':irc 322 '+(st['nick'] or '*')+' '+st.get('channame','')+' 1 :Huddle channel')
     send(sock,':irc 323 '+(st['nick'] or '*')+' :End of /LIST')
    elif cmd=='TOPIC':
     send(sock,':irc 331 '+(st['nick'] or '*')+' '+(rest[0] if rest else '*')+' :No topic is set')
    elif cmd=='MODE':
     send(sock,':irc 324 '+(st['nick'] or '*')+' '+(rest[0] if rest else '*')+' +nt')
    else:send(sock,':irc 421 '+(st['nick'] or '*')+' '+cmd+' :Unknown command')
 finally:
  with mu:
   if st in clients:clients.remove(st)
  try:sock.close()
  except:pass
def main():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(50)
 while True:
  c,a=s.accept();threading.Thread(target=client,args=(c,a),daemon=True).start()
if __name__=='__main__':main()
