#!/bin/sh
set -u
mkdir -p /app/data
alive_port() { ss -ltn 2>/dev/null | awk -v p=":$1" '$4 ~ p"$" {ok=1} END{exit !ok}'; }
spawn() {
 name="$1"; port="$2"; shift 2
 if ! alive_port "$port"; then
   [ -f "/app/data/$name.pid" ] && kill -9 "$(cat "/app/data/$name.pid")" 2>/dev/null || true
   "$@" >>/app/data/start.log 2>&1 & echo $! >"/app/data/$name.pid"
 fi
}
trap 'for f in /app/data/node*.pid /app/data/irc.pid /app/data/redis.pid; do [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null || true; done; exit 0' INT TERM
while :; do
 spawn redis 6379 redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no
 spawn node0 8000 env NODE_ID=0 python3 /app/server.py 8000
 spawn node1 8001 env NODE_ID=1 python3 /app/server.py 8001
 spawn node2 8002 env NODE_ID=2 python3 /app/server.py 8002
 spawn irc 6667 python3 /app/server.py irc
 sleep 1
done
