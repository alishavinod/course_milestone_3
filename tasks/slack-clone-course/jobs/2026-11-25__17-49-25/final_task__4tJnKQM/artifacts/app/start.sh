#!/bin/sh
set -eu
mkdir -p /app/data
pids=""
if command -v redis-server >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/tmp/huddle-redis.log 2>&1 &
  redis_pid=$!; pids="$pids $redis_pid"
fi
PORT=6667 python3 /app/irc.py & pids="$pids $!"
cleanup(){ for p in $pids; do kill "$p" 2>/dev/null || true; done; }
trap cleanup TERM INT EXIT
for i in 0 1 2; do PORT=$((8000+i)) NODE_ID=$i python3 /app/server.py & pids="$pids $!"; done
while :; do
  if command -v redis-server >/dev/null 2>&1 && ! (ss -ltn 2>/dev/null | grep -q ":6379 "); then
    redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/tmp/huddle-redis.log 2>&1 &
    pids="$pids $!"
  fi
  for i in 0 1 2; do
    port=$((8000+i))
    if ! (ss -ltn 2>/dev/null | grep -q ":$port "); then PORT=$port NODE_ID=$i python3 /app/server.py & pids="$pids $!"; fi
  done
  sleep 2
done
