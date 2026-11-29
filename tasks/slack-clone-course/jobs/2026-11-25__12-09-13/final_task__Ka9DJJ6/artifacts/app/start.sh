#!/bin/sh
set -eu
redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --pidfile /tmp/huddle-redis.pid --logfile /tmp/huddle-redis.log
(
  while :; do
    if ! kill -0 "$(cat /tmp/huddle-redis.pid 2>/dev/null || echo 0)" 2>/dev/null; then
      redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --pidfile /tmp/huddle-redis.pid --logfile /tmp/huddle-redis.log
    fi
    sleep 1
  done
) &
watchdog=$!
trap 'kill "$watchdog" 2>/dev/null || true' EXIT INT TERM
exec python3 /app/app.py
