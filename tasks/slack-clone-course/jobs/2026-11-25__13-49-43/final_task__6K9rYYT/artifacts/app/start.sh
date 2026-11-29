#!/bin/sh
set -eu
python3 - <<'PY'
import sys
sys.path.insert(0,'/app')
from server import init
init()
PY
kids=""
cleanup() {
  for p in $kids; do kill "$p" 2>/dev/null || true; done
  exit 0
}
trap cleanup INT TERM EXIT
run_http() {
  n="$1"
  while :; do
    NODE_ID="$n" PORT="$((8000+n))" python3 /app/server.py &
    p=$!; echo "$p" > "/app/node$n.pid"; kids="$kids $p"
    wait "$p" || true
    sleep 1
  done
}
python3 /app/fakeredis.py & redis_pid=$!; echo "$redis_pid" > /app/redis.pid; kids="$kids $redis_pid"
python3 /app/irc.py & irc_pid=$!; echo "$irc_pid" > /app/irc.pid; kids="$kids $irc_pid"
run_http 0 & h0=$!
run_http 1 & h1=$!
run_http 2 & h2=$!
kids="$kids $h0 $h1 $h2"
wait
