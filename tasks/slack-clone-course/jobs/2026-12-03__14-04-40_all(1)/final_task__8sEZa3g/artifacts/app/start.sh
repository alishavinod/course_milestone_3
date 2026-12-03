#!/bin/sh
set -eu
mkdir -p /app/data
redis_pid=
node0_pid=
node1_pid=
node2_pid=
cleanup() {
  for p in "$redis_pid" "$node0_pid" "$node1_pid" "$node2_pid"; do
    if [ -n "$p" ]; then kill "$p" 2>/dev/null || true; fi
  done
  exit 0
}
trap cleanup INT TERM
start_redis() {
  redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/app/data/redis.log 2>&1 &
  redis_pid=$!
}
start_node() {
  n="$1"
  port=$((8000+n))
  NODE_ID="$n" PORT="$port" python3 /app/server.py >/app/data/node-$n.log 2>&1 &
  case "$n" in
    0) node0_pid=$! ;;
    1) node1_pid=$! ;;
    2) node2_pid=$! ;;
  esac
}
start_redis
start_node 0
start_node 1
start_node 2
while :; do
  if ! kill -0 "$redis_pid" 2>/dev/null; then start_redis; fi
  if ! kill -0 "$node0_pid" 2>/dev/null; then start_node 0; fi
  if ! kill -0 "$node1_pid" 2>/dev/null; then start_node 1; fi
  if ! kill -0 "$node2_pid" 2>/dev/null; then start_node 2; fi
  sleep 1
done
