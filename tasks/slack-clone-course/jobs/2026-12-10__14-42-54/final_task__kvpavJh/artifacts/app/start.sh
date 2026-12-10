#!/bin/sh
set -eu
mkdir -p /app/data
if command -v redis-server >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/app/data/redis.log 2>&1 &
  echo $! >/app/data/redis.pid
fi
python3 /app/irc.py >/app/data/irc.log 2>&1 &
echo $! >/app/data/irc.pid
for p in 8000 8001 8002; do
  HUDDLE_PORT=$p HUDDLE_DB=/app/data/huddle.db python3 /app/server.py >/app/data/node-$p.log 2>&1 &
  echo $! >/app/data/node-$p.pid
done
trap 'for f in /app/data/node-*.pid /app/data/redis.pid /app/data/irc.pid; do [ -f "$f" ] && kill "$(cat "$f")" 2>/dev/null || true; done; exit 0' INT TERM EXIT
while :; do
  for p in 8000 8001 8002; do
    if ! kill -0 "$(cat /app/data/node-$p.pid 2>/dev/null || echo 0)" 2>/dev/null; then
      HUDDLE_PORT=$p HUDDLE_DB=/app/data/huddle.db python3 /app/server.py >/app/data/node-$p.log 2>&1 &
      echo $! >/app/data/node-$p.pid
    fi
  done
  if command -v redis-server >/dev/null 2>&1 && ! kill -0 "$(cat /app/data/redis.pid 2>/dev/null || echo 0)" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/app/data/redis.log 2>&1 &
    echo $! >/app/data/redis.pid
  fi
  sleep 1
done
