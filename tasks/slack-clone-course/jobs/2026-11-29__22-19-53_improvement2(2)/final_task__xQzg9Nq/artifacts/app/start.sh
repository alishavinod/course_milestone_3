#!/bin/sh
set -eu
mkdir -p /app/data
pids=""
cleanup() { for p in $pids; do kill "$p" 2>/dev/null || true; done; wait 2>/dev/null || true; }
trap cleanup INT TERM EXIT
if command -v redis-server >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 &
  pids="$pids $!"
fi
for port in 8000 8001 8002; do
  python3 /app/server.py "$port" >/app/data/node-$port.log 2>&1 &
  pids="$pids $!"
done
python3 /app/irc.py >/app/data/irc.log 2>&1 &
pids="$pids $!"
while :; do
  alive=""
  for p in $pids; do
    if kill -0 "$p" 2>/dev/null; then alive="$alive $p"; fi
  done
  pids="$alive"
  if command -v redis-server >/dev/null 2>&1 && ! (ss -ltn 2>/dev/null | grep -q ':6379 '); then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 &
    pids="$pids $!"
  fi
  for port in 8000 8001 8002; do
    if ! (ss -ltn 2>/dev/null | grep -q ":$port "); then
      python3 /app/server.py "$port" >/app/data/node-$port.log 2>&1 &
      pids="$pids $!"
    fi
  done
  sleep 1
done
