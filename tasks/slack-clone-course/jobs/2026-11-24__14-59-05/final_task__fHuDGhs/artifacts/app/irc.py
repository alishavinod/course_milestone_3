import asyncio,sqlite3,re,sys,time
DB='/app/data/huddle.sqlite3'
clients=[]; lock=asyncio.Lock()
def db():
 c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; return c
def send(w,s): w.write((s+'\r\n').encode())
def token_user(tok):
 c=db(); r=c.execute('select user_id from tokens where token=?',(tok,)).fetchone(); c.close(); return r['user_id'] if r else None
def lookup(name):
 if not name.startswith('#') or '/' not in name:return None
 slug,ch=name[1:].split('/',1); c=db(); r=c.execute('select c.*,w.slug,w.name workspace from channels c join workspaces w on w.id=c.workspace_id where w.slug=? and c.name=? and c.is_dm=0',(slug,ch)).fetchone(); c.close(); return r
def nick_user(nick):
 for x in clients:
  if x.get('nick')==nick:return x
 return None
async def poll(x):
 while not x['closed']:
  await asyncio.sleep(.15)
  for chan in list(x['joined']):
   r=lookup(chan)
   if not r:continue
   c=db(); rows=c.execute('select m.*,u.username from messages m join users u on u.id=m.author_id where m.channel_id=? and m.event_id>? and m.deleted=0 order by m.event_id',(r['id'],x['last'].get(r['id'],0))).fetchall(); c.close()
   for m in rows:
    x['last'][r['id']]=m['event_id']

    send(x['w'],':%s!%s@localhost PRIVMSG %s :%s'%(m['username'],m['username'],chan,m['body']))
   try: await x['w'].drain()
   except: x['closed']=True
async def handle(r,w):
 x={'w':w,'nick':None,'uid':None,'pass':None,'registered':False,'joined':set(),'last':{},'closed':False}; clients.append(x)
 send(w,'NOTICE AUTH :Huddle IRC gateway')
 task=asyncio.create_task(poll(x))
 try:
  while not x['closed']:
   line=await r.readline()
   if not line:break
   line=line.decode(errors='ignore').strip('\r\n')
   if not line:continue
   parts=line.split(' ',1); cmd=parts[0].upper(); rest=parts[1] if len(parts)>1 else ''
   args=rest.split(' :',1); vals=args[0].split() if args else []; trailing=args[1] if len(args)>1 else ''
   if cmd=='PASS':
    x['pass']=rest.strip()
    if not token_user(x['pass']): send(w,':huddle 464 * :Password incorrect')
   elif cmd=='NICK':
    nick=vals[0] if vals else ''
    if nick_user(nick) and nick_user(nick) is not x: send(w,':huddle 433 * %s :Nickname is already in use'%nick)
    else:x['nick']=nick
   elif cmd=='USER':
    if not x['uid']:x['uid']=token_user(x.get('pass',''))
    if x['uid'] and x['nick'] and not x['registered']:
     x['registered']=True
     for n,text in [('001','Welcome to Huddle'),('002','Your host is huddle'),('003','This server was created today'),('004','huddle huddle 1 2'),('005','CHANTYPES=# PREFIX=(ov)@+'),('422','MOTD File is missing')]:send(w,':huddle %s %s :%s'%(n,x['nick'],text))
     await w.drain()
   elif cmd=='PING':send(w,':huddle PONG huddle :'+(trailing or rest)); await w.drain()
   elif cmd=='PONG':pass
   elif cmd=='JOIN':
    name=(vals[0] if vals else '').strip(); ch=lookup(name)
    if not ch:send(w,':huddle 403 %s %s :No such channel'%(x['nick'] or '*',name));continue
    x['joined'].add(name); x['last'][ch['id']]=ch['id'] and 0
    send(w,':%s!%s@localhost JOIN :%s'%(x['nick'],x['nick'],name))
    c=db(); names=[u['username'] for u in c.execute('select u.username from users u join channel_members cm on cm.user_id=u.id where cm.channel_id=?',(ch['id'],))]; c.close()
    send(w,':huddle 353 %s = %s :%s'%(x['nick'],name,' '.join(names)));send(w,':huddle 366 %s %s :End of NAMES list'% (x['nick'],name)); await w.drain()
   elif cmd=='NAMES':
    name=vals[0] if vals else ''; ch=lookup(name)
    if not ch:send(w,':huddle 403 %s %s :No such channel'%(x['nick'] or '*',name))
    else:send(w,':huddle 366 %s %s :End of NAMES list'%(x['nick'],name))
   elif cmd=='PRIVMSG':
    name=vals[0] if vals else ''; body=trailing; ch=lookup(name)
    if not ch:send(w,':huddle 403 %s %s :No such channel'%(x['nick'] or '*',name));continue
    c=db(); eid=c.execute('select coalesce(max(event_id),0)+1 n from messages where channel_id=?',(ch['id'],)).fetchone()['n']; c.execute('insert into messages(channel_id,author_id,body,created_at,event_id) values(?,?,?,?,?)',(ch['id'],x['uid'],body,__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat().replace('+00:00','Z'),eid));c.commit();c.close()
   elif cmd in ('WHO','LIST','TOPIC','MODE'):send(w,':huddle 311 %s :Command accepted'%(x['nick'] or '*'))
   elif cmd=='QUIT':break
   else:send(w,':huddle 421 %s %s :Unknown command'%(x['nick'] or '*',cmd))
 finally:
  x['closed']=True
  if x in clients:clients.remove(x)
  task.cancel();w.close()
async def main():
 s=await asyncio.start_server(handle,'0.0.0.0',6667); print('irc listening',flush=True)
 async with s:await s.serve_forever()
asyncio.run(main())
