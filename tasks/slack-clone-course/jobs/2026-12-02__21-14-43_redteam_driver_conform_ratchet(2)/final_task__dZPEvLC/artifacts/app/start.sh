#!/bin/sh
set -eu
mkdir -p /app/data
redis_pid=
children=""
cleanup() {
  for p in $children; do kill "$p" 2>/dev/null || true; done
  [ -n "${redis_pid}" ] && kill "$redis_pid" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT
if ! ss -ltn 2>/dev/null | grep -q ':6379 '; then
  redis-server --bind 127.0.0.1 --port 6379 --dir /app/data --dbfilename redis.rdb --save "" --appendonly no >/app/data/redis.log 2>&1 &
  redis_pid=$!
fi
for port in 8000 8001 8002; do
  PORT=$port python3 /app/server.py >/app/data/node-$port.log 2>&1 &
  children="$children $!"
done
while :; do
  sleep 1
  newchildren=""
  i=0
  for port in 8000 8001 8002; do
    set -- $children
    pid=""
    [ "$i" -eq 0 ] && pid="${1:-}"
    [ "$i" -eq 1 ] && pid="${2:-}"
    [ "$i" -eq 2 ] && pid="${3:-}"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      newchildren="$newchildren $pid"
    else
      PORT=$port python3 /app/server.py >/app/data/node-$port.log 2>&1 &
      newchildren="$newchildren $!"
    fi
    i=$((i+1))
  done
  children="$newchildren"
  if [ -n "${redis_pid}" ] && ! kill -0 "$redis_pid" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --dir /app/data --dbfilename redis.rdb --save "" --appendonly no >/app/data/redis.log 2>&1 &
    redis_pid=$!
  fi
done
