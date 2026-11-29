#!/bin/sh
set -eu
mkdir -p /app/data
redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 &
redispid=$!
pids=""
python3 /app/irc.py >/app/data/irc.log 2>&1 & pids="$pids $!"
trap 'kill $redispid $pids 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT
for n in 0 1 2; do python3 /app/server.py "$n" >/app/data/node$n.log 2>&1 & pids="$pids $!"; done
while :; do
  if ! kill -0 "$redispid" 2>/dev/null; then redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/data/redis.log 2>&1 & redispid=$!; fi
  for n in 0 1 2; do
    if ! kill -0 "$(echo "$pids" | awk -v i="$((n+2))" '{print $i}')" 2>/dev/null; then
      python3 /app/server.py "$n" >/app/data/node$n.log 2>&1 & pids="$pids $!"
    fi
  done
  sleep 1
done
