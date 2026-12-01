#!/usr/bin/env python3
# A real shell behind SSE. The architecture is fixed, not implied:
#
#   ONE reader thread per session owns the pty master and writes into a 64 KB
#   ring buffer; streams read the ring, never the fd.
#
# Anything else loses output written while no tab is connected, and two tabs
# race for the same bytes. Every chunk gets a monotonic sequence number, which
# is the SSE event id; Last-Event-ID replays from there, and a chunk that has
# fallen off the ring is reported as a gap rather than papered over.
#
# pty.fork / os.killpg / TIOCSWINSZ are POSIX. This module also has to IMPORT
# on hosts without them, so the pty pieces are guarded behind POSIX: there the
# shell routes run for real; elsewhere they answer with a clear 501 instead of
# faking a shell. The ring, the SSE framing and the quick commands are pure
# Python and work everywhere.

import base64
import errno
import json
import os
import signal
import struct
import threading
import time
import uuid

import store

try:
    import pty
    import fcntl
    import termios
    POSIX = True
except ImportError:
    POSIX = False

# server.py is the only module with Stream; it is loaded as __main__ (see the
# sys.modules pin there), so `import server` resolves to that one object. The
# fallback only ever exists in a test harness that imports this module alone.
try:
    import server
    Stream = server.Stream
except Exception:  # pragma: no cover - standalone test import only
    class Stream:
        def __init__(self, generator, content_type):
            self.generator = generator
            self.content_type = content_type

DATA_DIR = store.DB_DIR
COMMANDS_PATH = os.path.join(DATA_DIR, "quick-commands.json")

RING_BYTES = 64 * 1024    # the ring holds 64 KB per session
IDLE_LIMIT = 3600         # close a session nobody has touched in an hour
HEARTBEAT_S = 15          # SSE comment heartbeat: idle is not a dead proxy
RUNTIMES = ("shell", "bash", "python", "node")
MAX_COMMANDS = 30
LABEL_MAX = 40
COMMAND_MAX = 500

_sessions = {}            # id -> session dict
_sessions_lock = threading.Lock()
_commands_lock = threading.Lock()
_janitor_started = False

ApiError = None           # bound by register()


def _now():
    return time.time()


# ------------------------------------------------------------ ring buffer
class Ring:
    """64 KB of (seq, bytes) chunks, oldest first, seq strictly monotonic."""

    def __init__(self, capacity=RING_BYTES):
        self.capacity = capacity
        self.chunks = []          # list of [seq, bytes]
        self.size = 0
        self.first_seq = None
        self.last_seq = None
        self._lock = threading.Lock()

    def append(self, data):
        if not data:
            return None
        with self._lock:
            self.last_seq = (self.last_seq or 0) + 1
            if self.first_seq is None:
                self.first_seq = self.last_seq
            self.chunks.append([self.last_seq, bytes(data)])
            self.size += len(data)
            # Evict oldest first until back under the limit, always keeping the
            # newest chunk (a single oversized chunk is kept whole, never split).
            while self.size > self.capacity and len(self.chunks) > 1:
                old_seq, old = self.chunks.pop(0)
                self.size -= len(old)
                self.first_seq = old_seq + 1
            return self.last_seq

    def snapshot_after(self, after_seq):
        # (gap, gap_n, [(seq, bytes) with seq > after_seq, in order])
        # gap means some chunk the client never saw has fallen off the ring.
        with self._lock:
            gap = False
            gap_n = 0
            if (self.first_seq is not None and after_seq is not None
                    and after_seq + 1 < self.first_seq):
                gap = True
                gap_n = self.first_seq - after_seq - 1
            out = [(seq, data) for seq, data in self.chunks if seq > after_seq]
            return gap, gap_n, out


# ------------------------------------------------------------ helpers
def _open_session(body):
    runtime = body.get("runtime")
    if runtime not in RUNTIMES:
        raise ApiError(400, "runtime must be one of: " + ", ".join(RUNTIMES))
    try:
        cols = int(body.get("cols") or 80)
        rows = int(body.get("rows") or 24)
    except (TypeError, ValueError):
        raise ApiError(400, "cols and rows must be integers")
    if cols < 1 or rows < 1:
        raise ApiError(400, "cols and rows must be positive")

    # If the page names a live session, reuse it (resumed: true).
    sid = body.get("id")
    if sid:
        with _sessions_lock:
            existing = _sessions.get(sid)
        if existing and not existing["exited"]:
            existing["last_active"] = _now()
            return existing, True
        if existing:  # exited: clear the tombstone before forking a fresh one
            _close_session(existing)

    if not POSIX:
        raise ApiError(501, "terminal needs a POSIX pty; this host has none")

    pid, master_fd = pty.fork()
    if pid == 0:
        # Child: stdin/stdout/stderr are already the slave pty (pty.fork set
        # up the controlling terminal). TERM must be 256-color or xterm.js
        # renders no colour at all.
        os.environ["TERM"] = "xterm-256color"
        try:
            os.execvp(_runtime_cmd(runtime)[0], _runtime_cmd(runtime))
        except Exception:
            os._exit(127)

    # Parent: we own the master fd and the child pid.
    sid = sid or uuid.uuid4().hex[:12]
    sess = {
        "id": sid,
        "pid": pid,
        "fd": master_fd,
        "runtime": runtime,
        "cols": cols,
        "rows": rows,
        "ring": Ring(),
        "cond": threading.Condition(),
        "created_at": _now(),
        "last_active": _now(),
        "exited": False,
        "closed": False,
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "host": os.uname().nodename,
    }
    with _sessions_lock:
        _sessions[sid] = sess
    threading.Thread(target=_reader, args=(sess,), name="term-%s" % sid, daemon=True).start()
    _resize(sess, cols, rows)
    return sess, False


def _runtime_cmd(runtime):
    # A login shell, per the spec; the REPLs start interactive.
    if runtime == "bash":
        return ["/bin/bash", "-l"]
    if runtime == "shell":
        return [os.environ.get("SHELL") or "/bin/bash", "-l"]
    if runtime == "python":
        return ["python3", "-i"]
    if runtime == "node":
        return ["node", "-i"]
    raise ApiError(400, "unknown runtime: %s" % runtime)


def _reader(sess):
    # This thread owns the pty master. os.read here raising EIO is the shell
    # dying - the normal end of a pty read - so it is the exit path, not an
    # error worth logging as one.
    fd = sess["fd"]
    ring = sess["ring"]
    try:
        while True:
            try:
                data = os.read(fd, 4096)
            except OSError as e:
                if e.errno == errno.EIO:
                    break
                raise
            if not data:
                break
            ring.append(data)
            with sess["cond"]:
                sess["cond"].notify_all()
    finally:
        sess["exited"] = True
        _reap(sess)
        try:
            os.close(fd)
        except OSError:
            pass
        with sess["cond"]:
            sess["cond"].notify_all()


def _reap(sess):
    # Reaping is two jobs; this one makes sure we do not collect a zombie for
    # the life of the process.
    if not POSIX:
        return
    if sess.get("reaped"):
        return
    sess["reaped"] = True
    try:
        os.waitpid(sess["pid"], 0)
    except (ChildProcessError, OSError):
        pass  # already reaped, or not a child of this process


def _resize(sess, cols, rows):
    if not POSIX:
        return
    try:
        fcntl.ioctl(sess["fd"], termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except (OSError, ValueError):
        pass  # a resize on a closed/dead pty is a race, not a fault
    sess["cols"] = cols
    sess["rows"] = rows


def _input_write(sess, data):
    if not POSIX:
        raise ApiError(501, "terminal needs a POSIX pty; this host has none")
    view = data if isinstance(data, (bytes, bytearray)) else str(data).encode()
    sent = 0
    while sent < len(view):
        try:
            n = os.write(sess["fd"], view[sent:sent + 65536])
        except OSError as e:
            if e.errno == errno.EIO:
                raise ApiError(410, "the shell has already exited")
            raise ApiError(500, "write to the shell failed")
        if n <= 0:
            break
        sent += n
    sess["last_active"] = _now()


def _gone(pid):
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _close_session(sess):
    # End the session: signal the process GROUP, not the pid, or the shell's
    # own children outlive it. SIGHUP, then SIGTERM, then SIGKILL.
    if sess.get("closed"):
        return
    sess["closed"] = True
    pid = sess["pid"]
    if POSIX:
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGKILL):
            if _gone(pid):
                break
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                break
            if sig is signal.SIGKILL:
                break
            time.sleep(0.5)
    sess["exited"] = True
    _reap(sess)
    try:
        os.close(sess["fd"])
    except OSError:
        pass
    with _sessions_lock:
        _sessions.pop(sess["id"], None)
    with sess["cond"]:
        sess["cond"].notify_all()


def _janitor():
    # The second reaping job: close sessions nobody has streamed from in an
    # hour, and give any exited session left in the table a reap.
    while True:
        time.sleep(30)
        now = time.time()
        stale = []
        with _sessions_lock:
            for s in _sessions.values():
                if not s.get("exited") and now - s.get("last_active", now) > IDLE_LIMIT:
                    stale.append(s)
        for s in stale:
            _close_session(s)
        with _sessions_lock:
            for s in _sessions.values():
                if s.get("exited"):
                    _reap(s)


def _get_session(sid):
    if not sid:
        raise ApiError(400, "need an id")
    with _sessions_lock:
        s = _sessions.get(sid)
    if s is None:
        raise ApiError(404, "no such session")
    return s


# ------------------------------------------------------------ SSE framing
def _sse(seq, b64):
    # No event name: the page reads with EventSource.onmessage, which never
    # fires for a named event. The id IS the sequence number.
    return ("id: %d\ndata: %s\n\n" % (seq, b64)).encode()


def _sse_named(event, payload):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(payload))).encode()


def _stream_gen(sess, last_id):
    ring = sess["ring"]
    after = last_id if last_id is not None else 0
    gap, gap_n, replay = ring.snapshot_after(after)
    if gap and last_id is not None:
        # A reconnecting tab whose position fell off the ring: say how much was
        # dropped rather than pretending it is still there. A fresh tab (no
        # Last-Event-ID) simply gets whatever the ring still holds.
        yield _sse_named("gap", {"dropped": gap_n, "last_seen": last_id})
    sent = after
    for seq, data in replay:
        yield _sse(seq, base64.b64encode(data).decode())
        sent = seq
    last_yield = time.time()
    while True:
        with sess["cond"]:
            while not sess["exited"]:
                if ring.snapshot_after(sent)[2]:
                    break
                if time.time() - last_yield >= HEARTBEAT_S:
                    break
                sess["cond"].wait(timeout=1.0)
        new = ring.snapshot_after(sent)[2]
        if new:
            for seq, data in new:
                yield _sse(seq, base64.b64encode(data).decode())
                sent = seq
            last_yield = time.time()
            continue
        if sess["exited"]:
            break
        yield b": hb\n\n"      # comment heartbeat
        last_yield = time.time()
    yield _sse_named("exit", {"id": sess["id"]})


# ------------------------------------------------------------ quick commands
def _load_commands():
    if os.path.exists(COMMANDS_PATH):
        with open(COMMANDS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    return []


def _save_commands(lst):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = COMMANDS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(lst, f, ensure_ascii=False, indent=2)
    os.replace(tmp, COMMANDS_PATH)


# ------------------------------------------------------------ routes
def register(route, ApiErrorCls):
    global ApiError
    ApiError = ApiErrorCls

    @route("POST", "/api/terminal/open")
    def open_session(req, query, body):
        sess, resumed = _open_session(body or {})
        return {"ok": True, "resumed": resumed, "session": {
            "id": sess["id"], "pid": sess["pid"], "user": sess["user"], "host": sess["host"]}}

    @route("GET", "/api/terminal/stream")
    def stream(req, query, body):
        sess = _get_session(query.get("id"))
        last_id = None
        le = req.headers.get("Last-Event-ID") if hasattr(req, "headers") else None
        if le:
            try:
                last_id = int(le)
            except ValueError:
                last_id = None
        sess["last_active"] = _now()
        return Stream(_stream_gen(sess, last_id), "text/event-stream")

    @route("POST", "/api/terminal/input")
    def terminal_input(req, query, body):
        body = body or {}
        sess = _get_session(body.get("id"))
        if body.get("data") is None:
            raise ApiError(400, "need data")
        _input_write(sess, body["data"])
        return {"ok": True, "written": True}

    @route("POST", "/api/terminal/resize")
    def terminal_resize(req, query, body):
        body = body or {}
        sess = _get_session(body.get("id"))
        try:
            cols = int(body.get("cols") or sess["cols"])
            rows = int(body.get("rows") or sess["rows"])
        except (TypeError, ValueError):
            raise ApiError(400, "cols and rows must be integers")
        if cols < 1 or rows < 1:
            raise ApiError(400, "cols and rows must be positive")
        _resize(sess, cols, rows)
        return {"ok": True, "cols": cols, "rows": rows}

    @route("POST", "/api/terminal/close")
    def terminal_close(req, query, body):
        sess = _get_session((body or {}).get("id"))
        _close_session(sess)
        return {"ok": True, "closed": True}

    @route("GET", "/api/terminal/list")
    def terminal_list(req, query, body):
        with _sessions_lock:
            out = [{
                "id": s["id"], "pid": s["pid"], "runtime": s["runtime"],
                "user": s["user"], "host": s["host"],
                "cols": s["cols"], "rows": s["rows"],
                "created_at": s["created_at"],
                "ring_bytes": s["ring"].size,
                "exited": s["exited"],
            } for s in _sessions.values()]
        return {"ok": True, "sessions": out, "count": len(out)}

    @route("GET", "/api/terminal/commands")
    def commands_get(req, query, body):
        with _commands_lock:
            lst = _load_commands()
        return {"ok": True, "commands": lst, "count": len(lst)}

    @route("POST", "/api/terminal/commands")
    def commands_post(req, query, body):
        body = body or {}
        with _commands_lock:
            lst = _load_commands()
            if "remove" in body:
                idx = body["remove"]
                if not isinstance(idx, int) or idx < 0 or idx >= len(lst):
                    raise ApiError(404, "no command at that id")
                lst.pop(idx)
                _save_commands(lst)
                return {"ok": True, "removed": True, "count": len(lst)}
            label = body.get("label")
            command = body.get("command")
            if not label or not command:
                raise ApiError(400, "need label and command")
            if len(label) > LABEL_MAX:
                raise ApiError(400, "label is %d chars, max %d" % (len(label), LABEL_MAX))
            if len(command) > COMMAND_MAX:
                raise ApiError(400, "command is %d chars, max %d" % (len(command), COMMAND_MAX))
            if len(lst) >= MAX_COMMANDS:
                raise ApiError(400, "at most %d commands" % MAX_COMMANDS)
            item = {"id": len(lst), "label": label, "command": command}
            lst.append(item)
            _save_commands(lst)
            return {"ok": True, "added": True, "count": len(lst), "command": item}

    global _janitor_started
    if not _janitor_started:
        _janitor_started = True
        threading.Thread(target=_janitor, name="term-janitor", daemon=True).start()
