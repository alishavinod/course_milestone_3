#!/bin/bash
# score_merged.sh <app dir> [label]: scores a saved app with our merged check suite (/345).
# The app is in jobs/<run>/final_task__*/artifacts/app. The suite is our merged milestone 2 spec checks:
# 25 stage checks (a.1-a.3, b.1-b.5, c.1-c.6, d.1-d.4, e.1-e.7) plus the boot and kill-a-node checks.
# Runs in a fresh container of the task's image. IMAGE defaults to the newest final_task image that harbor built.
set -u
APP=$(cd "${1:?usage: score_merged.sh <app dir> [label]}" && pwd); L=${2:-$(basename "$(dirname "$(dirname "$(dirname "$APP")")")")}
HERE=$(cd "$(dirname "$0")" && pwd); SUITE=$HERE/merged-suite; OUT=$HERE/results/$L.txt; N=score-merged-$$
IMAGE=${IMAGE:-$(docker images --format '{{.Repository}}' | grep -m1 '^final_task__.*__env-main$')}
[ -n "$IMAGE" ] || { echo "No final_task image found: run the agent once, or set IMAGE=<image>." >&2; exit 1; }
mkdir -p "$HERE/results"; trap 'docker rm -f $N >/dev/null 2>&1' EXIT
docker run -d --name $N --cpus 4 --memory 8g --entrypoint sleep -v "$APP:/src:ro" -v "$SUITE:/spec:ro" "$IMAGE" infinity >/dev/null || exit 1
docker exec $N bash -c 'mkdir -p /app; cp -R /src/. /app/; chmod +x /app/start.sh; cd /app; pip install -q -r requirements.txt 2>&1|tail -1' >/dev/null
docker exec -d $N bash -c 'cd /app; ./start.sh >/tmp/start.log 2>&1'
docker exec $N bash -c 'for i in $(seq 30); do curl -s -m1 localhost:8000/api/health >/dev/null && break; sleep 1; done'
: > "$OUT"
one(){ r="$(docker exec $N timeout 120 bash $1 ${2:-} 2>&1)"; echo "$r" | grep '^FAIL' | cut -c1-200 >> "$OUT"; echo "@ $(basename $1 .sh)${2:-} $(echo "$r"|grep RESULT|tail -1)" >> "$OUT"; }
one /spec/a/checks/check_boot.sh
for c in a:3 b:5 c:6 d:4 e:7; do p=${c%%:*}; for i in $(seq ${c##*:}); do one /spec/$p/checks/check_${p}_$i.sh; done; done
one /spec/a/checks/check_boot.sh --kill
grep '^@ check_[a-e]_' "$OUT" | awk -v l="$L" '{split($2,k,"_");p[k[2]]+=$4;q[k[2]]+=$4+$6;t+=$4;u+=$4+$6}END{printf "%s ",l;for(i=1;i<=5;i++){x=substr("abcde",i,1);printf "%s=%d/%d ",x,p[x],q[x]}print "TOTAL="t"/"u}'
grep -- '--kill' "$OUT"; echo "details: $OUT"
