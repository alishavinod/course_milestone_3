import socket,threading,json,time,uuid,os
DB='/app/data.json'
def load():
 try:
  with open(DB) as f:return json.load(f)
 except:return {}
def save(d):
 tmp=DB+'.irc.tmp'
 with open(tmp,'w') as f:json.dump(d,f)
 os.replace(tmp,DB)
def send(c,s): c.sendall((s+'\r\n').encode())
def find_channel(name,d):
 if not name.startswith('#') or '/' not in name:return None
 slug,n=name[1:].split('/',1)
 for w in d.get('workspaces',{}).values():
  if w.get('slug')==slug:
   for ch in d.get('channels',{}).values():
    if ch.get('workspace_id')==w.get('id') and ch.get('name')==n:return ch
 return None
def client(c):
 c.settimeout(.5);buf=b'';nick='*';user='';passed=False;registered=False;joined={};seen={}
 def register():
  nonlocal registered
  if passed and nick!='*' and user and not registered:
   registered=True
   for n in range(1,6):
    c.sendall((':huddle %03d %s :Welcome\r\n'%(n,nick)).encode());time.sleep(0.01)
   c.sendall((':huddle 422 %s :MOTD File is missing\r\n'%nick).encode())
 try:
  while True:
   d=load()
   for name,ch in list(joined.items()):
    if name.startswith('_'):continue
    for m in sorted([x for x in d.get('messages',{}).values() if x.get('channel_id')==ch['id'] and x.get('event_id',0)>seen.get(ch['id'],0)],key=lambda x:x.get('event_id',0)):
     seen[ch['id']]=m.get('event_id',0)
     if m.get('author_id')!=user:send(c,':web!web@localhost PRIVMSG %s :%s'%(name,m.get('body','')))
   try:z=c.recv(4096)
   except socket.timeout:continue
   if not z:break
   buf+=z
   while b'\n' in buf:
    line,buf=buf.split(b'\n',1);line=line.decode(errors='ignore').strip('\r')
    if not line:continue
    parts=line.split(' ',2);cmd=parts[0].upper();args=parts[1:]
    if cmd=='PASS':
     passed=bool(d.get('tokens',{}).get(args[0] if args else ''))
     if not passed:send(c,':huddle 464 * :Password incorrect')
     register()
    elif cmd=='NICK':
     if args:nick=args[0]
     register()
    elif cmd=='USER':
     if args:user=args[0]
     register()
    elif cmd=='PING':send(c,':huddle PONG :huddle')
    elif cmd=='QUIT':return
    elif cmd=='JOIN':
     name=args[0] if args else '';ch=find_channel(name,d)
     if not ch:send(c,':huddle 403 %s %s :No such channel'%(nick,name))
     else:
      joined[name]=ch;seen[ch['id']]=ch.get('seq',0)
      send(c,':%s!%s@localhost JOIN %s'%(nick,user,name));send(c,':huddle 353 %s = %s :%s'%(nick,name,nick));send(c,':huddle 366 %s %s :End of /NAMES list'%(nick,name))
    elif cmd=='PRIVMSG' and len(parts)>2:
     name=parts[1];body=parts[2].lstrip(':');ch=joined.get(name) or find_channel(name,d)
     if ch:
      ch['seq']=ch.get('seq',0)+1;mid=str(uuid.uuid4());d.setdefault('messages',{})[mid]={'id':mid,'channel_id':ch['id'],'author_id':user,'body':body,'parent_id':None,'created_at':time.strftime('%Y-%m-%dT%H:%M:%S.000Z'),'mentions':[],'file_ids':[],'reactions':{},'event_id':ch['seq']};save(d)
    elif cmd=='NAMES':
     name=args[0] if args else '*';send(c,':huddle 353 %s = %s :%s'%(nick,name,nick));send(c,':huddle 366 %s %s :End of /NAMES list'%(nick,name))
    elif cmd=='WHO':send(c,':huddle 315 %s %s :End of /WHO list'%(nick,args[0] if args else '*'))
    elif cmd=='LIST':send(c,':huddle 323 %s :End of /LIST'%nick)
    elif cmd=='TOPIC':send(c,':huddle 331 %s %s :No topic is set'%(nick,args[0] if args else '*'))
    elif cmd=='MODE':send(c,':huddle 324 %s %s +'%(nick,args[0] if args else '*'))
 except Exception:pass
 finally:c.close()
def main():
 s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('0.0.0.0',6667));s.listen(100)
 while True:
  c,_=s.accept();threading.Thread(target=client,args=(c,),daemon=True).start()
if __name__=='__main__':main()
