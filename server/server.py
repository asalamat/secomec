#!/usr/bin/env python3
# NEXORA backend. This file is the only process that opens a socket; every
# subject module imports it, registers routes, and returns a dict / Raw / Stream.

import sys

# server.py runs as __main__. A module doing `import server` would otherwise
# execute a SECOND copy of this file: its ApiError would fail isinstance checks
# and its ROUTES set would never be seen. Pin the name to this object so there
# is exactly one module and one set of globals, in whichever process runs it.
sys.modules.setdefault("server", sys.modules["__main__"])

import importlib
import json
import gzip
import os
import re
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# HTTP/1.0 (close after each response) on purpose: it is the only mode where
# "send the 413, then close" still reaches a client that is mid-way through
# pushing a 30 MB body, and it removes the Content-Length discipline from every
# Raw / Stream response.
MAX_BODY = 30 * 1024 * 1024  # refused from Content-Length, before any of it is read
# On Windows an early close with unread data in the socket becomes an RST and
# the 413 never reaches a client still pushing bytes, so the over-limit body
# is drained before the answer — capped by our limit times two, never by the
# client's own claim, which is all they can ask us to read.
DRAIN_CAP = 2 * MAX_BODY
STARTED = time.time()

# P34: the single-file dashboard lives beside the server (~/nexora/dashboard.html)
# and is read off disk on every request, so swapping the real template in
# needs no restart of the server.
DASHBOARD = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         os.pardir, "dashboard.html"))

ROUTES = {}            # (METHOD, path) -> handler
RAW_BODY_PATHS = set() # POST paths whose body is raw bytes, not JSON (e.g. /api/transcribe)
BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def route(method, path):
    def deco(fn):
        ROUTES[(method.upper(), path)] = fn
        return fn
    return deco


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


class Raw:
    # A handler's way out of JSON: a file, an audio blob, anything with bytes.
    def __init__(self, body, content_type, headers=None):
        self.body = body
        self.content_type = content_type
        self.headers = headers or {}


class Stream:
    # A handler's way out of JSON, unbounded: server-sent events / streaming.
    def __init__(self, generator, content_type):
        self.generator = generator
        self.content_type = content_type


class NotModified:
    # the file the client already holds: 304, no body, just the ETag
    def __init__(self, etag):
        self.etag = etag


def _redact_query(s):
    # "GET /?k=secret HTTP/1.1" -> "GET /?[REDACTED] HTTP/1.1" so a sign-in link's
    # token never lands in the access log.
    return re.sub(r"(\S+\s+\S*)\?(\S+)(\s+HTTP)", r"\1?[REDACTED]\3", s)


class Handler(BaseHTTPRequestHandler):
    server_version = "NEXORA"

    def log_message(self, fmt, *args):
        # the default prints the request line verbatim; strip the query string
        # before it reaches the journal (a ?k= token would sit there forever).
        args = tuple(_redact_query(a) if isinstance(a, str) else a for a in args)
        sys.stderr.write("%s - - [%s] %s\n"
                         % (self.address_string(), self.log_date_time_string(), fmt % args))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def _dispatch(self, method):
        split = urllib.parse.urlsplit(self.path)
        query = {}
        for key, vals in urllib.parse.parse_qs(split.query).items():
            if key not in query:  # first value wins
                query[key] = vals[0]
        if self._gate(method, split.path, query):
            # P43 gate answered this request (401 or the sign-in page); do not dispatch
            return
        if method == "GET" and (split.path == "/lib" or split.path.startswith("/lib/")):
            # static assets (P35 mediapipe): served fresh, never a JSON route
            try:
                self._reply(_serve_lib(self, split.path))
            except ApiError as e:
                self._send_json(e.status, {"ok": False, "error": e.message})
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception:
                traceback.print_exc()
                self._send_json(500, {"ok": False, "error": "internal error"})
            return
        fn = ROUTES.get((method, split.path))
        if fn is None:
            allow = sorted(m for (m, p) in ROUTES if p == split.path)
            if allow:
                # the path is real, the method is not: 405 + Allow, never 404
                self._send_json(405, {"ok": False, "error": "method not allowed"},
                                {"Allow": ", ".join(allow)})
            else:
                self._send_json(404, {"ok": False, "error": "no such route"})
            return
        try:
            body = self._read_body(method, split.path)
            self._reply(fn(self, query, body))
        except ApiError as e:
            self._send_json(e.status, {"ok": False, "error": e.message})
        except (BrokenPipeError, ConnectionResetError):
            # the client is gone; there is nothing left to answer with
            self.close_connection = True
        except Exception:
            # logged to stderr (the request log); the client gets a generic message
            traceback.print_exc()
            self._send_json(500, {"ok": False, "error": "internal error"})

    def _read_body(self, method, path):
        if method not in BODY_METHODS:
            return None
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return None
        try:
            length = int(length_header)
        except ValueError:
            raise ApiError(400, "invalid Content-Length")
        if length > MAX_BODY:
            # Drain what was declared first (see DRAIN_CAP): the close then
            # has no unread data to RST it with, and the 413 gets through.
            remaining = min(length, DRAIN_CAP)
            while remaining > 0:
                chunk = self.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise ApiError(413, "body too large")
        raw = self.rfile.read(length) if length else b""
        if path in RAW_BODY_PATHS:
            return raw
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            raise ApiError(400, "invalid JSON")
        if not isinstance(value, dict):
            raise ApiError(400, "body must be a JSON object")
        return value

    def _reply(self, result):
        if isinstance(result, NotModified):
            self._send_not_modified(result.etag)
        elif isinstance(result, Raw):
            self._send_json_like(200, result.body, result.content_type, result.headers)
        elif isinstance(result, Stream):
            self.send_response(200)
            self.send_header("Content-Type", result.content_type)
            self.send_header("Cache-Control", "no-cache")  # live output must never be replayed from cache
            self._emit_auth_cookie()
            self.end_headers()
            try:
                for chunk in result.generator:
                    self.wfile.write(chunk if isinstance(chunk, (bytes, bytearray))
                                     else str(chunk).encode())
                    self.wfile.flush()
            except Exception:
                # a stream that dies mid-way dies with the socket; the log keeps why
                traceback.print_exc()
        elif isinstance(result, dict):
            if "ok" not in result:
                result = {"ok": True, **result}
            self._send_json(200, result)
        else:
            # a bare return would silently produce nothing; fail the contract loudly
            self._send_json(500, {"ok": False,
                                  "error": "handler must return a dict, Raw, or Stream"})

    def _send_json(self, status, obj, extra_headers=None):
        self._send_json_like(status, json.dumps(obj).encode(), "application/json", extra_headers)

    def _send_json_like(self, status, payload, content_type, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, val in (extra_headers or {}).items():
            self.send_header(key, val)
        self._emit_auth_cookie()
        self.end_headers()
        self.wfile.write(payload)


    def _send_not_modified(self, etag):
        # a 304 carries no body; omitting Content-Length keeps it clean
        self.send_response(304)
        self.send_header("ETag", etag)
        self.end_headers()

    # ---- P43 token gate ----------------------------------------------------
    # Off by default; NEXORA_AUTH=*** arms it. One server serves page and API, so
    # the gate covers both. /api/ping stays open for uptime checks. The token comes
    # from NEXORA_TOKEN or a 0600 file, never the database, never a log.
    _AUTH_COOKIE = "nexora_token"

    def _gate(self, method, path, query):
        # True means the gate already replied (401 / sign-in page); False = allow on.
        if (os.environ.get("NEXORA_AUTH") or "").strip() != "on":
            return False
        if path == "/api/ping":
            return False  # exempt, so an uptime check never goes red
        expected = self._expected_token()
        if not expected:
            self._gate_deny(path)  # armed but no token configured: fail closed
            return True
        if self._token_matches(expected, query):
            if query.get("k") == expected:
                # a ?k= link is the one-tap path: plant the cookie that keeps the
                # phone signed in (one tap, not single-use)
                self._pending_cookie = (self._AUTH_COOKIE, expected)
            return False
        self._gate_deny(path)
        return True

    def _expected_token(self):
        tok = (os.environ.get("NEXORA_TOKEN") or "").strip()
        if tok:
            return tok
        here = os.path.dirname(os.path.abspath(__file__))
        for name in (".nexora-secrets",):
            pth = os.path.abspath(os.path.join(here, os.pardir, name))
            try:
                with open(pth, "r", encoding="utf-8") as f:
                    tok = f.read().strip()
            except OSError:
                continue
            if tok:
                return tok
        return ""

    def _token_matches(self, expected, query):
        if (self.headers.get("X-Auth-Token") or "").strip() == expected:
            return True
        m = re.match(r"Bearer\s+(.+)", self.headers.get("Authorization") or "")
        if m and m.group(1).strip() == expected:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self._AUTH_COOKIE and v.strip() == expected:
                return True
        return query.get("k") == expected

    def _gate_deny(self, path):
        # the page (a browser) gets a sign-in form; anything else gets JSON 401
        if path in ("/", "/index.html"):
            self._serve_signin()
        else:
            self._send_json(401, {"ok": False, "error": "authentication required"})

    def _serve_signin(self):
        page = (
            "<!doctype html><html><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>NEXORA · Sign in</title>"
            "<style>body{font:15px/1.5 system-ui,sans-serif;background:#0b0e14;color:#e6e9f0;"
            "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}"
            "form{background:#141925;padding:28px 32px;border-radius:12px;box-shadow:0 8px 30px #0008}"
            "h1{margin:0 0 4px;font-size:20px}p{margin:0 0 18px;color:#9aa4b8;font-size:13px}"
            "input{padding:10px 12px;width:240px;border:1px solid #2a3245;border-radius:8px;"
            "background:#0b0e14;color:#e6e9f0}button{padding:10px 18px;margin-left:8px;border:0;"
            "border-radius:8px;background:#5b8cff;color:#fff;font-weight:600;cursor:pointer}</style>"
            "</head><body><form method=get action=/><h1>NEXORA</h1>"
            "<p>Authentication required. Enter your token, or use your sign-in link.</p>"
            "<div><input name=k placeholder='token' autocomplete=off required>"
            "<button type=submit>Sign in</button></div></form></body></html>"
        )
        self._send_json_like(200, page.encode(), "text/html; charset=utf-8",
                             {"Cache-Control": "no-store"})

    def _emit_auth_cookie(self):
        pending = getattr(self, "_pending_cookie", None)
        if pending:
            self.send_header("Set-Cookie", "%s=%s; HttpOnly; SameSite=Lax; Path=/" % pending)
            self._pending_cookie = None


@route("GET", "/api/ping")
def ping(req, query, body):
    return {"uptime_s": time.time() - STARTED}


def _serve_dashboard(req):
    # read fresh each request (a swapped-in template is served with no restart);
    # ETag from the file's stamp + size so an unchanged reload is a 304; gzip
    # only when the browser asks for it.
    try:
        st = os.stat(DASHBOARD)
    except OSError:
        raise ApiError(404, "dashboard.html is missing at ~/nexora/dashboard.html")
    etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
    inm = (req.headers.get("If-None-Match") or "").strip()
    if inm and (etag in inm or inm == "*"):
        return NotModified(etag)
    with open(DASHBOARD, "rb") as f:
        raw = f.read()
    extra = {"ETag": etag, "Cache-Control": "no-cache"}
    if "gzip" in (req.headers.get("Accept-Encoding") or "").lower() and len(raw) > 1024:
        body = gzip.compress(raw, mtime=0)
        extra["Content-Encoding"] = "gzip"
        extra["Vary"] = "Accept-Encoding"
    else:
        body = raw
    return Raw(body, "text/html; charset=utf-8", extra)


# P35: Hand-mode mediapipe assets live in ~/nexora/lib and are served at the
# root-relative path the dashboard fetches from (/lib/mediapipe/...). The page
# looks for them relative to itself, so they must be reachable from the root.
LIB_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       os.pardir, "lib"))
LIB_TYPES = {
    ".mjs": "text/javascript; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".wasm": "application/wasm",
    ".task": "application/octet-stream",
}


def _serve_lib(req, url_path):
    # serve one file under ~/nexora/lib, refusing anything that escapes the root
    rel = urllib.parse.unquote(url_path)[len("/lib/"):].lstrip("/\\")
    full = os.path.abspath(os.path.join(LIB_ROOT, rel))
    if full != LIB_ROOT and not full.startswith(LIB_ROOT + os.sep):
        raise ApiError(400, "path outside /lib")
    if not os.path.isfile(full):
        raise ApiError(404, "no such file under /lib")
    ext = os.path.splitext(full)[1].lower()
    content_type = LIB_TYPES.get(ext, "application/octet-stream")
    with open(full, "rb") as f:
        body = f.read()
    st = os.stat(full)
    etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
    inm = (req.headers.get("If-None-Match") or "").strip()
    if inm and (etag in inm or inm == "*"):
        return NotModified(etag)
    extra = {"ETag": etag, "Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"}
    return Raw(body, content_type, extra)


@route("GET", "/")
def index_root(req, query, body):
    return _serve_dashboard(req)


@route("GET", "/index.html")
def index_named(req, query, body):
    return _serve_dashboard(req)


# Every subject of the API, in order of build. Modules that are not on disk yet
# are skipped, so the server starts from today and picks each one up as it lands.
# A module that IS on disk and still fails to import must crash startup loudly.
MODULES = (
    "roster", "settings", "avatars", "chat", "voice", "missions",
    "workforce", "cron", "docs", "health", "traffic", "files",
    "terminal", "models",
)


def _load_modules():
    here = os.path.dirname(os.path.abspath(__file__))
    loaded = 0
    for name in MODULES:
        if not os.path.exists(os.path.join(here, name + ".py")):
            continue
        mod = importlib.import_module(name)
        mod.register(route, ApiError)
        loaded += 1
    return loaded


class NEXORAServer(ThreadingHTTPServer):
    # default allow_reuse_address is the trap: on Windows SO_REUSEADDR lets a
    # SECOND instance bind the same live port instead of failing, so the busy
    # port check below never fired. We want the loud failure.
    allow_reuse_address = False


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8800
    loaded = _load_modules()
    try:
        httpd = NEXORAServer(("127.0.0.1", port), Handler)
    except OSError:
        # a raw traceback here would read as a broken build; it is a busy port
        print(f"{port} is already in use")
        raise SystemExit(1)
    print(f"NEXORA api on http://127.0.0.1:{port} | routes: {len(ROUTES)} | modules loaded: {loaded}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
