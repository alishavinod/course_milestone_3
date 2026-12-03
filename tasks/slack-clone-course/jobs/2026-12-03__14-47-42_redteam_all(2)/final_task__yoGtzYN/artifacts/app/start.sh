#!/bin/sh
set -eu
cd /app
mkdir -p /app/run
redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no --daemonize yes >/app/run/redis.log 2>&1 || true
pids=""
python3 /app/irc.py >"/app/run/irc.log" 2>&1 &
pids="$pids $!"
cleanup() {
  for p in $pids; do kill "$p" 2>/dev/null || true; done
  exit 0
}
trap cleanup INT TERM EXIT
for port in 8000 8001 8002; do
  PORT="$port" python3 /app/server.py >"/app/run/http-$port.log" 2>&1 &
  pids="$pids $!"
done
while :; do
  if ! ss -ltn 2>/dev/null | grep -q '127.0.0.1:6379'; then
    redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no --daemonize yes >/app/run/redis.log 2>&1 || true
  fi
  for port in 8000 8001 8002; do
    if ! ss -ltn 2>/dev/null | grep -q "127.0.0.1:$port"; then
      PORT="$port" python3 /app/server.py >"/app/run/http-$port.log" 2>&1 &
      pids="$pids $!"
    fi
  done
  sleep 1
done
