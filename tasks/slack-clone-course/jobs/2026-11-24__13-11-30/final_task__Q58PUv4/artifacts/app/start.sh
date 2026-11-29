#!/bin/sh
mkdir -p /app
[ -f /app/state.json ] || echo '{"users":{},"tokens":{},"workspaces":{},"channels":{},"messages":{},"events":{},"reactions":{},"files":{}}' > /app/state.json
python3 -u /app/app.py &
P1=$!; PORT=8001 python3 -u /app/app.py & P2=$!; PORT=8002 python3 -u /app/app.py & P3=$!
trap 'kill $P1 $P2 $P3 2>/dev/null' TERM INT EXIT
wait
