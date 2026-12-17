"""Shared core for the EVO-X2 desktop widget: SSH stream + loopback HTTP.

Streams bin/collector.py over one persistent ssh session, keeps a ring
buffer of snapshots, and serves them (plus the dashboard) on
127.0.0.1:8765. :8080 (llama-server) is never probed.
"""
import collections
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "lukasz@192.168.1.24"
KEY = os.path.expanduser("~/.ssh/evo_x2")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
COLLECTOR = os.path.join(HERE, "collector.py")
DASHBOARD = os.path.join(ROOT, "web", "dashboard.html")
PORT = 8765
INTERVALS = [1, 2, 5, 10, 30, 60, 300]

STATE = {"snap": None, "err": None}
HISTORY = collections.deque(maxlen=900)
LOCK = threading.Lock()
CFG: dict = {"interval": 2, "restart": False, "on_change": None}
PROC = {"p": None}


def set_interval(seconds):
    """Change the sampling rate and make it take effect NOW.

    The stream only used to notice CFG["restart"] when the next collector line arrived, so
    going from 300 s to 2 s still took up to five minutes — long enough for the panel to look
    like it ignored the click. Kill the live ssh stream instead; the loop reconnects with the
    new --interval immediately.
    """
    seconds = max(1, int(seconds))
    if seconds not in INTERVALS:
        raise ValueError(f"interval must be one of {INTERVALS}")
    CFG["interval"] = seconds
    CFG["restart"] = True
    p = PROC.get("p")
    if p is not None:
        try:
            p.kill()
        except OSError:
            pass
    hook = CFG.get("on_change")
    if callable(hook):
        try:
            hook(seconds)
        except Exception:  # noqa: BLE001 — persistence must never break the switch
            pass
    return seconds


def stream_loop():
    """Keep one ssh stream alive forever; feed STATE/HISTORY."""
    src = open(COLLECTOR).read()
    while True:
        CFG["restart"] = False  # a restart asked for before this reconnect is done
        ssh = ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15",
               "-o", "ConnectTimeout=5", HOST,
               "python3", "-", "--interval", str(CFG["interval"])]
        try:
            p = subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, bufsize=1)
            assert p.stdin is not None and p.stdout is not None
            PROC["p"] = p
            p.stdin.write(src)
            p.stdin.close()
            for line in p.stdout:
                if CFG["restart"]:
                    CFG["restart"] = False
                    p.kill()
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    s = json.loads(line)
                except json.JSONDecodeError:
                    continue
                with LOCK:
                    STATE["snap"], STATE["err"] = s, None
                    HISTORY.append(s)
            p.wait()
        except Exception as e:  # noqa: BLE001 — surface, don't die
            with LOCK:
                STATE["err"] = str(e)
        finally:
            PROC["p"] = None
        if not CFG["restart"]:
            time.sleep(3)


def latest():
    with LOCK:
        return {"interval": CFG["interval"], "err": STATE["err"],
                "history": list(HISTORY)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def _send(self, code, ctype, body, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # The panel lives for days and WKWebView happily replays a cached body for an identical
        # URL, so never let the snapshot JSON or the page be served from cache.
        self.send_header("Cache-Control", f"{cache}, max-age=0")
        self.end_headers()
        self.wfile.write(body)

    def _interval(self):
        """POST/GET /interval?seconds=N — the browser dashboard has no pywebview bridge, so
        without this the full-size page's picker was dead."""
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        try:
            n = set_interval(int((q.get("seconds") or ["0"])[0]))
        except (TypeError, ValueError) as e:
            self._send(400, "application/json", json.dumps({"error": str(e)}).encode())
            return
        self._send(200, "application/json", json.dumps({"interval": n}).encode())

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                self._send(200, "text/html; charset=utf-8", open(DASHBOARD, "rb").read())
            except OSError as e:
                self._send(500, "text/plain", str(e).encode())
        elif path == "/history.json":
            self._send(200, "application/json", json.dumps(latest()).encode())
        elif path == "/interval":
            self._interval()
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self):  # noqa: N802
        if self.path.split("?")[0] == "/interval":
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._interval()
        else:
            self._send(404, "text/plain", b"not found")


def serve_forever():
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


def start():
    threading.Thread(target=stream_loop, daemon=True).start()
    threading.Thread(target=serve_forever, daemon=True).start()
