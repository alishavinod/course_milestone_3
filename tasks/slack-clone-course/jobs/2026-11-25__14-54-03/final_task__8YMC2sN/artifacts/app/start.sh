#!/bin/sh
set -eu
mkdir -p /app
p0=; p1=; p2=; pr=; pi=
cleanup() {
  for p in "$p0" "$p1" "$p2" "$pr" "$pi"; do
    [ -n "$p" ] && kill "$p" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup TERM INT EXIT
launch_irc() {
  if [ -z "$pi" ] || ! kill -0 "$pi" 2>/dev/null; then
    IRC_ONLY=1 python3 /app/server.py >>/tmp/huddle-irc.log 2>&1 &
    pi=$!
  fi
}
launch_http() {
  n="$1"
  eval "p=\${p$n:-}"
  if [ -z "$p" ] || ! kill -0 "$p" 2>/dev/null; then
    PORT=$((8000+n)) python3 /app/server.py >>"/tmp/huddle-$n.log" 2>&1 &
    eval "p$n=$!"
  fi
}
launch_redis() {
  if [ -z "$pr" ] || ! kill -0 "$pr" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/huddle-redis.log 2>&1 &
    pr=$!
  fi
}
while :; do
  launch_redis
  launch_irc
  launch_http 0
  launch_http 1
  launch_http 2
  sleep 1
done
