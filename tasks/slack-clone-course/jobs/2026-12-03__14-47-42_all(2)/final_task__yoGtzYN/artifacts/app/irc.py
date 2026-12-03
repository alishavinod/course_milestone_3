#!/usr/bin/env python3
import json, os, re, secrets, socket, sqlite3, threading, time
from datetime import datetime, timezone

DB="/app/huddle.sqlite3"
NICKS=set()
LOCK=threading.Lock()

def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")

def con():
    c=sqlite3.connect(DB,timeout=10); c.row_factory=sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL"); return c

def user_for_token(token):
    c=con(); r=c.execute("SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?",(token,)).fetchone(); c.close(); return r

def channel_for(name):
    if not name.startswith("#") or "/" not in name: return None
    val=name[1:]; slug,chname=val.split("/",1)
    c=con(); r=c.execute("SELECT c.*,w.slug,w.name wname FROM channels c JOIN workspaces w ON w.id=c.workspace_id WHERE w.slug=? AND c.name=? AND c.is_dm=0",(slug,chname)).fetchone(); c.close(); return r

def send(conn,line):
    try: conn.sendall((line+"\r\n").encode())
    except OSError: pass

def numeric(conn,nick,num,text):
    send(conn,":huddle %03d %s %s"%(num,nick,text))

def client(conn,addr):
    nick=None; user=None; token=None; registered=False; joined={}
    buf=b""
    conn.settimeout(.2)
    try:
        while True:
            # deliver committed web/IRC events for joined channels
            if registered and joined:
                c=con()
                for cname,(ch,last) in list(joined.items()):
                    rows=c.execute("SELECT e.*,u.username FROM channel_events e LEFT JOIN messages m ON m.id=json_extract(e.payload,'$.message_id') LEFT JOIN users u ON u.id=m.author_id WHERE e.channel_id=? AND e.event_id>? ORDER BY e.event_id",(ch["id"],last)).fetchall()
                    for e in rows:
                        payload=json.loads(e["payload"]); joined[cname]=(ch,e["event_id"])
                        if e["kind"] in ("message.created","message.reply") and payload.get("body") is not None:
                            author=e["username"] or user["username"]
                            if author != (user["username"] if user else ""):
                                send(conn,":%s!%s@host PRIVMSG %s :%s"%(author,author,cname,payload["body"]))
                c.close()
            try:
                data=conn.recv(4096)
                if not data: break
                buf+=data
            except socket.timeout:
                continue
            while b"\n" in buf:
                raw,buf=buf.split(b"\n",1); line=raw.decode("utf-8","ignore").strip("\r ")
                if not line: continue
                bits=line.split(" ",1); cmd=bits[0].upper(); arg=bits[1] if len(bits)>1 else ""
                if cmd=="CAP": continue
                if cmd=="PASS":
                    token=arg.lstrip(":").strip()
                    if not user_for_token(token):
                        numeric(conn,nick or "*",464,":Password incorrect")
                        token=None
                    continue
                if cmd=="NICK":
                    new=arg.lstrip(":").strip()
                    with LOCK:
                        collision=new in NICKS and new != nick
                        if not collision:
                            if nick: NICKS.discard(nick)
                            nick=new; NICKS.add(nick)
                    if collision: numeric(conn,new,433,"%s :Nickname is already in use"%new)
                elif cmd=="USER":
                    if not token or not (user:=user_for_token(token)):
                        numeric(conn,nick or "*",464,":Password incorrect"); continue
                    if not nick: nick=arg.split(" ",1)[0]
                    if not registered:
                        registered=True
                        for n,t in ((1,"Welcome to Huddle"),(2,"Your host is huddle"),(3,"This server was created now"),(4,"huddle 1.0"),(5,"CHANTYPES=# PREFIX=(~)~")):
                            numeric(conn,nick,n,t)
                        numeric(conn,nick,422,":MOTD File is missing")
                elif cmd=="PING":
                    send(conn,":huddle PONG huddle :"+arg.lstrip(":"))
                elif cmd=="PONG": pass
                elif cmd=="QUIT": return
                elif cmd in ("JOIN","NAMES","WHO","LIST","TOPIC","MODE"):
                    target=arg.split(" ",1)[0].lstrip(":")
                    if cmd=="JOIN":
                        ch=channel_for(target)
                        if not ch: numeric(conn,nick or "*",403,"%s :No such channel"%target); continue
                        c=con(); head=c.execute("SELECT COALESCE(MAX(event_id),0) n FROM channel_events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]; names=[x["username"] for x in c.execute("SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?",(ch["id"],)).fetchall()]; c.close()
                        joined[target]=(ch,head)
                        send(conn,":%s!%s@host JOIN %s"%(nick,nick,target))
                        numeric(conn,nick,353,"= %s :%s"%(target," ".join(names+[nick]) if nick not in names else " ".join(names)))
                        numeric(conn,nick,366,"%s :End of /NAMES list."%target)
                    elif cmd=="NAMES":
                        ch=channel_for(target)
                        if ch: numeric(conn,nick,353,"= %s :%s"%(target," ".join(x["username"] for x in con().execute("SELECT u.username FROM users u JOIN channel_members cm ON cm.user_id=u.id WHERE cm.channel_id=?",(ch["id"],)).fetchall())))
                        numeric(conn,nick,366,"%s :End of /NAMES list."%target)
                    elif cmd=="WHO":
                        numeric(conn,nick,352,"%s * %s huddle %s H :0 %s"%(target,user["username"],nick,nick)); numeric(conn,nick,315,"%s :End of /WHO list."%target)
                    elif cmd=="LIST":
                        numeric(conn,nick,321,"Channel :Users Name"); numeric(conn,nick,323,":End of /LIST")
                    elif cmd=="TOPIC":
                        ch=channel_for(target)
                        if ch and ch["topic"]: numeric(conn,nick,332,"%s :%s"%(target,ch["topic"]))
                        else: numeric(conn,nick,331,"%s :No topic is set"%target)
                    elif cmd=="MODE":
                        send(conn,":huddle 324 %s %s +nt"%(nick,target))
                    else: numeric(conn,nick,421,"%s :Unknown command"%cmd)
                elif cmd=="PRIVMSG":
                    target,body=(arg.split(" :",1)+[""])[:2] if " :" in arg else (arg.split(" ",1)+[""])[:2]
                    ch=channel_for(target)
                    if not ch: numeric(conn,nick or "*",403,"%s :No such channel"%target); continue
                    if not body: continue
                    c=con(); q=c.execute("INSERT INTO messages(channel_id,author_id,body,created_at) VALUES(?,?,?,?)",(ch["id"],user["id"],body,now())); mid=q.lastrowid; ev=c.execute("SELECT COALESCE(MAX(event_id),0)+1 n FROM channel_events WHERE channel_id=?",(ch["id"],)).fetchone()["n"]; c.execute("INSERT INTO channel_events VALUES(?,?,?,?,?)",(ch["id"],ev,"message.created",json.dumps({"message_id":mid,"body":body}),now())); c.commit(); joined[target]=(ch,ev); c.close()
                else:
                    numeric(conn,nick or "*",421,"%s :Unknown command"%cmd)
    finally:
        if nick:
            with LOCK: NICKS.discard(nick)
        try: conn.close()
        except OSError: pass

def main():
    s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("0.0.0.0",6667)); s.listen(100)
    while True:
        c,a=s.accept(); threading.Thread(target=client,args=(c,a),daemon=True).start()
if __name__=="__main__": main()
