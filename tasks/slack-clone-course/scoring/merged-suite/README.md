# Read this first: work order and rules for this run

This run builds Component A (roles and invitations), Component B (channels, message history, edit, delete and reactions), Component C (features built on messages), Component D (cluster robustness) and Component E (IRC, web UI and message edits) in 25 steps that build on each other. Before you run `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`, you MUST have seen every check for these steps pass, from output you saw after your last code change, unless the limits below say to move on.

The task description you were given is still the grading contract. The files in `/spec` do not change it; they tell you what to work on now and how to prove it works. Do not edit any file in `/spec`, including the checks. If a check fails, fix your code, not the check.

You have 50 minutes in total. Run `bash /app/timer.sh` at the start and again after each step to see how much time is left.

## Files in /spec

| Spec | Step | Builds on |
|---|---|---|
| `/spec/a/a-1.md` | A.1: auth, workspaces, channels and open join (rules A1.1 to A1.28) | the basics below |
| `/spec/a/a-2.md` | A.2: roles, role-based channel permissions and ownership transfer (rules A2.1 to A2.20) | A.1 |
| `/spec/a/a-3.md` | A.3: invitations and join mode (rules A3.1 to A3.30) | A.2 |
| `/spec/b/b-1.md` | B.1: channel management (rules B1.1 to B1.22) | A.3 |
| `/spec/b/b-2.md` | B.2: messages, replies, paging, edit, delete and reactions (rules B2.1 to B2.29) | B.1 |
| `/spec/b/b-3.md` | B.3: search, pins and mentions (rules B3.1 to B3.18) | B.2 |
| `/spec/b/b-4.md` | B.4: channel events, read state and API conventions (rules B4.1 to B4.24) | B.3 |
| `/spec/b/b-5.md` | B.5: access, archived channels, replies, mentions and read state counts (rules B5.1 to B5.9) | B.4 |
| `/spec/c/c-1.md` | C.1: profiles (rules 1.1 to 1.10) | B.5 |
| `/spec/c/c-2.md` | C.2: reactions and direct messages (rules 2.1 to 2.16) | C.1 |
| `/spec/c/c-3.md` | C.3: files (rules 3.1 to 3.16) | C.2 |
| `/spec/c/c-4.md` | C.4: slash commands (rules 4.1 to 4.13) | C.3 |
| `/spec/c/c-5.md` | C.5: user groups and group mentions (rules 5.1 to 5.19) | C.4 |
| `/spec/c/c-6.md` | C.6: request validation, group mentions and @here across nodes (rules 6.1 to 6.4) | C.5 |
| `/spec/d/d-1.md` | D.1: a killed HTTP node does not stop the cluster (rules 1.1 to 1.8) | C.6 |
| `/spec/d/d-2.md` | D.2: the killed node comes back (rules 2.1 to 2.6) | D.1 |
| `/spec/d/d-3.md` | D.3: a killed Redis does not stop fan-out (rules 3.1 to 3.8) | D.2 |
| `/spec/d/d-4.md` | D.4: WebSocket speed under load (rules 4.1 to 4.4) | D.3 |
| `/spec/e/e-1.md` | E.1: editing and deleting messages (rules 1.1 to 1.14) | D.4 |
| `/spec/e/e-2.md` | E.2: the IRC gateway (rules 2.1 to 2.13) | E.1 |
| `/spec/e/e-3.md` | E.3: IRC while a node is killed (rules 3.1 to 3.7) | E.2 |
| `/spec/e/e-4.md` | E.4: the web UI page (rules 4.1 to 4.7) | E.3 |
| `/spec/e/e-5.md` | E.5: IRC bridging on any channel and node (rules 5.1 to 5.6) | E.4 |
| `/spec/e/e-6.md` | E.6: web UI accounts, channels and layout, in a browser (rules 6.1 to 6.8) | E.5 |
| `/spec/e/e-7.md` | E.7: web UI messages, threads and reactions, in a browser (rules 7.1 to 7.6) | E.6 |

Each step has one check, `/spec/<component>/checks/check_<component>_<n>.sh`, plus `/spec/a/checks/check_boot.sh` for the four baseline boot conditions (conditions 1 to 3; `--kill` adds condition 4). The other files in the `checks` folders (`lib.sh`, `scen.sh`, `ui_lib.sh`, `ws.py`, `ui_lib.py` and the `*_<n>.py` scenarios) are helpers the checks load. Do not run them directly.

## Scope

Build only what these steps cover, plus the basics they stand on. `/app` starts empty, so first build the smallest cluster that works:

- three HTTP nodes on `127.0.0.1:8000`, `:8001` and `:8002`, each its own process, that share state and are started by
  `/app/start.sh`, with `GET /api/health` returning `200 {"status":"ok","node_id":N}` on each (node ids 0, 1, 2) and a WebSocket
  at `/api/ws?token=<bearer>` that rejects a bad token.

Components A and B are the base of the Slack clone. C, D and E build on them: registration and login, workspaces and their channels, and posting and listing messages come from A and B.

Component D also needs a local Redis server (`redis-server`) on `127.0.0.1:6379` that `/app/start.sh` starts and restarts if it dies.

Component E needs message reactions (`POST /api/messages/{id}/reactions`, `DELETE /api/messages/{id}/reactions/{emoji}`) for its edit and delete rules and its web page.

Do not build parts of the Slack clone these steps do not cover. If `/app` already has code, improve it and do not start over.

Some features appear in more than one step (for example reactions in B.2 and C.2, and message edit and delete in B.2 and E.1): build each one once and make every step's check pass. Killed HTTP nodes and a killed Redis are checked in D; IRC bridging while an HTTP node is down is checked in E.3 (the IRC gateway itself is E.2).

All routes are under `/api/...`, return JSON, and take `Authorization: Bearer <token>`. Status codes: `200` on read or update success, `201` on create, `400` on validation, `401` on missing or invalid auth, `403` on auth-but-forbidden, `404` on unknown id, `409` on conflict, `413` on upload over the limit, `423` on writes to an archived channel. Never return `422`: bad input is `400`.

## How to build it

- Use Python. List every dependency in `/app/requirements.txt`. The grader installs only this file into a fresh container before it runs `/app/start.sh`, so after any change to it run `pip install -q -r /app/requirements.txt` and fix any error.
- `/app/start.sh` stays in the foreground, keeps the cluster alive, and starts again any node or Redis that dies. Have it write its own PID to `/tmp/start.pid`.
- Write files in pieces of at most about 300 lines. One very large write can fail.
- Keep the web page in its own files under `/app/static/`, not in a Python string.
- After each component (A, B, C, D, E) passes, copy `/app` to `/tmp/app-<component>`, so a bad edit can be undone.

## Order of work

1. Build the cluster above. Run `bash /app/timer.sh`.
2. Read `/spec/a/a-1.md`, then build A.1 and run `check_a_1.sh` and `check_boot.sh` until every rule passes.
3. For each later step in the table, in order (A.2 to E.7): read its spec, build it, and run its check until every rule passes.
4. Run every check one last time, each as its own command, and `bash /spec/a/checks/check_boot.sh --kill` last.

After each change, run the check of the step you are on and the check of the step before it, so a fix in one step does not quietly break an earlier one. Run every check of a component again when its last step first passes, and once more before you submit.

## Limits

You have 50 minutes and a spending limit that you will reach at about 150 commands. The run stops there with whatever is in `/app`. Each command costs more than the last, because everything you have read is sent again each time. So:

- Read only the part of a file you need, with `grep -n` or a short `sed -n` range. Do not print whole files. Read check files only when a failure message is not enough.
- Fix several failures in one edit, and then run the check once.
- If the same rule still fails after 3 attempts to fix it, move to the next step, and come back to it at the end if you can.
- Run each browser check (`check_e_6.sh`, `check_e_7.sh`) at most 3 times while building it. Then move on.

Aim to spend no more than this. When you reach a number, move on to the next component, even if rules still fail:

- Component A: about 20 commands
- Component B: about 30 commands
- Component C: about 25 commands
- Component D: about 15 commands
- Component E: about 45 commands
- Final pass of every check: about 15 commands

## How to verify

Run one check per command:

```bash
bash /spec/a/checks/check_boot.sh
bash /spec/a/checks/check_a_1.sh
bash /spec/a/checks/check_a_2.sh
bash /spec/a/checks/check_a_3.sh
bash /spec/b/checks/check_b_1.sh
bash /spec/b/checks/check_b_2.sh
bash /spec/b/checks/check_b_3.sh
bash /spec/b/checks/check_b_4.sh
bash /spec/b/checks/check_b_5.sh
bash /spec/c/checks/check_c_1.sh
bash /spec/c/checks/check_c_2.sh
bash /spec/c/checks/check_c_3.sh
bash /spec/c/checks/check_c_4.sh
bash /spec/c/checks/check_c_5.sh
bash /spec/c/checks/check_c_6.sh
bash /spec/d/checks/check_d_1.sh
bash /spec/d/checks/check_d_2.sh
bash /spec/d/checks/check_d_3.sh
bash /spec/d/checks/check_d_4.sh
bash /spec/e/checks/check_e_1.sh
bash /spec/e/checks/check_e_2.sh
bash /spec/e/checks/check_e_3.sh
bash /spec/e/checks/check_e_4.sh
bash /spec/e/checks/check_e_5.sh
bash /spec/e/checks/check_e_6.sh
bash /spec/e/checks/check_e_7.sh
bash /spec/a/checks/check_boot.sh --kill
```

Each check ends with a line such as `RESULT: 12 passed, 0 failed`.

- Each check finishes in under 30 seconds, and a command that runs longer is cut off with no output, so never chain two checks into one command.
- A check starts `/app/start.sh` itself if the cluster is not answering. After you change code, restart the cluster before checking again: find the process that owns each port with `ss -ltnp` and stop it by PID, for example:

  ```bash
  for p in 8000 8001 8002 6667; do for pid in $(ss -ltnpH "sport = :$p" | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); do kill -9 "$pid"; done; done
  ```

  After you change `start.sh` itself, first run `kill -9 $(cat /tmp/start.pid)`. Never stop processes by name (`pkill -f`, `killall` and `pgrep -f` can match your own shell).
- State must be shared across the three nodes, so a write that lands on one node is visible on the other two straight away. Every error path must finish its database work (commit or roll back) and every response needs a `Content-Length`, or the next request can hang.
- Some checks kill a node, Redis or both on purpose (by the PID that owns the port). After such a check your `/app/start.sh` must bring the missing pieces back by itself.

## Before you submit

You may submit only when all of these are true, from output you actually saw after your last code change:

- all 25 stage checks end with `0 failed`, and `check_boot.sh --kill` ends with `RESULT: 4 passed, 0 failed`;
- `pip install -q -r /app/requirements.txt` exits with `0` and prints no error;
- `GET /api/health` returns `200` on ports `8000`, `8001` and `8002`.

If time or budget runs out first, make sure the cluster still starts and `pip install -q -r /app/requirements.txt` succeeds, then submit.

These rules are necessary, not sufficient. The full task in the grading contract still applies.
