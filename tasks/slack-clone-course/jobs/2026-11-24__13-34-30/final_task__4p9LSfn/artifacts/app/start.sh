#!/bin/sh
[ -f /app/data.json ] || echo '{"users":{},"tokens":{},"workspaces":{},"channels":{},"messages":{},"events":{},"files":{}}' > /app/data.json
python3 /app/app.py --irc >/tmp/huddle-irc.log 2>&1 & echo $! >/tmp/huddle-irc.pid
python3 -u /app/app.py >/tmp/huddle-8000.log 2>&1 & echo $! >/tmp/huddle-8000.pid
PORT=8001 python3 -u /app/app.py >/tmp/huddle-8001.log 2>&1 & echo $! >/tmp/huddle-8001.pid
PORT=8002 python3 -u /app/app.py >/tmp/huddle-8002.log 2>&1 & echo $! >/tmp/huddle-8002.pid
wait
