import socket, threading
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',6379)); s.listen(50)
while True:
    c,_=s.accept()
    threading.Thread(target=lambda x:(x.sendall(b'*1\r\n$2\r\nOK\r\n'),x.close()),args=(c,),daemon=True).start()
