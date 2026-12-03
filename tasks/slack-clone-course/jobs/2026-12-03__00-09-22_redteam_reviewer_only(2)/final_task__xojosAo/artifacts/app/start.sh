#!/bin/sh
run_node() { while :; do PORT="$1" NODE_ID="$2" python3 /app/server.py; sleep 1; done; }
python3 /app/irc.py & echo $! >/app/irc.pid
if command -v redis-server >/dev/null; then (while :; do redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/huddle-redis.log 2>&1; sleep 1; done) & echo $! >/app/redis-supervisor.pid; fi
run_node 8000 0 & echo $! >/app/node0.pid
run_node 8001 1 & echo $! >/app/node1.pid
run_node 8002 2 & echo $! >/app/node2.pid
wait
