import json, socket, threading, sqlite3, time
from datetime import datetime, timezone
DB="/app/data/huddle.sqlite3"
clients=[]; lock=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=5); c.row_factory=sqlite3.Row; return c
def send(x,line):
 try: x.sendall((line+"\r\n").encode())
 except: pass
def names_for(c,cid):
 return [r["username"] for r in c.execute("SELECT u.username FROM channel_members cm JOIN users u ON u.id=cm.user_id WHERE cm.channel_id=?",(cid,)).fetchall()]
def resolve(c,name):
 if not name.startswith("#") or "/" not in name: return None,None
 slug,ch=name[1:].split("/",1)
 r=c.execute("SELECT w.slug,ch.* FROM channels ch JOIN workspaces w ON w.id=ch.workspace_id WHERE w.slug=? AND ch.name=?",(slug,ch)).fetchone()
 return (r["id"],slug) if r else (None,None)
def emit(c,cid,body,uid):
 now=datetime.now(timezone.utc).isoformat().replace("+00:00","Z")
 cur=c.execute("INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)",(cid,uid,body,now)); mid=cur.lastrowid
 eid=c.execute("SELECT COALESCE(MAX(event_id),0)+1 FROM events WHERE channel_id=?",(cid,)).fetchone()[0]
 ev={"type":"message.created","event_id":eid,"channel_id":cid,"message_id":mid,"body":body}
 c.execute("INSERT INTO events VALUES(?,?,?,?)",(cid,eid,"message.created",json.dumps(ev))); c.commit()
 return mid
def reader(st):
 sock,addr=st[0],st[1]; buf=b""; token=None; user=None; nick=None; registered=False; joined=st[4]
 with lock: clients.append(st)
 try:
  while True:
   data=sock.recv(4096)
   if not data: break
   buf+=data
   while b"\n" in buf:
    raw,buf=buf.split(b"\n",1); line=raw.decode(errors="ignore").strip("\r")
    if not line: continue
    a=line.split(" ",2); cmd=a[0].upper(); arg=a[1] if len(a)>1 else ""; trailing=a[2][1:] if len(a)>2 and a[2].startswith(":") else (a[2] if len(a)>2 else "")
    if cmd=="PASS":
     token=arg; c=db(); user=c.execute("SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",(token,)).fetchone(); c.close()
     if user: st[1]=user
     if not user: send(sock,":huddle 464 * :Password incorrect")
    elif cmd=="NICK":
     if any(x is not st and x[2]==arg for x in clients): send(sock,":huddle 433 * %s :Nickname is already in use"%arg)
     else: nick=arg; st[2]=nick
    elif cmd=="USER":
     if user and nick and not registered:
      registered=True; st[3]=True
      for n,msg in [("001","Welcome"),("002","Your host is huddle"),("003","This server"),("004","huddle 1"),("005","CHANTYPES=#")]:
       send(sock,":huddle %s %s :%s"%(n,nick,msg))
      send(sock,":huddle 422 %s :MOTD File is missing"%nick)
    elif cmd=="PING": send(sock,":huddle PONG %s :%s"%(nick or "*",trailing or arg))
    elif cmd=="PONG": pass
    elif cmd=="QUIT": return
    elif cmd in ("JOIN","NAMES"):
     c=db(); cid,slug=resolve(c,arg)
     if not cid: send(sock,":huddle 403 %s :No such channel"%arg); c.close(); continue
     joined[cid]=arg
     if cmd=="JOIN": send(sock,":%s!%s@host JOIN :%s"%(nick,user["username"],arg))
     ns=" ".join(names_for(c,cid)); send(sock,":huddle 353 %s = %s :%s"%(nick,arg,ns)); send(sock,":huddle 366 %s %s :End of NAMES list"%(nick,arg)); c.close()
    elif cmd=="PRIVMSG":
     c=db(); cid,slug=resolve(c,arg)
     if cid:
      mid=emit(c,cid,trailing,user["id"])
      with lock:
       for s in list(clients):
        if s is not st and len(s)>4 and cid in s[4]: send(s,":%s!%s@host PRIVMSG %s :%s"%(nick,user["username"],arg,trailing))
     c.close()
    elif cmd in ("WHO","LIST","TOPIC","MODE"): pass
    else: send(sock,":huddle 421 %s %s :Unknown command"%(nick or "*",cmd))
 finally:
  with lock:
   if st in clients: clients.remove(st)
  try: sock.close()
  except: pass
def broadcaster():
 seen={}
 while True:
  time.sleep(.1); c=db()
  with lock: ss=list(clients)
  for st in ss:
   if len(st)<5: continue
   sock,user,nick,reg,joined=st
   for cid,chname in list(joined.items()):
    last=seen.get((id(st),cid),0)
    rows=c.execute("SELECT event_id,body FROM events e JOIN messages m ON m.id=json_extract(e.payload,'$.message_id') WHERE e.channel_id=? AND e.event_id>? AND e.kind='message.created' ORDER BY e.event_id",(cid,last)).fetchall()
    for r in rows:
     send(sock,":%s!%s@host PRIVMSG %s :%s"%(nick,user["username"],chname,r["body"])); seen[(id(st),cid)]=r["event_id"]
  c.close()
def main():
 s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("0.0.0.0",6667)); s.listen(100)
 threading.Thread(target=broadcaster,daemon=True).start()
 while True:
  x=s.accept(); st=[x[0],None,None,None,{}]
  threading.Thread(target=reader,args=(st,),daemon=True).start()
if __name__=="__main__": main()
