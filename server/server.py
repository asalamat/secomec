#!/usr/bin/env python3
"""NEXORA API router. The only HTTP server in the build.

Modules never open a socket: each one exposes register(route, ApiError) and
declares its routes inside it. _load_modules() picks them up.
"""
import sys

# This file runs as a script, so it is __main__. A module that does
# `import server` would otherwise get a SECOND copy with separate globals:
# isinstance checks against ApiError fail and registrations into ROUTES are
# never seen, and nothing errors. Alias it so there is only one.
sys.modules.setdefault("server", sys.modules["__main__"])

import errno
import gzip
import hmac
import importlib
import json
import os
import re
import secrets
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HOST = "127.0.0.1"  # never 0.0.0.0: the build contract is loopback only
MAX_BODY = 30 * 1024 * 1024
STARTED = time.time()
HERE = Path(__file__).resolve().parent

# Order is irrelevant, but the whole list is written now so that every module
# added later is picked up with no further wiring.
MODULES = ("settings", "avatars", "chat", "voice", "missions", "workforce",
           "cron", "docs", "health", "traffic", "files", "terminal", "models", "cloud", "customers", "company", "evidence", "vault", "live", "cases", "mailbrowse", "ops", "providers", "usage", "leads", "knowledge", "knowledge_sharepoint", "board", "credential_vault", "changes", "switch_inventory", "device_reports")

ROUTES = {}          # (METHOD, path) -> handler(req, query, body)
RAW_BODY_PATHS = set()  # paths whose POST body is handed over as raw bytes


class ApiError(Exception):
    """Raise this for every expected failure; the handler renders it as JSON."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Raw:
    """Return from a handler to send bytes (a file, audio) instead of JSON."""

    def __init__(self, body, content_type="application/octet-stream", headers=None, status=200):
        self.body = body
        self.content_type = content_type
        self.headers = headers or {}
        self.status = status


class Stream:
    """Return from a handler to stream server-sent events from a generator.

    The generator yields str or bytes, already framed as SSE.
    """

    def __init__(self, generator, content_type="text/event-stream"):
        self.generator = generator
        self.content_type = content_type


def route(method, path):
    def deco(fn):
        ROUTES[(method.upper(), path)] = fn
        return fn
    return deco


# -- the optional lock ----------------------------------------------------------
# Off by default. One server serves the page and the API, so the gate covers both:
# an unauthenticated browser gets the sign in page, never the dashboard.
AUTH_ON = os.environ.get("NEXORA_AUTH", "").lower() in ("on", "1", "true", "yes")
TOKEN_FILE = HERE.parent / ".nexora-secrets"
COOKIE = "nexora_token"
_token = {"v": None}


def auth_token():
    """From NEXORA_TOKEN, else a file kept 0600. Never from the database, never logged."""
    if _token["v"]:
        return _token["v"]
    t = os.environ.get("NEXORA_TOKEN", "").strip()
    if not t:
        try:
            t = TOKEN_FILE.read_text().strip()
        except OSError:
            t = ""
    if not t:
        t = secrets.token_urlsafe(32)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(t + "\n")
    _token["v"] = t
    return t


SIGN_IN = (b"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           b"<title>SOCOMEC</title><body style='font:16px system-ui;background:#111;color:#eee;display:grid;place-items:center;height:100vh;margin:0'>"
           b"<form onsubmit=\"location='/?k='+encodeURIComponent(t.value);return false\"><h2>SOCOMEC</h2>"
           b"<input id=t type=password placeholder='Access token' autofocus style='padding:10px;font-size:16px'> "
           b"<button style='padding:10px'>Open</button></form>")

_K = re.compile(r"([?&]k=)[^&\s\"]+")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SOCOMEC"

    def log_message(self, fmt, *args):
        # The default log prints the request line verbatim, so a ?k=<token> link
        # would write the token into the journal for ever.
        msg = _K.sub(r"\1REDACTED", fmt % args)
        msg = re.sub(r"(/api/knowledge/sharepoint/callback)\?[^ \t\"]+", r"\1?REDACTED", msg)
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), msg))

    def _authed(self, parts):
        """Returns (ok, via_link). The token is compared in constant time."""
        want = auth_token()
        h = self.headers
        cands = [h.get("X-Auth-Token") or ""]
        a = h.get("Authorization") or ""
        if a.lower().startswith("bearer "):
            cands.append(a[7:].strip())
        for part in (h.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                cands.append(v)
        if any(c and hmac.compare_digest(c, want) for c in cands):
            return True, False
        k = dict(parse_qsl(parts.query)).get("k", "")
        return (bool(k) and hmac.compare_digest(k, want)), True

    # -- output ------------------------------------------------------------
    def _send(self, status, body, content_type, headers=None, close=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        headers = headers or {}
        if "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        for k, v in headers.items():
            self.send_header(k, v)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if not getattr(self, "_head", False):
            self.wfile.write(body)

    def _json(self, status, obj, headers=None, close=False):
        data = json.dumps(obj).encode()
        self._send(status, data, "application/json; charset=utf-8", headers, close)

    def _error(self, status, message, headers=None, close=False):
        self._json(status, {"ok": False, "error": message}, headers, close)

    def _stream(self, s):
        self.send_response(200)
        self.send_header("Content-Type", s.content_type)
        self.send_header("Cache-Control", "no-store")
        # No Content-Length, so the end of the stream is the end of the
        # connection: without this a keep-alive client waits forever.
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        try:
            for chunk in s.generator:
                if isinstance(chunk, str):
                    chunk = chunk.encode()
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the tab went away; that is how every stream ends
        finally:
            close = getattr(s.generator, "close", None)
            if close:
                close()

    # -- input -------------------------------------------------------------
    def _read_body(self, path):
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            n = int(raw_len)
            if n < 0:
                raise ValueError
        except ValueError:
            raise ApiError(400, "Invalid Content-Length")
        if n > MAX_BODY:
            # Refused from the header alone: reading 30 MB in order to refuse
            # it is the very thing being defended against.
            raise ApiError(413, "Request body is over the 30 MB limit (attachments travel as base64, a third bigger than the file, so about 22 MB of real files is the most one request can carry)")
        return self.rfile.read(n) if n else b""

    def _company_of(self):
        """The company this request is for: the X-Company header, else the cookie the switcher sets, else main.
        A named company that does not exist is an error; a stale cookie only falls back to main."""
        import company
        named = (self.headers.get("X-Company") or "").strip()
        if named:
            return company.resolve(named)
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == company.COOKIE and v:
                try:
                    return company.resolve(v)
                except company.CompanyError:
                    break
        return company.MAIN

    def _dispatch(self, method):
        import company
        try:
            slug = self._company_of()
        except company.CompanyError as e:
            return self._error(400, str(e))
        with company.use(slug):
            self._dispatch_in_company(method)

    def _dispatch_in_company(self, method):
        try:
            parts = urlsplit(self.path)
            path = parts.path
            query = {}
            for k, v in parse_qsl(parts.query, keep_blank_values=True):
                query.setdefault(k, v)  # first wins

            public_callback = method == "GET" and path == "/api/knowledge/sharepoint/callback"
            if AUTH_ON and path != "/api/ping" and not public_callback:
                ok, via_link = self._authed(parts)
                if not ok:
                    if path.startswith("/api/"):
                        return self._error(401, "Authentication required")
                    return self._send(401, SIGN_IN, "text/html; charset=utf-8")
                if via_link:
                    # One tap, not single use: the cookie keeps the phone signed in.
                    rest = "&".join("%s=%s" % kv for kv in parse_qsl(parts.query) if kv[0] != "k")
                    self.send_response(302)
                    self.send_header("Location", path + ("?" + rest if rest else ""))
                    self.send_header("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000" % (COOKIE, auth_token()))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

            handler = ROUTES.get((method, path))
            if handler is None and method == "GET" and path.startswith("/lib/"):
                handler = _lib_file
            if handler is None:
                allowed = sorted(m for (m, p) in ROUTES if p == path)
                if allowed:
                    return self._error(405, "Method not allowed",
                                       {"Allow": ", ".join(allowed)})
                return self._error(404, "Not found")

            body = None
            if method in ("POST", "PUT", "PATCH"):
                data = self._read_body(path)
                if path in RAW_BODY_PATHS:
                    body = data
                elif not data.strip():
                    body = {}
                else:
                    try:
                        body = json.loads(data)
                    except (ValueError, UnicodeDecodeError):
                        raise ApiError(400, "Body is not valid JSON")
                    if not isinstance(body, dict):
                        raise ApiError(400, "Body must be a JSON object")

            result = handler(self, query, body)
            if isinstance(result, Raw):
                return self._send(result.status, result.body, result.content_type, result.headers)
            if isinstance(result, Stream):
                return self._stream(result)
            if result is None:
                result = {}
            if not isinstance(result, dict):
                raise TypeError("handler returned %s, not a dict" % type(result).__name__)
            result.setdefault("ok", True)
            self._json(200, result)
        except ApiError as e:
            # A refused oversize body may still be mid-upload: send the answer
            # and close, or the client gets a broken pipe and never sees the 413.
            self._error(e.status, e.message, close=(e.status == 413))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            traceback.print_exc()  # full detail goes to the log, never the client
            try:
                self._error(500, "Internal server error")
            except OSError:
                self.close_connection = True

    def do_GET(self):
        self._head = False
        self._dispatch("GET")

    def do_HEAD(self):
        # Same answer as GET, headers only: the ETag is what an uptime check or a cache asks for.
        self._head = True
        self._dispatch("GET")

    def do_POST(self):
        self._head = False
        self._dispatch("POST")
    def do_PUT(self): self._dispatch("PUT")
    def do_PATCH(self): self._dispatch("PATCH")
    def do_DELETE(self): self._dispatch("DELETE")


def _load_modules():
    """Import each listed module that exists and let it declare its routes."""
    for name in MODULES:
        if not (HERE / (name + ".py")).exists():
            continue  # not built yet; the server runs without it
        mod = importlib.import_module(name)
        mod.register(route, ApiError)


import roster  # noqa: E402  (after the sys.modules alias and route())


@route("GET", "/api/agents")
def agents(req, query, body):
    r = roster.roster(force=query.get("force") == "1")
    return {"generated_at": r["generated_at"], "agents": r["agents"], "fleet": r["fleet"]}


@route("GET", "/api/roster")
def get_roster(req, query, body):
    return roster.roster(force=query.get("force") == "1")



# -- the dashboard ----------------------------------------------------------
# One HTML file with every script inside it. Read per request, not at startup, so
# replacing it with a newer one needs no restart.
DASHBOARD = HERE.parent / "dashboard.html"
LIB = HERE.parent / "lib"
_gz = {"key": None, "data": None}
MIME = {".mjs": "text/javascript", ".js": "text/javascript", ".css": "text/css", ".wasm": "application/wasm",
        ".task": "application/octet-stream", ".json": "application/json"}


def _page(req, query, body):
    try:
        st = DASHBOARD.stat()
        raw = None
    except OSError:
        raise ApiError(404, "The dashboard file is not at %s yet" % DASHBOARD)
    etag = '"%x-%x"' % (int(st.st_mtime_ns), st.st_size)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if req.headers.get("If-None-Match") == etag:
        return Raw(b"", "text/html; charset=utf-8", headers, status=304)
    raw = DASHBOARD.read_bytes()
    if "gzip" in (req.headers.get("Accept-Encoding") or ""):
        # 9 MB uncompressed is ten seconds on a tailnet; compress once per file version.
        if _gz["key"] != etag:
            _gz["data"], _gz["key"] = gzip.compress(raw, 6), etag
        headers["Content-Encoding"] = "gzip"
        headers["Vary"] = "Accept-Encoding"
        raw = _gz["data"]
    return Raw(raw, "text/html; charset=utf-8", headers)


ROUTES[("GET", "/")] = _page
ROUTES[("GET", "/index.html")] = _page  # Hand mode embeds itself as index.html?holo=1


def _lib_file(req, query, body):
    rel = urlsplit(req.path).path[len("/lib/"):]
    base = LIB.resolve()
    p = (base / rel).resolve()
    if ".." in rel.split("/") or base not in p.parents or not p.is_file():
        raise ApiError(404, "Not found")
    return Raw(p.read_bytes(), MIME.get(p.suffix, "application/octet-stream"), {"Cache-Control": "max-age=86400"})


@route("GET", "/api/ping")
def ping(req, query, body):
    return {"uptime_s": time.time() - STARTED}


def main():
    port = 8800
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            sys.exit("Port must be a number, got %r" % sys.argv[1])

    sys.path.insert(0, str(HERE))  # modules import each other by bare name
    import ops  # consume the operator token before modules can launch workers

    if AUTH_ON:
        auth_token()  # create the token file now, not on the first request
    _load_modules()

    try:
        httpd = NexoraServer((HOST, port), Handler)
    except OSError as e:
        if e.errno == errno.EADDRINUSE or getattr(e, "winerror", None) == 10048:
            sys.exit("%d is already in use" % port)
        raise
    httpd.daemon_threads = True
    print("NEXORA listening on %s:%d, %d routes registered%s" % (HOST, port, len(ROUTES),
          ", token gate ON" if AUTH_ON else ""), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


class NexoraServer(ThreadingHTTPServer):
    # Windows permits a second listener when SO_REUSEADDR is enabled.
    allow_reuse_address = os.name != "nt"


if __name__ == "__main__":
    main()
