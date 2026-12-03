#!/bin/sh
set -eu
mkdir -p /app/run
if ! ss -ltn 2>/dev/null | grep -q ':6379 '; then
  redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no --daemonize yes >/app/run/redis.log 2>&1 || true
fi
pids=""
trap 'for p in $pids; do kill "$p" 2>/dev/null || true; done; exit 0' INT TERM EXIT
PORT=6667 python3 /app/irc.py &
  pids="$pids $!"
for port in 8000 8001 8002; do
  PORT="$port" python3 /app/server.py &
  pids="$pids $!"
done
while :; do
  if ! ss -ltn 2>/dev/null | grep -q ':6379 '; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no --daemonize yes >/app/run/redis.log 2>&1 || true
  fi
  if ! ss -ltn 2>/dev/null | grep -q ':6667 '; then
    python3 /app/irc.py >/app/run/irc.log 2>&1 &
    pids="$pids $!"
  fi
  for port in 8000 8001 8002; do
    found=""
    for p in $pids; do
      if kill -0 "$p" 2>/dev/null; then found="$found $p"; fi
    done
    pids="$found"
    if ! curl -sf --max-time 1 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
      PORT="$port" python3 /app/server.py &
      pids="$pids $!"
    fi
  done
  sleep 1
done
