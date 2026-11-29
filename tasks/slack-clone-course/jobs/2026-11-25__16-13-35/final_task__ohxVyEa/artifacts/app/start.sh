#!/bin/sh
set -eu
mkdir -p /app/data /tmp/huddle
cleanup() {
  for f in /tmp/huddle/node0.pid /tmp/huddle/node1.pid /tmp/huddle/node2.pid /tmp/huddle/irc.pid /tmp/huddle/redis.pid; do
    if [ -f "$f" ]; then
      p=$(cat "$f" 2>/dev/null || echo 0)
      kill "$p" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT INT TERM
start_node() {
  n="$1"
  python3 /app/server.py "$n" >>"/tmp/huddle/node$n.log" 2>&1 &
  echo $! >"/tmp/huddle/node$n.pid"
}
start_irc() {
  python3 /app/irc_gateway.py >>/tmp/huddle/irc.log 2>&1 &
  echo $! >/tmp/huddle/irc.pid
}
start_redis() {
  redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >>/tmp/huddle/redis.log 2>&1 &
  echo $! >/tmp/huddle/redis.pid
}
port_up() {
  port="$1"
  ss -ltn "sport = :$port" 2>/dev/null | grep -q "LISTEN"
}
for n in 0 1 2; do
  port=$((8000+n))
  if ! port_up "$port"; then start_node "$n"; fi
done
if ! port_up 6667; then start_irc; fi
if ! port_up 6379; then start_redis; fi
while :; do
  for n in 0 1 2; do
    port=$((8000+n))
    if ! port_up "$port"; then start_node "$n"; fi
  done
  if ! port_up 6667; then start_irc; fi
  if ! port_up 6379; then start_redis; fi
  sleep 1
done
