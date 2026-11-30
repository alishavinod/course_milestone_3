import socket,threading,json,sqlite3,datetime,time
DB="/app/data/huddle.sqlite3"
active={}
subs={}
def db():
 c=sqlite3.connect(DB,timeout=10);c.row_factory=sqlite3.Row;return c
def now(): return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
def send(c,s):
 try:c.sendall((s+"\r\n").encode())
 except:pass
def lookup(name):
 if not name.startswith("#") or "/" not in name:return None
 slug,ch=name[1:].split("/",1);c=db();r=c.execute("select c.*,w.slug from channels c join workspaces w on w.id=c.workspace_id where w.slug=? and c.name=?",(slug,ch)).fetchone();c.close();return r
def emit(c,cid,kind,payload):
 c.execute("insert or ignore into channel_sequences(channel_id,event_id) values(?,0)",(cid,));c.execute("update channel_sequences set event_id=event_id+1 where channel_id=?",(cid,));e=c.execute("select event_id from channel_sequences where channel_id=?",(cid,)).fetchone()["event_id"];c.execute("insert or replace into events(channel_id,event_id,kind,payload) values(?,?,?,?)",(cid,e,kind,json.dumps(payload)));return e
def client(c):
 token=nick=user=None; registered=False; joined={}; last={}
 try:
  c.settimeout(.1)
  while True:
   try:data=c.recv(4096)
   except socket.timeout:
    for ch,cid in list(joined.items()):
     cc=db(); rows=cc.execute("select e.event_id,e.payload,m.body,u.username from events e left join messages m on m.id=json_extract(e.payload,'$.message_id') left join users u on u.id=m.author_id where e.channel_id=? and e.event_id>? order by e.event_id",(cid,last.get(cid,0))).fetchall()
     for r in rows:
      if r["kind"] if "kind" in r.keys() else True:
       if r["body"] is not None: send(c,":%s!%s@host PRIVMSG %s :%s"%(r["username"],r["username"],ch,r["body"]))
       last[ch]=r["event_id"]
     cc.close()
    continue
   if not data:break
   for raw in data.decode(errors="ignore").splitlines():
    p=raw.split(" ",2);cmd=p[0].upper() if p else ""
    if cmd=="PASS":token=p[1] if len(p)>1 else ""
    elif cmd=="NICK":
     n=p[1] if len(p)>1 else "*"
     if n in active and active[n] is not c:send(c,":irc 433 * %s :Nickname in use"%n)
     else:nick=n;active[nick]=c
    elif cmd=="USER": 
     user=p[1] if len(p)>1 else nick;cc=db();ok=cc.execute("select 1 from tokens where token=?",(token,)).fetchone();cc.close()
     if not ok:send(c,":irc 464 * :Password incorrect")
     elif not registered:
      registered=True
      for n in range(1,6):send(c,":irc %03d %s :Huddle IRC"%(n,nick))
      send(c,":irc 422 %s :MOTD File is missing"%nick)
    elif cmd=="PING":send(c,":irc PONG :%s"%(p[-1] if p else "ping"))
    elif cmd=="QUIT":return
    elif cmd=="JOIN" and len(p)>1:
     name=p[1];ch=lookup(name)
     if not ch:send(c,":irc 403 %s %s :No such channel"%(nick,name));continue
     cid=ch["id"];joined[name]=cid
     cc=db(); sr=cc.execute("select event_id from channel_sequences where channel_id=?",(cid,)).fetchone(); last[cid]=sr["event_id"] if sr else 0; cc.close()
     send(c,":%s!%s@host JOIN %s"%(nick,user or nick,name));send(c,":irc 353 %s = %s :%s"%(nick,name,nick));send(c,":irc 366 %s %s :End of NAMES list"%(nick,name))
    elif cmd=="PRIVMSG" and len(p)>2:
     ch=lookup(p[1])
     if not ch:send(c,":irc 403 %s %s :No such channel"%(nick,p[1]));continue
     body=p[2][1:] if p[2].startswith(":") else p[2];cc=db();cur=cc.execute("insert into messages(channel_id,author_id,body,created_at) select ?,u.id,?,? from users u where u.username=(select username from tokens t join users u2 on u2.id=t.user_id where t.token=?)",(ch["id"],body,now(),token));mid=cur.lastrowid;emit(cc,ch["id"],"message.created",{"message_id":mid,"body":body});cc.commit();cc.close()
    elif cmd=="NAMES" and len(p)>1:send(c,":irc 353 %s = %s :%s"%(nick,p[1],nick));send(c,":irc 366 %s %s :End of NAMES list"%(nick,p[1]))
    elif cmd in ("WHO","LIST","TOPIC","MODE","PONG"):pass
    elif cmd:send(c,":irc 421 %s %s :Unknown command"%(nick or "*",cmd))
 finally:
  if nick in active and active[nick] is c:del active[nick]
  c.close()
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(("0.0.0.0",6667));s.listen(100)
while True:
 c,_=s.accept();threading.Thread(target=client,args=(c,),daemon=True).start()
