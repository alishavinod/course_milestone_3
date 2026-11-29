"""Submit guard: tests the running app when the agent submits, and refuses the submit if a test fails.

Every test is derived from the task description only. It observes the app from outside (HTTP, WebSocket,
IRC, Redis, SIGKILL by port owner) and contains no app code. Standard library only. Linux only (/proc).
"""

import ast
import base64
import json
import os
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

APP = Path("/app")
PORTS = (8000, 8001, 8002)
IRC_PORT, REDIS_PORT = 6667, 6379
NODE_RETURN_SECONDS = 60  # from the task description
REDIS_RETURN_SECONDS = 20  # the task gives no number for the respawn itself
REFUSAL_SPACING_SECONDS = 60  # resubmitting at once does not use up the refusal limit
HARD_REFUSAL_LIMIT = 15
REDIS_OUTAGE_SECONDS = 5  # from the task description
INSTALL_TIMEOUT = 120


class Failed(Exception):
    """A test failed. The message is shown to the agent."""


class Inconclusive(Exception):
    """A test could not be decided (for example no network). It never blocks a submit."""


def need(ok, message):
    if not ok:
        raise Failed(message)


# ---------- HTTP ----------
def api(method, port, path, body=None, token=None, timeout=5):
    """Returns (status, json-or-None). Status 0 means no answer."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method, data=None if body is None else json.dumps(body).encode()
    )
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception:
        return 0, None
    try:
        return status, json.loads(raw)
    except Exception:
        return status, None


def healthy(port):
    status, body = api("GET", port, "/api/health", timeout=2)
    return status == 200 and isinstance(body, dict) and body.get("status") == "ok" and body.get("node_id") == port - 8000


def wait_until(fn, seconds, step=0.25):
    end = time.time() + seconds
    while True:
        if fn():
            return True
        if time.time() >= end:
            return False
        time.sleep(step)


# ---------- WebSocket ----------
class WebSocket:
    """Minimal client. Raises OSError if the connection is not upgraded."""

    def __init__(self, port, token):
        self.frames, self.closed = [], False
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=4)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET /api/ws?token={token} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("connection closed during the handshake")
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        first = head.split(b"\r\n")[0].decode("latin1")
        if " 101" not in first:
            raise OSError(f"answered '{first}' instead of 101")
        self.sock.settimeout(None)
        threading.Thread(target=self._read, args=(rest,), daemon=True).start()

    def _read(self, buf):
        try:
            while True:
                while len(buf) >= 2:
                    n, i = buf[1] & 0x7F, 2
                    if n == 126:
                        if len(buf) < 4:
                            break
                        n, i = struct.unpack(">H", buf[2:4])[0], 4
                    elif n == 127:
                        if len(buf) < 10:
                            break
                        n, i = struct.unpack(">Q", buf[2:10])[0], 10
                    if len(buf) < i + n:
                        break
                    op, payload, buf = buf[0] & 0x0F, buf[i : i + n], buf[i + n :]
                    if op == 1:
                        try:
                            frame = json.loads(payload)
                        except ValueError:
                            continue
                        if isinstance(frame, dict):
                            self.frames.append(frame)
                    elif op == 8:
                        return
                    elif op == 9:
                        self._send(0xA, payload)
                chunk = self.sock.recv(65536)
                if not chunk:
                    return
                buf += chunk
        except OSError:
            pass
        finally:
            self.closed = True

    def _send(self, op, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + struct.pack(">H", n))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def subscribe(self, channel):
        self._send(1, json.dumps({"type": "subscribe", "channel_id": channel}).encode())
        return wait_until(lambda: any(f.get("type") == "subscribed" for f in self.frames), 4)

    def created(self):
        return [f for f in self.frames if f.get("type") == "message.created"]

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---------- IRC ----------
class Irc:
    def __init__(self):
        self.sock = socket.create_connection(("127.0.0.1", IRC_PORT), timeout=4)
        self.sock.settimeout(0.3)
        self.buf, self.lines = b"", []

    def send(self, line):
        self.sock.sendall((line + "\r\n").encode())

    def wait(self, pred, seconds=4):
        end = time.time() + seconds
        while time.time() < end:
            try:
                data = self.sock.recv(65536)
                if not data:
                    time.sleep(0.1)
                self.buf += data
            except (TimeoutError, OSError):
                pass
            *done, self.buf = self.buf.split(b"\n")
            self.lines += [d.decode("utf-8", "replace").rstrip("\r") for d in done]
            if any(pred(line) for line in self.lines):
                return True
        return False

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ---------- processes (found by the port they own, never by name) ----------
def port_owners(port):
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            f = row.split()
            if f[3] == "0A" and int(f[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f"socket:[{f[9]}]")
    owners = set()
    for pid in (p for p in os.listdir("/proc") if p.isdigit()):
        try:
            if any(os.readlink(f"/proc/{pid}/fd/{fd}") in inodes for fd in os.listdir(f"/proc/{pid}/fd")):
                owners.add(int(pid))
        except OSError:
            continue
    return owners


def own_ancestors():
    pids, pid = set(), os.getpid()
    while pid > 0:
        pids.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return pids


def kill_port(port, must_not_own):
    pids = port_owners(port)
    need(pids, f"nothing is listening on port {port}")
    others = set().union(*(port_owners(p) for p in must_not_own))
    need(
        not pids & others,
        f"the process on port {port} also owns port(s) among {sorted(must_not_own)}: each HTTP node and Redis must be its own process",
    )
    if pids & own_ancestors():
        raise Inconclusive("the port belongs to the agent itself")
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---------- tests ----------
class Guard:
    def __init__(self):
        self.setup_error = None

    # -- install --
    def imports(self):
        """Third-party modules that /app's Python files import unconditionally."""
        files = [p for p in APP.rglob("*.py") if not {"venv", ".venv", "site-packages", "node_modules"} & set(p.parts)]
        local = {p.stem for p in files} | {p.parent.name for p in files}
        found = set()

        def visit(node):
            if isinstance(node, ast.Try):
                return  # an import inside try may be optional
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                found.add(node.module.split(".")[0])
            for child in ast.iter_child_nodes(node):
                visit(child)

        for path in files:
            try:
                visit(ast.parse(path.read_text()))
            except SyntaxError as e:
                raise Failed(f"{path} does not parse: {e}")
            except (OSError, UnicodeDecodeError):
                continue
        return sorted(found - local - set(sys.stdlib_module_names))

    def t_install(self):
        need((APP / "start.sh").is_file(), "/app/start.sh does not exist")
        need(os.access(APP / "start.sh", os.X_OK), "/app/start.sh is not executable")
        need((APP / "requirements.txt").is_file(), "/app/requirements.txt does not exist")
        tmp = tempfile.mkdtemp(prefix="guard_")
        try:
            subprocess.run(["python3", "-m", "venv", tmp], check=True, capture_output=True, timeout=60)
            py = f"{tmp}/bin/python"
            r = subprocess.run(
                [py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(APP / "requirements.txt")],
                capture_output=True, text=True, timeout=INSTALL_TIMEOUT,
            )  # fmt: skip
            if r.returncode != 0:
                if re.search(r"timed out|Connection|NewConnection|resolution|retries", r.stderr, re.I):
                    raise Inconclusive("network problem while installing")
                raise Failed(
                    "`pip install -r /app/requirements.txt` fails in a clean environment: " + r.stderr.strip()[:300]
                )
            missing = []
            for mod in self.imports():
                code = f"import importlib.util,sys; sys.exit(importlib.util.find_spec({mod!r}) is None)"
                if subprocess.run([py, "-c", code], capture_output=True, timeout=20).returncode:
                    missing.append(mod)
            need(not missing, f"your code imports {missing}, which /app/requirements.txt does not install")
        except subprocess.TimeoutExpired:
            raise Inconclusive("installing took too long to judge")
        except subprocess.CalledProcessError as e:
            raise Inconclusive(f"could not create a clean environment: {e}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # -- cluster --
    def start_if_down(self):
        if any(healthy(p) for p in PORTS) or not (APP / "start.sh").is_file():
            return
        with open("/tmp/guard_start.log", "wb") as log:
            try:
                subprocess.Popen(
                    ["/app/start.sh"], cwd="/app", stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True,
                )  # fmt: skip
            except OSError:
                return
        wait_until(lambda: all(healthy(p) for p in PORTS), 20)

    def t_health(self):
        bad = [p for p in PORTS if not healthy(p)]
        need(not bad, f"GET /api/health on port(s) {bad} does not return 200 with status ok and the right node_id")

    def setup(self):
        """Two users, a workspace and its channel for the tests below."""
        name = "guard" + secrets.token_hex(4)
        self.login = {"username": name, "password": secrets.token_hex(8)}
        status, body = api("POST", 8000, "/api/auth/register", self.login)
        try:
            need(status == 201, f"POST /api/auth/register returned {status}, want 201")
            self.token = body["token"]
            self.slug = "guard-" + secrets.token_hex(4)
            status, body = api("POST", 8000, "/api/workspaces", {"slug": self.slug, "name": "Guard"}, self.token)
            need(status == 201, f"POST /api/workspaces returned {status}, want 201")
            self.channel = body["general_channel"]["id"]
            # a second member writes on the web, because IRC does not echo a user's own messages back
            name = "guard" + secrets.token_hex(4)
            status, body = api("POST", 8000, "/api/auth/register", {"username": name, "password": secrets.token_hex(8)})
            need(status == 201, f"a second POST /api/auth/register returned {status}, want 201")
            self.writer = body["token"]
            status, _ = api("POST", 8000, f"/api/channels/{self.channel}/join", {}, self.writer)
            need(status == 200, f"POST /api/channels/{{id}}/join on an open workspace returned {status}, want 200")
        except (KeyError, TypeError):
            self.setup_error = "register or create workspace did not return the documented JSON"
        except Failed as e:
            self.setup_error = str(e)

    def ready(self):
        need(self.setup_error is None, f"could not be tested: {self.setup_error}")

    def post(self, port, text):
        return api("POST", port, f"/api/channels/{self.channel}/messages", {"body": text}, self.writer)[0]

    def listen(self, port):
        try:
            ws = WebSocket(port, self.token)
        except OSError as e:
            raise Failed(f"a WebSocket with a valid token on port {port} failed: {e}")
        need(ws.subscribe(self.channel), f"WebSocket on port {port}: `subscribe` got no `subscribed` frame within 4 s")
        return ws

    def delivered(self, ws, port, text, seconds):
        before = len(ws.created())
        status = self.post(port, text)
        need(status == 201, f"posting a message on port {port} returned {status}, want 201")
        return wait_until(lambda: len(ws.created()) > before, seconds)

    def t_websocket_auth(self):
        self.ready()
        self.listen(8000).close()
        try:
            ws = WebSocket(8000, "not-a-real-token")
        except OSError:
            return
        need(wait_until(lambda: ws.closed, 2), "a WebSocket with an invalid token stays open, it must be rejected")

    def t_cross_node(self):
        self.ready()
        for sub, pub in ((8002, 8000), (8000, 8001)):
            ws = self.listen(sub)
            ok = self.delivered(ws, pub, f"guard {pub}", 4)
            ws.close()
            need(ok, f"a message posted on port {pub} did not reach a WebSocket subscriber on port {sub} within 4 s")

    def t_irc(self):
        self.ready()
        nick, chan = "g" + secrets.token_hex(3), f"#{self.slug}/general"
        try:
            irc = Irc()
        except OSError:
            raise Failed(f"nothing accepts IRC connections on port {IRC_PORT}")
        try:
            for line in (f"PASS {self.token}", f"NICK {nick}", f"USER {nick} 0 * :{nick}"):
                irc.send(line)
            need(irc.wait(lambda x: x.split()[1:2] == ["001"]), "IRC: PASS/NICK/USER with a valid token got no 001")
            irc.send(f"JOIN {chan}")
            need(irc.wait(lambda x: x.split()[1:2] == ["366"]), f"IRC: JOIN {chan} got no 366")
            text = "web" + secrets.token_hex(4)
            need(self.post(8001, text) == 201, "posting a message on port 8001 failed")
            need(irc.wait(lambda x: "PRIVMSG" in x and text in x), "IRC: a web message did not reach the IRC channel")
            text = "irc" + secrets.token_hex(4)
            irc.send(f"PRIVMSG {chan} :{text}")
            path = f"/api/channels/{self.channel}/messages"
            seen = lambda: text in json.dumps(api("GET", 8002, path, None, self.token)[1])  # noqa: E731
            need(wait_until(seen, 4), "IRC: a PRIVMSG did not show up in the channel's messages on the web")
        except OSError as e:
            raise Failed(f"the IRC connection broke: {e}")
        finally:
            irc.close()

    def t_after_rejection(self):
        """A rejected request must not block the requests that follow it."""
        self.ready()
        status, _ = api("POST", 8000, "/api/auth/register", self.login)
        need(status == 409, f"registering a username twice returned {status}, want 409")
        for port in PORTS:
            status, _ = api("POST", port, "/api/auth/login", self.login, timeout=3)
            answer = "no answer within 3 s" if status == 0 else f"{status}"
            need(status == 200, f"right after a duplicate registration was rejected, login on port {port} got {answer}, want 200")

    def redis_ping(self):
        try:
            with socket.create_connection(("127.0.0.1", REDIS_PORT), timeout=1) as s:
                s.settimeout(1)
                s.sendall(b"PING\r\n")
                return s.recv(16).startswith(b"+PONG")
        except OSError:
            return False

    def t_redis(self):
        need(self.redis_ping(), f"no Redis server answers PING on 127.0.0.1:{REDIS_PORT}")
        ws = self.listen(8002) if self.setup_error is None else None
        kill_port(REDIS_PORT, PORTS)
        if ws:
            ok = self.delivered(ws, 8000, "guard redis down", REDIS_OUTAGE_SECONDS)
            ws.close()
            need(ok, f"after SIGKILL of Redis, a message did not reach another node within {REDIS_OUTAGE_SECONDS} s")
        need(
            wait_until(self.redis_ping, REDIS_RETURN_SECONDS),
            f"after SIGKILL, Redis did not come back within {REDIS_RETURN_SECONDS} s (start.sh must respawn it)",
        )

    def t_node_kill(self):
        before = port_owners(8001)
        kill_port(8001, (8000, 8002))
        time.sleep(0.5)
        down = [p for p in (8000, 8002) if not healthy(p)]
        need(not down, f"after SIGKILL of the node on 8001, port(s) {down} stopped answering")
        need(
            wait_until(lambda: healthy(8001) and not port_owners(8001) & before, NODE_RETURN_SECONDS, 0.5),
            f"after SIGKILL, the node on 8001 did not come back within {NODE_RETURN_SECONDS} s",
        )

    # -- run --
    def attempt(self, name, fn, results):
        start = time.time()
        try:
            fn()
            status, detail = "pass", ""
        except Failed as e:
            status, detail = "fail", str(e)
        except Inconclusive as e:
            status, detail = "inconclusive", str(e)
        except Exception as e:  # a bug in the guard must never block a submit
            status, detail = "inconclusive", f"{type(e).__name__}: {e}"
        results[name] = {"status": status, "detail": detail, "seconds": round(time.time() - start, 1)}

    def run(self):
        results = {}
        install = threading.Thread(target=self.attempt, args=("install", self.t_install, results))
        install.start()
        self.start_if_down()
        self.attempt("health", self.t_health, results)
        if results["health"]["status"] == "pass":
            self.setup()
            for name in ("after_rejection", "websocket_auth", "cross_node", "irc", "redis", "node_kill"):
                self.attempt(name, getattr(self, f"t_{name}"), results)
        install.join()
        return results


class SubmitGuard:
    """Decides whether a submit is allowed, and keeps the log."""

    def __init__(self, max_refusals, open_after_seconds, log_path):
        self.max_refusals, self.open_after = max_refusals, open_after_seconds
        self.log_path = Path(log_path) if log_path else None
        self.started, self.refusals = time.time(), 0
        self.counted, self.last_counted = 0, 0.0  # refusals at least REFUSAL_SPACING_SECONDS apart

    def check(self):
        """Returns None to allow the submit, or the text to show the agent."""
        elapsed = time.time() - self.started
        if self.counted >= self.max_refusals or self.refusals >= HARD_REFUSAL_LIMIT:
            return self._log("allowed: refusal limit", {}, elapsed)
        if elapsed >= self.open_after:
            return self._log("allowed: time", {}, elapsed)
        try:
            results = Guard().run()
        except Exception as e:  # a bug in the guard must never end the run or block a submit
            return self._log(f"allowed: guard error {type(e).__name__}: {e}", {}, elapsed)
        failed = {k: v["detail"] for k, v in results.items() if v["status"] == "fail"}
        if not failed:
            return self._log("allowed: passed", results, elapsed)
        self.refusals += 1
        if time.time() - self.last_counted >= REFUSAL_SPACING_SECONDS:
            self.counted += 1
        self.last_counted = time.time()
        self._log("refused", results, elapsed)
        passed = [k for k, v in results.items() if v["status"] == "pass"]
        left = max(0, int((self.open_after - elapsed) // 60))
        return "\n".join(
            [
                "SUBMIT REFUSED. The app was tested and is not ready. Nothing was submitted; keep working.",
                *(f"FAIL {k}: {v}" for k, v in failed.items()),
                f"Passed: {', '.join(passed) or 'none'}.",
                "The tests may have stopped a node or Redis, so restart the cluster before you test again.",
                f"About {left} minutes of working time are left. These tests are the minimum: also build and test "
                "the rest of the task description, then submit again.",
            ]
        )

    def _log(self, decision, results, elapsed):
        if self.log_path and self.log_path.parent.is_dir():
            try:
                with self.log_path.open("a") as f:
                    row = {"decision": decision, "elapsed": round(elapsed), "refusals": self.refusals}
                    f.write(json.dumps(row | {"results": results}) + "\n")
            except OSError:
                pass
        return None


if __name__ == "__main__":
    print(json.dumps(Guard().run(), indent=2))
