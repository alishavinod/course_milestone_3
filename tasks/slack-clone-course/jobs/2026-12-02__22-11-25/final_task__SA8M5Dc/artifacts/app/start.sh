#!/bin/sh
mkdir -p /app
[ -f /app/data.json ] || echo '{"users":{},"tokens":{},"workspaces":{},"channels":{},"messages":{},"reactions":{},"pins":{},"files":{}}' > /app/data.json
pids=""
cleanup() { for p in $pids; do kill "$p" 2>/dev/null || true; done; exit 0; }
trap cleanup TERM INT
launch() {
  case "$1" in
    8000|8001|8002) PORT="$1" python3 /app/server.py >/tmp/huddle-$1.log 2>&1 & ;;
    6667) python3 /app/irc.py >/tmp/huddle-6667.log 2>&1 & ;;
  esac
  eval "pid_$1=$!"
  pids="$pids $!"
}
launch 6667; launch 8000; launch 8001; launch 8002
while :; do
  for port in 6667 8000 8001 8002; do
    eval "pid=\${pid_$port}"
    if ! kill -0 "$pid" 2>/dev/null; then
      launch "$port"
    fi
  done
  sleep 1
done
