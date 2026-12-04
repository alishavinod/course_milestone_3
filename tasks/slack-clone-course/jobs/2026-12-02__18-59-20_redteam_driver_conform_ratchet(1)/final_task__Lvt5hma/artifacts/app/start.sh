#!/bin/sh
set -eu
mkdir -p /app
if [ -f /app/irc.pid ] && kill -0 "$(cat /app/irc.pid)" 2>/dev/null; then :; else python3 /app/irc.py >/app/irc.log 2>&1 & echo $! >/app/irc.pid; fi
while :; do
  if [ -f /app/redis.pid ] && kill -0 "$(cat /app/redis.pid)" 2>/dev/null; then :; else
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/redis.log 2>&1 &
    echo $! >/app/redis.pid
  fi
  p=8000
  while [ "$p" -le 8002 ]; do
    n=$((p-8000))
    if [ -f "/app/node$n.pid" ] && kill -0 "$(cat "/app/node$n.pid")" 2>/dev/null; then :; else
      NODE_ID="$n" PORT="$p" python3 /app/server.py >"/app/node$n.log" 2>&1 &
      echo $! >"/app/node$n.pid"
    fi
    p=$((p+1))
  done
  sleep 1
done
