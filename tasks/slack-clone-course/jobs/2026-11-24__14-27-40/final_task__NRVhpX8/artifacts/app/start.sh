#!/bin/sh
set -u
mkdir -p /app/data
start_redis() {
  redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/app/data/redis.log 2>&1 &
  echo $! >/app/data/redis.pid
}
start_irc() {
  PORT=6667 python3 /app/irc.py >/app/data/irc.log 2>&1 &
  echo $! >/app/data/irc.pid
}
start_node() {
  p="$1"
  PORT="$p" python3 /app/server.py >/app/data/node$p.log 2>&1 &
  echo $! >/app/data/node$p.pid
}
start_redis
start_irc
start_node 8000
start_node 8001
start_node 8002
while :; do
  for f in /app/data/redis.pid /app/data/irc.pid /app/data/node8000.pid /app/data/node8001.pid /app/data/node8002.pid; do
    pidfile="$f"
    pid=$(cat "$pidfile" 2>/dev/null || echo 0)
    if ! kill -0 "$pid" 2>/dev/null; then
      case "$pidfile" in
        */redis.pid) start_redis ;;
        */irc.pid) start_irc ;;
        */node8000.pid) start_node 8000 ;;
        */node8001.pid) start_node 8001 ;;
        */node8002.pid) start_node 8002 ;;
      esac
    fi
  done
  sleep 1
done
