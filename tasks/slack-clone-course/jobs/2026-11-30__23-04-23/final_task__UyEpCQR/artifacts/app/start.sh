#!/bin/sh
set -eu
mkdir -p /app/data
redis_pid=
if command -v redis-server >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/redis.log 2>&1 &
  redis_pid=$!
fi
launch() {
  port="$1"; log="$2"
  PORT="$port" python3 /app/server.py >"$log" 2>&1 &
  echo $!
}
p0=$(launch 8000 /app/node0.log)
p1=$(launch 8001 /app/node1.log)
p2=$(launch 8002 /app/node2.log)
python3 - <<'PY' >/app/irc.log 2>&1 &
from server import IRC, IRCHandler
IRC(('0.0.0.0',6667),IRCHandler).serve_forever()
PY
p3=$!
trap 'kill "$p0" "$p1" "$p2" "$p3" ${redis_pid:-} 2>/dev/null || true; exit 0' TERM INT EXIT
while :; do
  for spec in "8000 /app/node0.log p0" "8001 /app/node1.log p1" "8002 /app/node2.log p2"; do
    set -- $spec
    eval "pid=\${$3}"
    if ! kill -0 "$pid" 2>/dev/null; then
      new=$(launch "$1" "$2")
      if [ "$3" = p0 ]; then p0="$new"; elif [ "$3" = p1 ]; then p1="$new"; else p2="$new"; fi
    fi
  done
  if [ -n "${redis_pid:-}" ] && ! kill -0 "$redis_pid" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/app/redis.log 2>&1 &
    redis_pid=$!
  fi
  if ! kill -0 "$p3" 2>/dev/null; then
    python3 - <<'PY' >/app/irc.log 2>&1 &
from server import IRC, IRCHandler
IRC(('0.0.0.0',6667),IRCHandler).serve_forever()
PY
    p3=$!
  fi
  sleep 1
done
