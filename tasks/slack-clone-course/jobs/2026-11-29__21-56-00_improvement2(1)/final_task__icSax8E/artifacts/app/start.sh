#!/bin/sh
set -eu
mkdir -p /app/data
pids=""
cleanup(){ for p in $pids; do kill "$p" 2>/dev/null || true; done; exit 0; }
trap cleanup INT TERM
if command -v redis-server >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 &
  rp=$!
else
  python3 /app/redis_stub.py >/app/data/redis.log 2>&1 &
  rp=$!
fi
pids="$rp"
for port in 8000 8001 8002; do
  python3 /app/server.py "$port" >/app/data/node-$port.log 2>&1 &
  pids="$pids $!"
done
python3 /app/irc_server.py >/app/data/irc.log 2>&1 &
pids="$pids $!"
while :; do
  sleep 1
  for port in 8000 8001 8002; do
    if ! curl -sf "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
      python3 /app/server.py "$port" >/app/data/node-$port.log 2>&1 &
      pids="$pids $!"
    fi
  done
  if ! kill -0 "$rp" 2>/dev/null; then
    if command -v redis-server >/dev/null 2>&1; then redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 &
    else python3 /app/redis_stub.py >/app/data/redis.log 2>&1 &
    fi
    rp=$!; pids="$pids $rp"
  fi
done
