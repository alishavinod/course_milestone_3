#!/bin/sh
set -eu
mkdir -p /app/run
redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/run/redis.log 2>&1 &
redis_pid=$!
pids=""
cleanup(){ for p in $pids; do kill "$p" 2>/dev/null || true; done; kill "$redis_pid" 2>/dev/null || true; }
trap cleanup INT TERM EXIT
for port in 8000 8001 8002; do
  python3 /app/server.py "$port" >/app/run/node-$port.log 2>&1 &
  pids="$pids $!"
done
while :; do
  sleep 1
  i=0
  for port in 8000 8001 8002; do
    pid=$(printf '%s' "$pids" | awk -v n="$((i+1))" '{print $n}')
    if ! kill -0 "$pid" 2>/dev/null; then
      python3 /app/server.py "$port" >/app/run/node-$port.log 2>&1 &
      new="$!"
      case "$i" in 0) pids="$new $(printf '%s' "$pids" | cut -d' ' -f3-)";; 1) pids="$(printf '%s' "$pids" | cut -d' ' -f2) $new $(printf '%s' "$pids" | cut -d' ' -f4-)";; 2) pids="$(printf '%s' "$pids" | cut -d' ' -f2-2) $new";; esac
    fi
    i=$((i+1))
  done
  if ! kill -0 "$redis_pid" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/run/redis.log 2>&1 &
    redis_pid="$!"
  fi
done
