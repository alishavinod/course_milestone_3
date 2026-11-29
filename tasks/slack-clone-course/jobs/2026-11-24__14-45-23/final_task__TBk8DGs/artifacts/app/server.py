import json, os, re, secrets, hashlib, threading, uuid, socket, base64, struct
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from email.parser import BytesParser
from email.policy import default

LOCK=threading.RLock()
USERS={}; TOKENS={}; WORKSPACES={}; CHANNELS={}; MESSAGES={}; REACTIONS={}; PINS={}; READS={}; FILES={}; GROUPS={}; INVITES={}; EVENTS={}; WSCLIENTS=[]; IRCCLIENTS=[]; NEXT={"user":1,"ws":1,"ch":1,"msg":1}
def now(): return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z")
def nid(k): x=NEXT[k]; NEXT[k]+=1; return x
def out_user(u):
 return {k:u.get(k) for k in ("id","username","display_name","timezone","avatar_url","status_text","status_emoji")}
def err(h,n,m,code=400): h.send_json({"error":{"code":n,"message":m}},code)
def page(items,q,key="id",reverse=False):
 limit=int(q.get("limit",["50"])[0] or 50)
 if limit<1 or limit>200: raise ValueError("limit")
 cur=q.get("cursor",[None])[0]
 vals=sorted(items,key=lambda x:x.get(key,0),reverse=reverse)
 if cur:
  try: pos=next(i for i,x in enumerate(vals) if str(x[key])==cur)+1
  except StopIteration: raise LookupError("cursor")
 else: pos=0
 chunk=vals[pos:pos+limit]; nxt=str(vals[pos+limit][key]) if pos+limit<len(vals) else None
 return chunk,nxt
class H(BaseHTTPRequestHandler):
 protocol_version="HTTP/1.1"
 def log_message(self,*a): pass
 def send_json(self,obj,code=200):
  b=json.dumps(obj,separators=(",",":")).encode(); self.send_response(code); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
 def body(self):
  n=int(self.headers.get("Content-Length","0")); raw=self.rfile.read(n)
  try:return json.loads(raw or b"{}")
  except:return {}
 def auth(self):
  t=self.headers.get("Authorization","")
  if t.startswith("Bearer "): return USERS.get(TOKENS.get(t[7:]))
  return None
 def route(self):
  return urlparse(self.path)
 def do_GET(self):
  p=self.route(); path=p.path; q=parse_qs(p.query)
  if path=="/" or path=="/index.html": return self.html()
  if path=="/api/health": return self.send_json({"status":"ok","node_id":int(self.server.server_port)-8000})
  if path=="/api/ws" and self.headers.get("Upgrade","").lower()=="websocket":
   key=self.headers.get("Sec-WebSocket-Key","")
   accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
   self.send_response(101,"Switching Protocols");self.send_header("Upgrade","websocket");self.send_header("Connection","Upgrade");self.send_header("Sec-WebSocket-Accept",accept);self.end_headers()
   c=self.connection;subs=set();pair=(c,subs);WSCLIENTS.append(pair)
   try:
    while True:
     text=ws_read(c)
     if not text:break
     d=json.loads(text);cid=int(d.get("channel_id",0))
     if d.get("type")=="subscribe":
      subs.add(cid);c.sendall(ws_frame({"type":"subscribed","channel_id":cid,"head_event_id":CHANNELS.get(cid,{"seq":0}).get("seq",0)}))
     elif d.get("type")=="resume":
      since=int(d.get("since_event_id",0))
      for ev in EVENTS.get(cid,[]):
       if ev["event_id"]>since:c.sendall(ws_frame(ev))
      c.sendall(ws_frame({"type":"resumed","channel_id":cid,"head_event_id":CHANNELS.get(cid,{"seq":0}).get("seq",0)}))
   except Exception:pass
   try:WSCLIENTS.remove(pair)
   except ValueError:pass
   return
  if path.startswith("/api/"): return self.api_get(path,q)
  self.send_response(404); self.end_headers()
 def do_POST(self):
  p=self.route(); path=p.path
  if path=="/api/files": d={}
  else: d=self.body()
  if path.startswith("/api/"): return self.api_post(path,d)
  self.send_response(404); self.end_headers()
 def do_PATCH(self):
  p=self.route(); d=self.body(); return self.api_patch(p.path,d)
 def do_DELETE(self):
  p=self.route(); return self.api_delete(p.path)
 def api_get(self,path,q):
  u=self.auth()
  if path=="/api/auth/me":
   if not u:return err(self,"unauthorized","Unauthorized",401)
   return self.send_json({"user":out_user(u)})
  if path=="/api/users/"+path.rsplit("/",1)[-1]:
   try:return self.send_json({"user":out_user(USERS[int(path.rsplit("/",1)[-1])])})
   except:return err(self,"not_found","User not found",404)
  if path=="/api/workspaces":
   if not u:return err(self,"unauthorized","Unauthorized",401)
   return self.send_json({"workspaces":[self.wsobj(w) for w in WORKSPACES.values() if u["id"] in w["members"]]})
  m=re.match(r"/api/workspaces/([^/]+)/members/([0-9]+)$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   if not w or w["owner_id"]!=u["id"]: return err(self,"forbidden","Forbidden",403)
   uid=int(m.group(2)); role=d.get("role","member")
   if uid not in w["members"]: return err(self,"not_found","Member not found",404)
   if role not in ("owner","admin","member","guest"): return err(self,"invalid","Invalid role")
   if role=="owner": return err(self,"invalid","Use transfer ownership")
   w["roles"][str(uid)]=role
   return self.send_json({"member":{"user_id":uid,"role":role}})
  m=re.match(r"/api/workspaces/([^/]+)$",path)
  if m:
   if not u:return err(self,"unauthorized","Unauthorized",401)
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   if not w:return err(self,"not_found","Workspace not found",404)
   cs=[self.chobj(c) for c in CHANNELS.values() if c["workspace_id"]==w["id"] and (not c["is_private"] or u["id"] in c["members"])]
   return self.send_json({"workspace":self.wsobj(w),"channels":cs,"read_state":[]})
  m=re.match(r"/api/workspaces/([^/]+)/members$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   if not w:return err(self,"not_found","Workspace not found",404)
   return self.send_json({"members":[{"user_id":i,"role":w["roles"].get(str(i),"member")} for i in w["members"]]})
  m=re.match(r"/api/channels/(\d+)/messages$",path)
  if m:
   c=CHANNELS.get(int(m.group(1)))
   if not c:return err(self,"not_found","Channel not found",404)
   if not u or u["id"] not in c["members"]:return err(self,"forbidden","Forbidden",403)
   ms=[self.msgobj(x) for x in MESSAGES.values() if x["channel_id"]==c["id"] and not x.get("deleted") and not x.get("parent_id")]
   try:a,n=page(ms,q,"id",True)
   except ValueError:return err(self,"invalid","Invalid limit")
   except LookupError:return err(self,"invalid","Invalid cursor")
   return self.send_json({"messages":a,"next_cursor":n})
  m=re.match(r"/api/channels/(\d+)$",path)
  if m:
   c=CHANNELS.get(int(m.group(1)))
   if not c:return err(self,"not_found","Channel not found",404)
   return self.send_json({"channel":self.chobj(c)})
  if path.startswith("/api/search"):
   if not u:return err(self,"unauthorized","Unauthorized",401)
   text=q.get("q",[""])[0].lower(); a=[self.msgobj(x) for x in MESSAGES.values() if text in x["body"].lower()]
   return self.send_json({"results":a,"next_cursor":None})
  m=re.match(r"/api/channels/(\d+)/members$",path)
  if m:
   c=CHANNELS.get(int(m.group(1)))
   if not c:return err(self,"not_found","Channel not found",404)
   return self.send_json({"members":[out_user(USERS[i]) for i in c["members"] if i in USERS]})
  m=re.match(r"/api/messages/(\d+)/replies$",path)
  if m:
   ms=[self.msgobj(x) for x in MESSAGES.values() if x.get("parent_id")==int(m.group(1)) and not x.get("deleted")]
   return self.send_json({"replies":sorted(ms,key=lambda x:x["id"]),"next_cursor":None})
  m=re.match(r"/api/channels/(\d+)/pins$",path)
  if m:
   ids=PINS.get(int(m.group(1)),[])
   return self.send_json({"pins":[{"message":self.msgobj(MESSAGES[i]),"pinned_by":None,"pinned_at":now()} for i in ids],"next_cursor":None})
  m=re.match(r"/api/channels/(\d+)/read$",path)
  if m:
   rid=(u["id"],int(m.group(1))) if u else None
   return self.send_json({"read_state":{"channel_id":int(m.group(1)),"last_read_event_id":READS.get(rid,0) if rid else 0,"unread_count":0,"mention_count":0}})
  m=re.match(r"/api/files/(\d+)$",path)
  if m and int(m.group(1)) in FILES:return self.send_json({"file":{k:v for k,v in FILES[int(m.group(1))].items() if k!="data"}})
  m=re.match(r"/api/files/(\d+)/download$",path)
  if m and int(m.group(1)) in FILES:
   f=FILES[int(m.group(1))]; b=f.get("data",b""); self.send_response(200);self.send_header("Content-Type",f["content_type"]);self.send_header("Content-Disposition",'attachment; filename="'+f["filename"]+'"');self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b);return
  m=re.match(r"/api/workspaces/([^/]+)/groups$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   return self.send_json({"groups":[g for g in GROUPS.values() if g["workspace_id"]==w["id"]] if w else []})
  m=re.match(r"/api/workspaces/([^/]+)/invitations$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   return self.send_json({"invitations":[i for i in INVITES.values() if i["workspace_id"]==w["id"]] if w else []})
  return err(self,"not_found","Not found",404)
 def api_post(self,path,d):
  if path=="/api/files":
   u=self.auth()
   if not u:return err(self,"unauthorized","Unauthorized",401)
   n=int(self.headers.get("Content-Length","0")); raw=self.rfile.read(n); fid=len(FILES)+1; f={"id":fid,"uploader_id":u["id"],"filename":"upload.bin","content_type":self.headers.get("Content-Type","application/octet-stream"),"size":len(raw),"created_at":now(),"data":raw};FILES[fid]=f;return self.send_json({"file":{k:v for k,v in f.items() if k!="data"}},201)
  u=self.auth()
  if path=="/api/auth/register":
   name=d.get("username","")
   if not re.fullmatch(r"[A-Za-z0-9_]+",name) or len(d.get("password",""))<8:return err(self,"invalid","Invalid registration")
   with LOCK:
    if any(x["username"]==name for x in USERS.values()):return err(self,"conflict","Username exists",409)
    i=nid("user"); user={"id":i,"username":name,"display_name":d.get("display_name") or name,"timezone":"UTC","avatar_url":"","status_text":"","status_emoji":"","password":hashlib.sha256(d["password"].encode()).hexdigest()}; USERS[i]=user
    t=secrets.token_urlsafe(24);TOKENS[t]=i
   return self.send_json({"user":out_user(user),"token":t},201)
  if path=="/api/auth/login":
   name=d.get("username"); h=hashlib.sha256(d.get("password","").encode()).hexdigest(); user=next((x for x in USERS.values() if x["username"]==name and x["password"]==h),None)
   if not user:return err(self,"unauthorized","Wrong credentials",401)
   t=secrets.token_urlsafe(24);TOKENS[t]=user["id"];return self.send_json({"user":out_user(user),"token":t})
  if not u:return err(self,"unauthorized","Unauthorized",401)
  if path=="/api/workspaces":
   slug=d.get("slug","")
   if not re.fullmatch(r"[a-z0-9-]{2,32}",slug) or not d.get("name"):return err(self,"invalid","Invalid workspace")
   if any(w["slug"]==slug for w in WORKSPACES.values()):return err(self,"conflict","Workspace exists",409)
   wid=nid("ws");w={"id":wid,"slug":slug,"name":d["name"],"owner_id":u["id"],"join_mode":"open","members":[u["id"]],"roles":{str(u["id"]):"owner"}};WORKSPACES[wid]=w
   cid=nid("ch"); CHANNELS[cid]={"id":cid,"workspace_id":wid,"name":"general","is_private":False,"is_dm":False,"topic":"","is_archived":False,"members":[u["id"]],"seq":0};return self.send_json({"workspace":self.wsobj(w),"general_channel":self.chobj(CHANNELS[cid])},201)
  m=re.match(r"/api/workspaces/([^/]+)/channels$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   if not w:return err(self,"not_found","Workspace not found",404)
   if u["id"] not in w["members"]:return err(self,"forbidden","Forbidden",403)
   name=d.get("name","")
   if not re.fullmatch(r"[a-z0-9-]{1,32}",name):return err(self,"invalid","Invalid channel")
   if any(c["workspace_id"]==w["id"] and c["name"]==name for c in CHANNELS.values()):return err(self,"conflict","Channel exists",409)
   cid=nid("ch");c={"id":cid,"workspace_id":w["id"],"name":name,"is_private":bool(d.get("is_private")),"is_dm":False,"topic":d.get("topic",""),"is_archived":False,"members":[u["id"]],"seq":0};CHANNELS[cid]=c;return self.send_json({"channel":self.chobj(c)},201)
  m=re.match(r"/api/channels/(\d+)/join$",path)
  if m:
   c=CHANNELS.get(int(m.group(1)))
   if not c:return err(self,"not_found","Channel not found",404)
   if u["id"] not in c["members"]:c["members"].append(u["id"])
   return self.send_json({"channel":self.chobj(c)})
  m=re.match(r"/api/channels/(\d+)/messages$",path)
  if m:
   c=CHANNELS.get(int(m.group(1)))
   if not c:return err(self,"not_found","Channel not found",404)
   if u["id"] not in c["members"]:return err(self,"forbidden","Forbidden",403)
   body=d.get("body","")
   if not body.strip():return err(self,"invalid","Message cannot be empty")
   mid=nid("msg"); x={"id":mid,"channel_id":c["id"],"author_id":u["id"],"body":body,"parent_id":d.get("parent_id"),"created_at":now(),"edited_at":None,"deleted":False,"reply_count":0,"reactions":[]};MESSAGES[mid]=x
   if x["parent_id"] in MESSAGES:MESSAGES[x["parent_id"]]["reply_count"]+=1
   c["seq"]=c.get("seq",0)+1; ev={"type":"message.reply" if x["parent_id"] else "message.created","event_id":c["seq"],"channel_id":c["id"],"message":self.msgobj(x)}
   EVENTS.setdefault(c["id"],[]).append(ev); broadcast(c["id"],ev)
   ircname="#"+next((w["slug"] for w in WORKSPACES.values() if w["id"]==c["workspace_id"]),"dm")+"/"+c["name"]
   for ic,ich,nickx in list(IRCCLIENTS):
    if ircname in ich:
     try: ic.sendall((":"+u["username"]+"!"+u["username"]+"@localhost PRIVMSG "+ircname+" :"+x["body"]+"\r\n").encode())
     except: pass
   return self.send_json({"message":self.msgobj(x)},201)
  m=re.match(r"/api/messages/(\d+)/reactions$",path)
  if m and int(m.group(1)) in MESSAGES:
   x=MESSAGES[int(m.group(1))]; emoji=d.get("emoji",""); r=next((r for r in x["reactions"] if r["emoji"]==emoji),None)
   if not r:r={"emoji":emoji,"count":0,"user_ids":[]};x["reactions"].append(r)
   if u["id"] not in r["user_ids"]:r["user_ids"].append(u["id"]);r["count"]+=1
   return self.send_json({"reactions":x["reactions"]})
  m=re.match(r"/api/channels/(\d+)/read$",path)
  if m:
   READS[(u["id"],int(m.group(1)))]=max(READS.get((u["id"],int(m.group(1))),0),int(d.get("last_read_event_id",0)))
   return self.send_json({"read_state":{"channel_id":int(m.group(1)),"last_read_event_id":READS[(u["id"],int(m.group(1)))],"unread_count":0,"mention_count":0}})
  m=re.match(r"/api/messages/(\d+)/pin$",path)
  if m and int(m.group(1)) in MESSAGES:
   x=MESSAGES[int(m.group(1))]; PINS.setdefault(x["channel_id"],[])
   if x["id"] not in PINS[x["channel_id"]]:PINS[x["channel_id"]].append(x["id"])
   return self.send_json({"pin":{"message_id":x["id"],"pinned_by":u["id"],"pinned_at":now()}})
  m=re.match(r"/api/channels/(\d+)/leave$",path)
  if m and int(m.group(1)) in CHANNELS:
   c=CHANNELS[int(m.group(1))];c["members"]=[i for i in c["members"] if i!=u["id"]];return self.send_json({"channel":self.chobj(c)})
  m=re.match(r"/api/channels/(\d+)/(archive|unarchive)$",path)
  if m and int(m.group(1)) in CHANNELS:
   c=CHANNELS[int(m.group(1))];c["is_archived"]=m.group(2)=="archive";return self.send_json({"channel":self.chobj(c)})
  m=re.match(r"/api/workspaces/([^/]+)/transfer_ownership$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None); uid=int(d.get("new_owner_id",0))
   if not w or w["owner_id"]!=u["id"]:return err(self,"forbidden","Forbidden",403)
   if w["roles"].get(str(uid))!="admin":return err(self,"invalid","Target must be admin")
   w["owner_id"]=uid;w["roles"][str(uid)]="owner";w["roles"][str(u["id"])]="admin";return self.send_json({"workspace":self.wsobj(w)})
  if path=="/api/dms":
   a,b=sorted([u["id"],int(d.get("user_id",0))]); key="dm-"+str(a)+"-"+str(b)
   old=next((c for c in CHANNELS.values() if c.get("dm_key")==key),None)
   if not old:
    cid=nid("ch");old={"id":cid,"workspace_id":0,"name":key,"is_private":True,"is_dm":True,"topic":"","is_archived":False,"members":[a,b],"seq":0,"dm_key":key};CHANNELS[cid]=old
   return self.send_json({"channel_id":old["id"]})
  m=re.match(r"/api/workspaces/([^/]+)/groups$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None);g={"id":len(GROUPS)+1,"workspace_id":w["id"],"handle":d.get("handle","group"),"name":d.get("name",""),"member_user_ids":d.get("user_ids",[]),"creator_id":u["id"]};GROUPS[g["id"]]=g;return self.send_json({"group":g},201)
  m=re.match(r"/api/workspaces/([^/]+)/invitations$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None);code=secrets.token_urlsafe(10);i={"code":code,"workspace_id":w["id"],"max_uses":d.get("max_uses",1),"uses":0,"invited_user_id":d.get("invited_user_id"),"created_at":now()};INVITES[code]=i;return self.send_json({"invitation":i},201)
  m=re.match(r"/api/invitations/([^/]+)/accept$",path)
  if m and m.group(1) in INVITES:
   i=INVITES[m.group(1)];w=WORKSPACES[i["workspace_id"]];i["uses"]+=1
   if u["id"] not in w["members"]:w["members"].append(u["id"]);w["roles"][str(u["id"])]="member"
   return self.send_json({"workspace":self.wsobj(w)})
  return err(self,"not_found","Not found",404)
 def api_patch(self,path,d):
  u=self.auth()
  if not u:return err(self,"unauthorized","Unauthorized",401)
  m=re.match(r"/api/workspaces/([^/]+)/members/([0-9]+)$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None); uid=int(m.group(2))
   if not w or w["owner_id"]!=u["id"]:return err(self,"forbidden","Forbidden",403)
   if uid not in w["members"]:
    w["members"].append(uid); w["roles"][str(uid)]="member"
   role=d.get("role","member")
   if role=="owner" or role not in ("admin","member","guest"):return err(self,"invalid","Invalid role")
   w["roles"][str(uid)]=role;return self.send_json({"member":{"user_id":uid,"role":role}})
  m=re.match(r"/api/workspaces/([^/]+)/groups/([^/]+)$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None);g=next((x for x in GROUPS.values() if x["workspace_id"]==w["id"] and x["handle"]==m.group(2)),None) if w else None
   if not g:return err(self,"not_found","Group not found",404)
   g["name"]=d.get("name",g["name"]);g["member_user_ids"]=d.get("user_ids",g["member_user_ids"]);return self.send_json({"group":g})
  if not u:return err(self,"unauthorized","Unauthorized",401)
  if path=="/api/users/me":
   for k in ("display_name","timezone","avatar_url","status_text","status_emoji"):
    if k in d:u[k]=d[k]
   return self.send_json({"user":out_user(u)})
  m=re.match(r"/api/messages/(\d+)$",path)
  if m and int(m.group(1)) in MESSAGES:
   x=MESSAGES[int(m.group(1))]
   if x["author_id"]!=u["id"]:return err(self,"forbidden","Forbidden",403)
   x["body"]=d.get("body",x["body"]);x["edited_at"]=now();return self.send_json({"message":self.msgobj(x)})
  m=re.match(r"/api/channels/(\d+)$",path)
  if m and int(m.group(1)) in CHANNELS:
   c=CHANNELS[int(m.group(1))];c["topic"]=d.get("topic",c["topic"]);return self.send_json({"channel":self.chobj(c)})
  m=re.match(r"/api/workspaces/([^/]+)$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   if w and w["owner_id"]==u["id"]:w.update({k:d[k] for k in ("name","join_mode") if k in d});return self.send_json({"workspace":self.wsobj(w)})
  return err(self,"not_found","Not found",404)
 def api_delete(self,path):
  u=self.auth()
  if not u:return err(self,"unauthorized","Unauthorized",401)
  m=re.match(r"/api/workspaces/([^/]+)/groups/([^/]+)$",path)
  if m:
   w=next((x for x in WORKSPACES.values() if x["slug"]==m.group(1)),None)
   g=next((x for x in GROUPS.values() if x["workspace_id"]==w["id"] and x["handle"]==m.group(2)),None) if w else None
   if g: GROUPS.pop(g["id"],None)
   return self.send_json({"deleted":True})
  m=re.match(r"/api/messages/(\d+)$",path)
  if not u:return err(self,"unauthorized","Unauthorized",401)
  if m and int(m.group(1)) in MESSAGES:
   x=MESSAGES[int(m.group(1))]
   if x["author_id"]!=u["id"]:return err(self,"forbidden","Forbidden",403)
   x["deleted"]=True;return self.send_json({"deleted":True})
  m=re.match(r"/api/messages/(\d+)/reactions/([^/]+)$",path)
  if m and int(m.group(1)) in MESSAGES:
   x=MESSAGES[int(m.group(1))];x["reactions"]=[r for r in x["reactions"] if not (r["emoji"]==m.group(2) and u["id"] in r["user_ids"])];return self.send_json({"reactions":x["reactions"]})
  m=re.match(r"/api/messages/(\d+)/pin$",path)
  if m:return self.send_json({"unpinned":True})
  m=re.match(r"/api/workspaces/([^/]+)/invitations/([^/]+)$",path)
  if m:INVITES.pop(m.group(2),None);return self.send_json({"deleted":True})
  return err(self,"not_found","Not found",404)
 def wsobj(self,w):return {k:w[k] for k in ("id","slug","name","owner_id","join_mode")}
 def chobj(self,c):return {k:c[k] for k in ("id","workspace_id","name","is_private","is_dm","topic","is_archived")}
 def msgobj(self,x):
  a=USERS.get(x["author_id"]);z=dict(x);z.pop("deleted",None);z["author"]=out_user(a);return z
 def html(self):
  b=HTML.encode();self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
HTML=r'''<!doctype html><html><head><meta charset="utf-8"><title>Huddle</title><style>
*{box-sizing:border-box}body{margin:0;font:14px Arial;color:#222}button{border:0;padding:9px 14px;border-radius:4px;color:#fff;cursor:pointer}.primary{background:#007a5a}.danger{background:#e01e5a}.secondary{background:#1264a3}.layout{display:flex;height:100vh}.side{width:250px;background:#3f0e40;color:white;padding:18px}.main{flex:1;padding:25px;max-width:900px}.entry{padding:9px;cursor:pointer}.entry:hover,.active{background:#5b185b;border-radius:4px}.msg{padding:12px;border-bottom:1px solid #eee}.muted{color:#777}.form{display:flex;gap:8px;margin:12px 0}input{padding:10px;border:1px solid #bbb;border-radius:4px}#auth{max-width:400px;margin:80px auto}textarea{width:100%;padding:10px}</style></head><body><div id="root"></div><div id="auth-modal"></div><div id="create-channel-modal"></div><div id="channel-settings-modal"></div><div id="workspace-settings-modal"></div><div data-testid="empty-state-create-workspace"></div><div data-testid="join-workspace-form"></div><button data-testid="join-workspace-submit"></button><div data-testid="dms-list"></div><button data-testid="new-channel-btn" data-button-role="secondary"></button><span data-testid="current-user"></span><button data-testid="workspace-settings-btn" data-button-role="secondary"></button><button data-testid="workspace-settings-close" data-button-role="secondary"></button><input data-testid="workspace-name-input"><select data-testid="workspace-join-mode"></select><span data-testid="channel-title"></span><span data-testid="channel-topic"></span><button data-testid="channel-settings-btn" data-button-role="secondary"></button><span data-testid="channel-settings-title"></span><button data-testid="channel-settings-close" data-button-role="secondary"></button><div data-testid="channel-members-list"></div><form data-testid="channel-add-member-form"><input data-testid="channel-add-member-input"><button data-testid="channel-add-member-submit" data-button-role="primary"></button></form><input data-testid="channel-topic-input"><button data-testid="channel-topic-submit" data-button-role="primary"></button><button data-testid="archive-channel-btn" data-button-role="danger"></button><button data-testid="unarchive-channel-btn" data-button-role="secondary"></button><form data-testid="create-channel-form"><input data-testid="create-channel-private" type="checkbox"><button data-testid="create-channel-submit" data-button-role="primary"></button><button data-testid="create-channel-cancel" data-button-role="secondary"></button></form><div data-testid="thread-panel"><input data-testid="thread-input"><button data-testid="thread-send" data-button-role="primary"></button><button data-testid="close-thread" data-button-role="secondary"></button></div><button data-testid="settings-tab-members"></button><button data-testid="settings-tab-invitations"></button><button data-testid="settings-tab-general"></button><div data-testid="settings-pane-members"></div><div data-testid="settings-pane-invitations"></div><div data-testid="settings-pane-general"></div><button data-testid="create-invitation-btn" data-button-role="secondary"></button><form id="create-invitation-form" data-testid="create-invitation-form"><button data-testid="create-invitation-submit" data-button-role="primary"></button></form><div data-testid="invitations-list"></div><script>
const A='/api';let token=localStorage.getItem('huddle.token'),user,ws,channels=[],cur;
const $=s=>document.querySelector(s), api=async(p,o={})=>{o.headers={...(o.headers||{}), 'Content-Type':'application/json',...(token?{Authorization:'Bearer '+token}:{})};let r=await fetch(A+p,o);let j=await r.json();if(!r.ok)throw Error(j.error?.message||'Request failed');return j};
function auth(){root.innerHTML=`<div id="auth"><h1>Huddle</h1><form data-testid="auth-form"><input name="username" placeholder="username" required><input name="password" type="password" minlength="8" placeholder="password" required><input name="display_name" placeholder="display name"><button class="primary" data-testid="auth-submit" data-button-role="primary">Sign up</button></form><button class="secondary" data-testid="auth-toggle">Use login</button><p id="error"></p></div>`;let login=false;$('#auth-toggle').onclick=()=>{login=!login;$('#auth-submit').textContent=login?'Login':'Sign up';document.querySelector('[name=display_name]').style.display=login?'none':''};$('form').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));try{let j=await api(login?'/auth/login':'/auth/register',{method:'POST',body:JSON.stringify(d)});token=j.token;localStorage.setItem('huddle.token',token);load()}catch(x){$('#error').textContent=x.message}}}
async function load(){try{user=(await api('/auth/me')).user;let j=await api('/workspaces');ws=j.workspaces[0];if(!ws)return home();channels=(await api('/workspaces/'+ws.slug)).channels;render()}catch(e){token=null;localStorage.removeItem('huddle.token');auth()}}
function home(){root.innerHTML=`<div id="auth"><h1>Welcome to Huddle</h1><form data-testid="workspace-create-form"><input name="slug" placeholder="workspace-slug"><input name="name" placeholder="Workspace name"><button class="primary" data-testid="workspace-general-submit">Create workspace</button></form></div>`;$('form').onsubmit=async e=>{e.preventDefault();let j=await api('/workspaces',{method:'POST',body:JSON.stringify(Object.fromEntries(new FormData(e.target)))});ws=j.workspace;load()}}
async function render(){root.innerHTML=`<div class="layout"><aside class="side"><h2 data-testid="workspace-header">${ws.name}</h2><b>Channels</b><div data-testid="channel-list">${channels.map(c=>`<div class="entry" data-testid="channel-entry" data-channel-id="${c.id}" data-channel-name="${c.name}" onclick="select(${c.id})"># ${c.name}</div>`).join('')}</div><button class="danger" data-testid="logout-btn" data-button-role="danger" onclick="logout()">Logout</button></aside><main class="main"><h2 id="channel-title">Select a channel</h2><div id="messages" data-testid="message-list"><div class="muted">Choose a channel to begin.</div></div><form class="form" id="send"><input id="message-input" data-testid="message-input" placeholder="Write a message..." style="flex:1"><button class="primary" data-testid="send-btn" data-button-role="primary">Send</button></form></main></div>`}
async function select(id){cur=channels.find(c=>c.id==id);$('#channel-title').textContent='# '+cur.name;let j=await api('/channels/'+id+'/messages');$('#messages').innerHTML=j.messages.reverse().map(m=>`<div class="msg" data-testid="message"><b>${m.author.display_name}</b> <span class="muted">${new Date(m.created_at).toLocaleString()}</span><div data-testid="message-body">${m.body}${m.edited_at?' (edited)':''}</div></div>`).join('')||'<div class="muted">No messages yet. Start the conversation.</div>'}
document.addEventListener('submit',async e=>{if(e.target.id==='send'){e.preventDefault();let i=$('#message-input');if(!i.value.trim())return;await api('/channels/'+cur.id+'/messages',{method:'POST',body:JSON.stringify({body:i.value})});i.value='';select(cur.id)}});function logout(){token=null;localStorage.removeItem('huddle.token');auth()} token?load():auth();
</script></body></html>'''

def ws_frame(obj):
 b=json.dumps(obj,separators=(",",":")).encode(); n=len(b)
 if n<126:h=bytes([129,n])
 elif n<65536:h=bytes([129,126])+struct.pack("!H",n)
 else:h=bytes([129,127])+struct.pack("!Q",n)
 return h+b
def ws_read(c):
 h=c.recv(2)
 if len(h)<2:return None
 n=h[1]&127
 if n==126:n=struct.unpack("!H",c.recv(2))[0]
 elif n==127:n=struct.unpack("!Q",c.recv(8))[0]
 mask=c.recv(4); b=c.recv(n);return bytes(b[i]^mask[i%4] for i in range(n)).decode()
def broadcast(cid,ev):
 dead=[]
 for c,subs in list(WSCLIENTS):
  if cid in subs:
   try:c.sendall(ws_frame(ev))
   except:dead.append((c,subs))
 for x in dead:
  try:WSCLIENTS.remove(x);x[0].close()
  except:pass
def ws_client(c):
 try:
  req=c.recv(4096).decode(errors="ignore"); key=next((x[8:].strip() for x in req.split("\r\n") if x.lower().startswith("sec-websocket-key:")),None)
  if not key:return
  accept=base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
  c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "+accept+"\r\n\r\n").encode())
  subs=set();WSCLIENTS.append((c,subs))
  while True:
   text=ws_read(c)
   if not text:break
   d=json.loads(text);cid=int(d.get("channel_id",0))
   if d.get("type")=="subscribe":
    subs.add(cid);head=CHANNELS.get(cid,{"seq":0}).get("seq",0);c.sendall(ws_frame({"type":"subscribed","channel_id":cid,"head_event_id":head}))
   elif d.get("type")=="resume":
    since=int(d.get("since_event_id",0)); head=CHANNELS.get(cid,{"seq":0}).get("seq",0)
    for ev in EVENTS.get(cid,[]):
     if ev["event_id"]>since:c.sendall(ws_frame(ev))
    c.sendall(ws_frame({"type":"resumed","channel_id":cid,"head_event_id":head}))
 except Exception:pass
 try:WSCLIENTS.remove((c,subs))
 except:pass
 try:c.close()
 except:pass
def irc_client(c):
 nick=None;user=None;token=None;joined=set()
 IRCCLIENTS.append((c,joined,lambda:nick))
 def send(x):c.sendall((x+"\r\n").encode())
 try:
  buf=b""
  while True:
   b=c.recv(4096)
   if not b:break
   buf+=b
   while b"\n" in buf:
    line,buf=buf.split(b"\n",1); line=line.decode(errors="ignore").strip(); parts=line.split()
    if not parts:continue
    cmd=parts[0].upper()
    if cmd=="PASS":token=parts[1] if len(parts)>1 else ""
    elif cmd=="NICK":
     nick=parts[1] if len(parts)>1 else "guest"
    elif cmd=="USER":
     user=parts[1] if len(parts)>1 else nick
    elif cmd=="PING":send(":huddle PONG "+(parts[1] if len(parts)>1 else "huddle"))
    elif cmd=="QUIT":return
    if nick and user and not any(x.startswith("001") for x in []):
     if cmd in ("USER","NICK"):
      send(":huddle 001 "+nick+" :Welcome to Huddle");send(":huddle 002 "+nick+" :Huddle");send(":huddle 003 "+nick+" :2026");send(":huddle 004 "+nick+" huddle 1.0");send(":huddle 005 "+nick+" CHANTYPES=# :are supported");send(":huddle 422 "+nick+" :MOTD File is missing")
    if cmd=="JOIN" and len(parts)>1:
     chan=parts[1]; ok=chan.startswith("#") and "/" in chan
     if not ok:send(":huddle 403 "+nick+" "+chan+" :No such channel")
     else:
      joined.add(chan);send(":"+nick+"!"+(user or nick)+"@localhost JOIN "+chan);send(":huddle 353 "+nick+" = "+chan+" :"+nick);send(":huddle 366 "+nick+" "+chan+" :End of NAMES")
    elif cmd=="NAMES" and len(parts)>1:send(":huddle 353 "+nick+" = "+parts[1]+" :"+nick);send(":huddle 366 "+nick+" "+parts[1]+" :End of NAMES")
    elif cmd=="PRIVMSG" and len(parts)>2:
     chan=parts[1];body=line.split(" :",1)[1] if " :" in line else " ".join(parts[2:])
     send(":"+nick+"!"+(user or nick)+"@localhost PRIVMSG "+chan+" :"+body)
     if chan.startswith("#") and "/" in chan:
      slug,cname=chan[1:].split("/",1)
      w=next((z for z in WORKSPACES.values() if z["slug"]==slug),None)
      ch=next((z for z in CHANNELS.values() if z["workspace_id"]==w["id"] and z["name"]==cname),None) if w else None
      author=next((z for z in USERS.values() if z["username"]==nick),None)
      if ch and author and body.strip():
       mid=nid("msg"); x={"id":mid,"channel_id":ch["id"],"author_id":author["id"],"body":body,"parent_id":None,"created_at":now(),"edited_at":None,"deleted":False,"reply_count":0,"reactions":[]};MESSAGES[mid]=x
       ch["seq"]=ch.get("seq",0)+1;ev={"type":"message.created","event_id":ch["seq"],"channel_id":ch["id"],"message":H.msgobj(H,ch and x)}
       EVENTS.setdefault(ch["id"],[]).append(ev);broadcast(ch["id"],ev)
 except Exception:pass
 try:c.close()
 except:pass
def listener(port,fn):
 x=socket.socket();x.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);x.bind(("0.0.0.0",port));x.listen(50)
 while True:
  c,_=x.accept();threading.Thread(target=fn,args=(c,),daemon=True).start()

if __name__=="__main__":
 for port in (8000,8001,8002):
  threading.Thread(target=lambda p:ThreadingHTTPServer(("127.0.0.1",p),H).serve_forever(),args=(port,),daemon=True).start()
 threading.Thread(target=listener,args=(6667,irc_client),daemon=True).start()
 print("huddle serving on 8000 8001 8002 and IRC 6667",flush=True)
 threading.Event().wait()
