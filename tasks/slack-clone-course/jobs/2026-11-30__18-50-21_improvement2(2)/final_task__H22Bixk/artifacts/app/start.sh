#!/bin/sh
mkdir -p /app/data
start_http() {
  NODE_ID="$1" python3 /app/server.py "$2" >/tmp/huddle-node-"$1".log 2>&1 &
  echo $!
}
start_irc() {
  python3 /app/irc_gateway.py >/tmp/huddle-irc.log 2>&1 &
  echo $!
}
redis-server --daemonize yes --bind 127.0.0.1 --port 6379 >/dev/null 2>&1 || true
p0=$(start_http 0 8000)
p1=$(start_http 1 8001)
p2=$(start_http 2 8002)
pirc=$(start_irc)
trap 'kill "$p0" "$p1" "$p2" "$pirc" 2>/dev/null || true; exit 0' INT TERM EXIT
while :; do
  if ! kill -0 "$p0" 2>/dev/null; then p0=$(start_http 0 8000); fi
  if ! kill -0 "$p1" 2>/dev/null; then p1=$(start_http 1 8001); fi
  if ! kill -0 "$p2" 2>/dev/null; then p2=$(start_http 2 8002); fi
  if ! kill -0 "$pirc" 2>/dev/null; then pirc=$(start_irc); fi
  if ! redis-cli -h 127.0.0.1 -p 6379 ping >/dev/null 2>&1; then
    redis-server --daemonize yes --bind 127.0.0.1 --port 6379 >/dev/null 2>&1 || true
  fi
  sleep 1
done
