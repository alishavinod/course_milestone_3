"""ratchet: keep the best version of /app that `conform` has seen (Milestone 3, improvement 5).

Why: a long agent run edits the same files again and again, and a late edit can quietly break rules
that already worked. Nothing in the base harness notices, because the agent only looks at the check
it is working on. The ratchet remembers the best full `conform` result, keeps a copy of the code that
earned it, and tells the agent when a later change made things worse.

What it does (rules only, no model calls, no app code):
  * after every FULL `conform` run that beats the best score so far, copy /app to a snapshot folder
    outside /app (databases, logs and caches are skipped);
  * after a later full run that scores lower and loses clauses that used to pass, add a note to the
    `conform` output naming them and pointing at `ratchet-restore`;
  * `ratchet-restore` copies the best snapshot back into /app (the agent decides; nothing is automatic);
  * a submit is refused ONCE if the last full run is below the best score, with the same pointer.

State: /tmp/.mswea_ratchet.json and /tmp/.mswea_ratchet/best/ (never in /app).
Turned on by the harness (environment `ratchet: true`, needs `conform: true`).
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path

ENABLED = False  # set by the harness (LocalEnvironment) when `ratchet: true`
APP_DIR = Path(os.getenv("MSWEA_APP_DIR", "/app"))
STATE_DIR = Path(os.getenv("MSWEA_STATE_DIR", "/tmp"))
STATE = STATE_DIR / ".mswea_ratchet.json"
SNAP = STATE_DIR / ".mswea_ratchet" / "best"
COMMAND_PATH = Path("/usr/local/bin/ratchet-restore")
LOG_PATH = Path(os.getenv("RATCHET_LOG", "/logs/agent/ratchet.jsonl"))
REGRESS_MIN = int(os.getenv("RATCHET_REGRESS_MIN", "2"))  # clauses that must be lost before the agent is told
SKIP_DIRS = {"__pycache__", ".git", "node_modules", ".venv", "venv"}
SKIP_SUFFIXES = (".db", ".db-shm", ".db-wal", ".sqlite", ".sqlite3", ".log", ".pyc", ".lock", ".pid")
SKIP_NAMES = {"data.json"}  # run-time data of some apps, not code


def _skip(name):
    return name in SKIP_NAMES or name.endswith(SKIP_SUFFIXES)


def enabled():
    """True in the harness process (ENABLED) and in the separate `conform` process (flag file written by turn_on)."""
    return ENABLED or bool(load().get("on"))


def turn_on():
    global ENABLED
    ENABLED = True
    st = load()
    st["on"] = True
    save(st)


def load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save(st):
    try:
        STATE.write_text(json.dumps(st))
    except OSError:
        pass


def _log(event, **kw):
    try:
        if LOG_PATH.parent.is_dir():
            with LOG_PATH.open("a") as f:
                f.write(json.dumps({"ts": round(time.time()), "event": event, **kw}) + "\n")
    except OSError:
        pass


def _copy_code(src, dst):
    """Copy source files only (no databases, logs, caches). Returns the number of files."""
    n = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = Path(root).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for fn in files:
            if _skip(fn):
                continue
            try:
                shutil.copy2(Path(root) / fn, dst / rel / fn)
                n += 1
            except OSError:
                pass
    return n


def snapshot():
    tmp = SNAP.parent / "best.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    n = _copy_code(APP_DIR, tmp)
    shutil.rmtree(SNAP, ignore_errors=True)
    tmp.rename(SNAP)
    return n


def restore():
    """Put the best snapshot back into /app. Returns a message."""
    st = load()
    if not SNAP.is_dir() or not st.get("best"):
        return "ratchet: there is no snapshot yet (it is made after a full `conform` run that beats the earlier best)."
    for root, dirs, files in os.walk(APP_DIR, topdown=True):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in files:
            if _skip(fn):
                continue
            try:
                (Path(root) / fn).unlink()
            except OSError:
                pass
    n = _copy_code(SNAP, APP_DIR)
    _log("restore", best=st["best"], files=n)
    return (f"ratchet: restored {n} file(s) from the best version ({st['best']}/{st.get('total')} clauses passed, "
            f"saved {int(time.time() - st.get('ts', time.time()))} s ago). Databases and logs were not touched.\n"
            "Restart the cluster, run `conform`, then continue from there.")


def after_conform(res):
    """Called for every FULL conform run. Returns a note for the agent, or None."""
    if not enabled() or res.get("unreachable"):
        return None
    ok = sorted(r["id"] for r in res["results"] if r["ok"])
    passed, total = res["passed"], res["total"]
    st = load()
    best, best_ok = st.get("best", -1), set(st.get("best_ok", []))
    if passed > best:
        try:
            n = snapshot()
        except OSError as e:
            _log("snapshot failed", error=str(e))
            return None
        save({**st, "best": passed, "total": total, "best_ok": ok, "ts": time.time(), "blocks": 0})
        _log("snapshot", passed=passed, total=total, files=n)
        return f"ratchet: new best {passed}/{total}; this version of /app is saved."
    lost = sorted(best_ok - set(ok))
    if passed < best and len(lost) >= REGRESS_MIN:
        _log("regression", passed=passed, best=best, lost=lost)
        return (f"ratchet: REGRESSION. Best so far was {best}/{total}, this run is {passed}/{total}. "
                f"These checks passed before and fail now: {', '.join(lost[:12])}"
                f"{' ...' if len(lost) > 12 else ''}.\n"
                "Your latest changes broke them. Fix them (compare with what you changed), or run `ratchet-restore` "
                "to put the best version back into /app.")
    return None


def check_submit(last_passed, elapsed_min, allow_after_min):
    """Refusal text (once), or None. last_passed = score of the last full conform run."""
    if not enabled():
        return None
    st = load()
    if not st.get("best") or st.get("blocks", 0) >= 1 or elapsed_min >= allow_after_min:
        return None
    if last_passed is None or last_passed >= st["best"]:
        return None
    st["blocks"] = st.get("blocks", 0) + 1
    save(st)
    _log("submit blocked", last=last_passed, best=st["best"])
    return (f"SUBMIT BLOCKED by ratchet: the last full `conform` run scored {last_passed}/{st['total']}, but an earlier "
            f"version of /app scored {st['best']}/{st['total']}. Either fix what broke (run `conform` to see it) or run "
            "`ratchet-restore` to put the best version back, restart the cluster, run `conform`, and submit again. "
            "This block happens once.")


def install():
    try:
        COMMAND_PATH.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{Path(__file__).resolve()}" "$@"\n')
        COMMAND_PATH.chmod(0o755)
    except OSError:
        pass


def main():
    global ENABLED
    ENABLED = True
    print(restore())
    return 0


if __name__ == "__main__":
    sys.exit(main())