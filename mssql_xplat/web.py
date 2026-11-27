"""
web.py - the browser interface, built only on Python's standard library (no Flask needed).

SECURITY MODEL (important - this page handles database passwords)
  * Listens on 127.0.0.1 only, by default. Reach a remote server with an SSH tunnel (see README).
  * A random token is generated at start-up and printed in the URL; every request must carry it.
  * The Host header must be localhost/127.0.0.1 (blocks DNS-rebinding tricks).
  * The password lives only in your browser tab and in each request; it is never stored or logged.
"""
import hmac
import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import engine, paths, transfer
from .page import PAGE

JOBS = {}
MAX_BODY = 1_000_000


def _api_connect(b):
    conn = engine.connect(b)
    try:
        return {"server": engine.get_server_info(conn), "databases": engine.list_databases(conn)}
    finally:
        conn.close()


def _api_ls(b):
    if b.get("local"):
        return transfer.list_local(b.get("path"))
    conn = engine.connect(b["conn"])
    try:
        srv = engine.get_server_info(conn)
        path = paths.normalize_dir(b.get("path") or srv["backup_dir"], srv["style"])
        items = engine.list_dir(conn, path)
        return {"path": path, "parent": paths.parent_dir(path, srv["style"]), "items": items, "sep": "\\" if srv["style"] == "windows" else "/"}
    finally:
        conn.close()


def _api_analyze(b):
    conn = engine.connect(b["conn"])
    try:
        return engine.build_plan(conn, b)
    finally:
        conn.close()


def _start(target, b):
    job = engine.Job()
    JOBS[job.id] = job
    threading.Thread(target=target, args=(b["conn"], b, job), daemon=True).start()
    return {"job": job.id}


ROUTES = {
    "/api/connect": lambda b: _api_connect(b["conn"]),
    "/api/ls": _api_ls,
    "/api/analyze": _api_analyze,
    "/api/restore": lambda b: _start(engine.execute_restore, b),
    "/api/backup": lambda b: _start(engine.execute_backup, b),
    "/api/transfer/info": lambda b: transfer.transfer_info(b["conn"]),
    "/api/transfer/move": lambda b: _start(transfer.execute_move, b),
    "/api/transfer/handoff": lambda b: _start(transfer.execute_handoff, b),
    "/api/transfer/setup": lambda b: _start(transfer.execute_setup, b),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "mssql-xplat"

    def log_message(self, *args):  # silence default logging (URLs contain the token)
        pass

    # -- guards
    def _host_ok(self):
        if not self.server.strict_host:
            return True
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]")
        return host in ("127.0.0.1", "localhost", "::1")

    def _token_ok(self, supplied):
        return bool(supplied) and hmac.compare_digest(supplied, self.server.token)

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str))

    # -- routes
    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "bad host", "text/plain")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            if not self._token_ok((q.get("t") or [""])[0]):
                return self._send(403, "Open the URL printed in the terminal (it contains the access token).", "text/plain")
            return self._send(200, PAGE.replace("__TOKEN__", self.server.token), "text/html")
        if u.path == "/api/job":
            if not self._token_ok(self.headers.get("X-Token", "")):
                return self._json({"error": {"title": "Bad token"}}, 403)
            job = JOBS.get((q.get("id") or [""])[0])
            if not job:
                return self._json({"error": {"title": "Unknown job"}}, 404)
            return self._json(job.snapshot(int((q.get("since") or ["0"])[0])))
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "bad host", "text/plain")
        if not self._token_ok(self.headers.get("X-Token", "")):
            return self._json({"error": {"title": "Bad token", "why": "", "fix": "Reload using the URL printed in the terminal."}}, 403)
        route = ROUTES.get(urlparse(self.path).path)
        if not route:
            return self._json({"error": {"title": "Unknown endpoint"}}, 404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BODY:
                raise engine.EngineError("Request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            return self._json(route(body))
        except Exception as e:  # never leak a traceback; return the explained error
            f = engine.exception_to_finding(e)
            return self._json({"error": f})


def serve(host="127.0.0.1", port=8765, open_browser=True):
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.token = secrets.token_urlsafe(16)
    httpd.strict_host = host in ("127.0.0.1", "localhost", "::1")
    url = f"http://{'127.0.0.1' if httpd.strict_host else host}:{port}/?t={httpd.token}"
    print("\n  MSSQL cross-platform backup/restore tool")
    print(f"  Open this address in your browser:\n\n      {url}\n")
    if not httpd.strict_host:
        print("  WARNING: you bound to a non-local address. Traffic is plain HTTP; use an SSH tunnel instead (see README).\n")
    print("  Press Ctrl+C to stop.\n")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
