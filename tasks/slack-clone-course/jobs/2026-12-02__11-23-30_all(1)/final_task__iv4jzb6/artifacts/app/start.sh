#!/bin/sh
set -eu
mkdir -p /tmp/huddle
cleanup() {
  trap - TERM INT EXIT
  for f in /tmp/huddle/node*.pid; do
    [ -f "$f" ] || continue
    p="$(cat "$f" 2>/dev/null || true)"
    case "$p" in ''|*[!0-9]*) ;; *) kill "$p" 2>/dev/null || true ;; esac
    rm -f "$f"
  done
}
trap cleanup TERM INT EXIT
if command -v redis-server >/dev/null 2>&1; then
  if ! (ss -ltn 2>/dev/null || true) | grep -q ':6379 '; then
    redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no --daemonize yes
  fi
fi
start_node() {
  port="$1"
  f="/tmp/huddle/node${port}.pid"
  PORT="$port" python3 /app/server.py >/tmp/huddle/node${port}.log 2>&1 &
  echo "$!" >"$f"
}
for port in 8000 8001 8002; do start_node "$port"; done
python3 /app/irc.py >/tmp/huddle/irc.log 2>&1 &
echo "$!" >/tmp/huddle/irc.pid
while :; do
  if ! (ss -ltn 2>/dev/null || true) | grep -q ":6379 "; then redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no --daemonize yes || true; fi
  ip="$(cat /tmp/huddle/irc.pid 2>/dev/null || true)"
  if [ -z "$ip" ] || ! kill -0 "$ip" 2>/dev/null; then
    python3 /app/irc.py >/tmp/huddle/irc.log 2>&1 &
    echo "$!" >/tmp/huddle/irc.pid
  fi
  for port in 8000 8001 8002; do
    f="/tmp/huddle/node${port}.pid"
    p="$(cat "$f" 2>/dev/null || true)"
    if [ -z "$p" ] || ! kill -0 "$p" 2>/dev/null; then
      start_node "$port"
    fi
  done
  sleep 1
done
