import socketserver,sqlite3,threading,time,json,os,re,fcntl,select
DB="/app/data/huddle.db"; lock=threading.Lock(); clients=[]

def conn():
 c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; return c
def send(w,s): w.write((s+"\r\n").encode()); w.flush()
def findchan(name):
 c=conn()
 if not name.startswith("#") or "/" not in name[1:]: return None
 slug,ch=name[1:].split("/",1)
 return c.execute("SELECT c.*,w.slug,w.name AS wsname FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=?",(slug,ch)).fetchone()
class IRC(socketserver.StreamRequestHandler):
 def handle(self):
  self.nick=None; self.user=None; self.token=None; self.registered=False; self.channels=set(); self.sent_events={}
  self.connection.settimeout(None)
  clients.append(self)
  try:
   while True:
    c=conn()
    for cid in list(self.channels):
     for e in c.execute("SELECT * FROM events WHERE channel_id=? AND event_id>? ORDER BY event_id",(cid,self.sent_events.get(cid,0))).fetchall():
      try:
       payload=json.loads(e["payload"]); body=payload.get("message",{}).get("body",payload.get("body",""))
       ch=c.execute("SELECT c.name,w.slug FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE c.id=?",(cid,)).fetchone()
       if e["type"] in ("message.created","message.reply"):
        send(self.wfile,":%s!%s@host PRIVMSG #%s/%s :%s"%(payload.get("message",{}).get("author",{}).get("username",self.nick or "user"),self.user or "user",ch["slug"],ch["name"],body))
       self.sent_events[cid]=e["event_id"]
      except Exception: pass
    c.close()
    if not self.registered:
     line=self.rfile.readline()
    else:
     ready,_,_=select.select([self.connection],[],[],0.02)
     if not ready: continue
     line=self.rfile.readline()
    if not line: break
    line=line.decode(errors="replace").strip("\r\n")
    if not line: continue
    a=line.split(" ",2); cmd=a[0].upper(); rest=a[1:]
    if cmd=="PASS":
     self.token=rest[0] if rest else ""; 
     if not conn().execute("SELECT 1 FROM tokens WHERE token=?",(self.token,)).fetchone(): send(self.wfile,":huddle 464 * :Password incorrect")
    elif cmd=="NICK":
     n=rest[0] if rest else ""
     if any(x is not self and x.nick==n for x in clients): send(self.wfile,":huddle 433 * %s :Nickname is already in use"%n)
     else:self.nick=n
    elif cmd=="USER":
     self.user=rest[0] if rest else "user"
     if self.token and self.nick and not self.registered:
      self.registered=True
      for code,text in [("001","Welcome"),("002","Your host is huddle"),("003","This server was created today"),("004","huddle 1.0 oi"),("005","CHANTYPES=# :are supported by this server"),("422","MOTD File is missing")]: send(self.wfile,":huddle %s %s :%s"%(code,self.nick,text))
    elif cmd=="PING":
     payload=rest[-1] if rest else "huddle"
     send(self.wfile,"PONG "+payload)
    elif cmd=="PONG": pass
    elif cmd=="QUIT": break
    elif cmd=="JOIN":
     name=rest[0] if rest else ""; ch=findchan(name)
     if not ch: send(self.wfile,":huddle 403 %s %s :No such channel"%(self.nick or "*",name)); continue
     self.channels.add(ch["id"]); send(self.wfile,":%s!%s@host JOIN %s"%(self.nick,self.user or "user",name)); send(self.wfile,":huddle 353 %s = %s :%s"%(self.nick,name,self.nick)); send(self.wfile,":huddle 366 %s %s :End of NAMES list"%(self.nick,name))
    elif cmd=="PRIVMSG":
     if len(rest)<2: continue
     name=rest[0]; body=rest[1][1:] if rest[1].startswith(":") else rest[1]; ch=findchan(name)
     if not ch: send(self.wfile,":huddle 403 %s %s :No such channel"%(self.nick or "*",name)); continue
     with lock:
      c=conn(); now=time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime())
      u=c.execute("SELECT user_id FROM tokens WHERE token=?",(self.token,)).fetchone()
      if not u: continue
      cur=c.execute("INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)",(ch["id"],u["user_id"],body,now)); mid=cur.lastrowid
      with open("/app/data/events.lock","w") as lf:
       fcntl.flock(lf,fcntl.LOCK_EX)
       ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]
       c.execute("INSERT INTO events(channel_id,event_id,type,payload) VALUES(?,?,?,?)",(ch["id"],ev,"message.created",json.dumps({"message_id":mid,"body":body})))
       c.commit()
     for x in list(clients):
      if x is not self and ch["id"] in getattr(x,"channels",set()):
       try: send(x.wfile,":%s!%s@host PRIVMSG %s :%s"%(self.nick,self.user or "user",name,body))
       except: pass
    elif cmd in ("NAMES","WHO","LIST","TOPIC","MODE"): pass
    else: send(self.wfile,":huddle 421 %s %s :Unknown command"%(self.nick or "*",cmd))
  finally:
   if self in clients: clients.remove(self)
class S(socketserver.ThreadingTCPServer):
 allow_reuse_address=True
socketserver.ThreadingTCPServer.allow_reuse_address=True
S(("0.0.0.0",6667),IRC).serve_forever()
