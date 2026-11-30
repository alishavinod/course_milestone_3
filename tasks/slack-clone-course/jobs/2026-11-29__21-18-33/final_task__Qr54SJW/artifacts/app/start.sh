#!/bin/sh
set -eu
BASE=/app/data
mkdir -p "$BASE"
pids=""
cleanup() {
  for f in "$BASE"/node-*.pid "$BASE/redis.pid" "$BASE/irc.pid"; do
    [ -f "$f" ] || continue
    p=$(cat "$f" 2>/dev/null || true)
    case "$p" in ''|*[!0-9]*) continue;; esac
    kill "$p" 2>/dev/null || true
    rm -f "$f"
  done
  exit 0
}
trap cleanup INT TERM EXIT
start_redis() {
  if [ -f "$BASE/redis.pid" ] && kill -0 "$(cat "$BASE/redis.pid" 2>/dev/null)" 2>/dev/null; then return; fi
  rm -f "$BASE/redis.pid"
  if command -v redis-server >/dev/null 2>&1; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >"$BASE/redis.log" 2>&1 &
    echo $! >"$BASE/redis.pid"
  fi
}
start_node() {
  port="$1"
  pidfile="$BASE/node-$port.pid"
  if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile" 2>/dev/null)" 2>/dev/null; then return; fi
  rm -f "$pidfile"
  PORT="$port" python3 /app/server.py >"$BASE/node-$port.log" 2>&1 &
  echo $! >"$pidfile"
}
start_redis
start_node 8000
start_node 8001
start_node 8002
start_irc() { if [ -f "$BASE/irc.pid" ] && kill -0 "$(cat "$BASE/irc.pid" 2>/dev/null)" 2>/dev/null; then return; fi; python3 /app/irc.py >"$BASE/irc.log" 2>&1 & echo $! >"$BASE/irc.pid"; }
start_irc
while :; do
  start_redis
  start_node 8000
  start_node 8001
  start_node 8002
  start_irc
  sleep 1
done
