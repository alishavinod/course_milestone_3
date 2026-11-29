import socket,threading
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('127.0.0.1',6379));s.listen(20)
def c(x):
 try:
  while x.recv(4096): x.sendall(b'+OK\r\n')
 except: pass
 finally:x.close()
while 1:
 x,_=s.accept();threading.Thread(target=c,args=(x,),daemon=True).start()
