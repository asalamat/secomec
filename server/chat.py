"""chat.py — one turn to one agent, end to end.

A turn is exactly one hermes subprocess, run to completion (300 s), with its
stdout and stderr sent to files (never a pipe) in its own session. The CLI
prints the reply when it exits, so we judge success by the reply TEXT, not the
exit code: hermes exits 0 with no output, which is a failure we must surface.

The command is built as a list, and ``-p <profile>`` goes BEFORE the chat verb
— written any other way the CLI reads the text as "not a hermes command" and
exits 2. The default profile takes no ``-p`` at all.

The reply comes back dirty even with -Q: a banner, a box frame, a Reasoning
panel, a "Resume this session with" footer, ANSI colour, and the CLI's own
warning lines ("tirith security scanner enabled but not available") can all
sit ahead of the answer. We strip all of it, and we strip the one
``session_id: <id>`` line (older Hermes prints it on stderr) so a reply never
opens with a session id.

A "reply" that tells the caller to run ``hermes auth`` (or any hermes command)
is Hermes failing on stdout, not the agent speaking: it is raised as one plain
error and never saved as the agent's words.

One conversation per agent. The continuing name lives in our own table; if the
agent's newest Telegram session was used after our last turn (or our last turn
continued it) we resume that session instead and mirror the owner's text and
the reply to it (Bot API sendMessage). Different agents run in parallel; one
turn at a time per profile, held on a per-profile lock.

Our own state (the turns) lives in the shared store under ~/nexora/data.
Hermes' state.db is read-only to us — we only ever launch the CLI, which
manages its own state.
"""

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import roster
import store

# Same resolution as the rest of the server: $HERMES_HOME when set, ~/.hermes
# otherwise. Resolved once here and used everywhere; this module must not
# scatter a second answer.
HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))

# One turn is one subprocess, run to completion. The CLI prints the reply when
# it exits; 300 s is the ceiling for a single answer.
TURN_TIMEOUT_S = 300

# Cap what we send. Beyond this the CLI is unreliable and the owner's intent
# is unchanged, so we send the first 6000 characters rather than the whole
# essay — a cap, not a silent drop of the request itself.
SEND_CAP = 6000

# Where the per-turn stdout/stderr files go: our own scratch under
# ~/nexora/data, never inside Hermes' state.
_RUN_DIR = Path(__file__).resolve().parent.parent / "data" / "runs"

# Kept attachments (prompt 18): our own data dir, never mixed with Hermes state.
FILE_DIR = Path(__file__).resolve().parent.parent / "data" / "chat-files"

# The literal we record under. History filters on exactly this string; a
# different string silently returns empty forever, so it is a fixed constant.
SOURCE = "nexora"

# File-name extensions Hermes will treat as an image for --image.
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

# Attachment limits, measured on the DECODED size. Application order is fixed:
# per-file size, then the count, then the running message total.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_FILES = 4

# Our own history table: every turn we send and get back, in the shared nexora
# store (never in Hermes' state.db, which is read-only to us). The next prompt
# reads history back through the store's normal query() layer.
CHAT_DDL = """
CREATE TABLE IF NOT EXISTS chat_turns (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    agent TEXT NOT NULL,
    profile TEXT NOT NULL,
    channel TEXT,
    source TEXT NOT NULL DEFAULT 'nexora',
    conv_name TEXT,
    session_id TEXT,
    text TEXT NOT NULL,
    reply TEXT,
    ms INTEGER,
    ok INTEGER NOT NULL,
    error TEXT,
    files TEXT
);
CREATE TABLE IF NOT EXISTS chat_conv (
    profile TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    last_forget REAL
);
CREATE TABLE IF NOT EXISTS chat_files (
    id TEXT PRIMARY KEY,
    filename TEXT,
    name TEXT,
    type TEXT,
    size INTEGER,
    created REAL
);
"""
store.ensure(CHAT_DDL, "chat")


def _migrate():
    # A chat_turns table written before prompt 17 has no source/conv_name/files
    # columns. Add them, then backfill source: every existing row was sent by
    # us, so all of them are ours. Never touches Hermes' state.db.
    try:
        have = {r["name"] for r in store.query("PRAGMA table_info(chat_turns)")}
        for col in ("source", "conv_name", "files"):
            if col not in have:
                store.execute("ALTER TABLE chat_turns ADD COLUMN " + col + " TEXT")
        n = store.execute("UPDATE chat_turns SET source = 'nexora' WHERE source IS NULL")[1]
        if n:
            store.audit("chat", "schema_backfilled_source", {"rows": n})
    except Exception as e:
        store.audit("chat", "schema_migrate_failed", {"reason": str(e)[:200]})


_migrate()

# CLI plumbing that is NOT the agent's words. A line is dropped when it starts
# with one of these (case-insensitive); the list is the union of what this
# Hermes prints on stdout ahead of the answer and what older Hermses print on
# stderr. Box-drawing and the Reasoning panel are matched separately below.
_CLI_LINE = re.compile(
    r"^\s*(?:"
    r"session_id\s*:"
    r"|tirith\b"
    r"|security\s+scanner"
    r"|resume\s+this\s+session"
    r"|starting\s+fresh"
    r"|found\s+but\s+has\s+no\s+messages"
    r"|creating\s+a\s+new\s+session"
    r"|session\s+.*found"
    r")",
    re.IGNORECASE,
)
# ANSI escape sequences: CSI, OSC, and the lone ESC forms the CLI may emit.
_ANSI = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-_]"
)
# Box-drawing / panel characters: a line built out of these is a frame, not
# prose. We drop a whole line only when it is mostly frame, so a reply that
# happens to mention a box glyph still survives.
_BOX = set("─│┌┐└┘├┤┬┴┼╭╮╯╰━┃┏┓┗┛┣┫┳┻╋┠┨┯┷┿╂╖╕╔╗╚╝╠╣╦╩╬")
# A "reply" that is really Hermes telling us to run a hermes command: auth,
# login, setup, or a bare "run hermes …". Kept narrow on purpose — a real agent
# that merely discusses hermes in a longer answer must not trip this.
_HERMES_FAIL = re.compile(
    r"(?i)"
    r"(?:run|use|execute|try)\s+hermes\b"
    r"|\bhermes\s+(?:auth|login|setup|init|start|stop|gateway|config|models)\b"
    r"|you\s+must\s+run\b"
    r"|please\s+run\b"
)


def _strip_ansi(text):
    return _ANSI.sub("", text)


def _is_cli_line(line):
    """True when a single line is CLI plumbing, not the agent's words."""
    if not line.strip():
        return False
    if _CLI_LINE.match(line):
        return True
    if line.lstrip().lower().startswith("reasoning"):
        return True
    # A line that is mostly box-drawing is a frame, not prose.
    visible = [c for c in line if not c.isspace()]
    if visible and sum(c in _BOX for c in visible) / len(visible) >= 0.4:
        return True
    return False


def _clean_reply(stdout_text, stderr_text):
    """Reduce the CLI's two streams to the agent's answer plus its session id.

    The answer is whatever the CLI wrote that is not CLI plumbing. We scan
    stdout first (where the answer lives); stderr is scanned only to recover
    the session id and to pick up an answer that a build chose to emit there.
    """
    def _lines(text):
        if not text:
            return []
        return [
            _strip_ansi(ln)
            for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        ]

    body = [ln for ln in _lines(stdout_text) if not _is_cli_line(ln)]
    if not "".join(body).strip():
        # Answer landed on stderr (older build): take its non-plumbing lines.
        body = [ln for ln in _lines(stderr_text) if not _is_cli_line(ln)]
    reply = "\n".join(body).strip()

    session_id = None
    for text in (stdout_text, stderr_text):
        if not text:
            continue
        m = re.search(r"session_id\s*:\s*(\S+)", text)
        if m:
            session_id = m.group(1)
            break
    return reply, session_id


def _find_hermes():
    """Return the hermes executable path, or None. Never raises.

    Never a bare "hermes": a scheduler or systemd does not put the user's
    ~/.local/bin on PATH, so a PATH-only lookup can silently run nothing. We
    try the known install locations first (Unix order, then the Windows store
    install), then fall back to a PATH lookup that still yields an absolute
    path.
    """
    home = Path.home()
    candidates = [
        Path("/usr/local/bin/hermes"),
        home / ".local" / "bin" / "hermes",
        Path("/usr/bin/hermes"),
    ]
    # Windows store install: <AppData>/Local/…/WindowsApps/<vendor>*/…/bin/hermes
    apps = home / "AppData" / "Local" / "Microsoft" / "WindowsApps"
    if apps.is_dir():
        candidates.extend(
            p for p in sorted(apps.glob("*/app/resources/agent-payload/bin/hermes*"))
        )
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    p = shutil.which("hermes")
    if p:
        return p
    return None


# ---------------------------------------------------- pure helpers (17 / 18)
_FID_RE = re.compile(r"^[0-9a-f]{32}$")


def _is_fid(s):
    return isinstance(s, str) and bool(_FID_RE.match(s))


def _default_conv_name(code):
    # The continuing conversation name for an agent; a forget replaces it with
    # a name Hermes has never used.
    return "nexora-" + code


def _current_conv_name(profile, code):
    row = store.one("SELECT name FROM chat_conv WHERE profile = ?", (profile,))
    if row and row.get("name"):
        return row["name"]
    return _default_conv_name(code)


def _parse_files(s):
    # A turn's saved files as [{name,type,size,url}]; never raises.
    if not s:
        return []
    try:
        data = json.loads(s)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if isinstance(item, dict):
            out.append({k: item.get(k) for k in ("name", "type", "size", "url")})
    return out


def _thinking(code):
    # True while that agent's turn is still running: the row was recorded
    # before the CLI started and still has no outcome. This also survives a
    # server restart mid-answer, so a reload keeps polling until it settles.
    row = store.one(
        "SELECT 1 AS x FROM chat_turns "
        "WHERE agent=? AND source=? AND ok=0 AND reply IS NULL AND error IS NULL "
        "ORDER BY at DESC, id DESC LIMIT 1",
        (code, SOURCE),
    )
    return row is not None


def _telegram_lines(profile, code, last_forget, windows):
    # The agent's Telegram lines since the last forget, outside any dashboard
    # turn's window. Best effort: no state.db, no telegram session, or a missing
    # table all yield [] — never an error, never a crash.
    path = (HERMES if profile == "default" else HERMES / "profiles" / profile) / "state.db"
    if not path.is_file():
        return []
    try:
        con = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)
        try:
            con.row_factory = sqlite3.Row
            sess = con.execute(
                "SELECT id FROM sessions WHERE source = 'telegram' "
                "AND COALESCE(archived, 0) = 0 "
                "ORDER BY last_activity_at DESC, started_at DESC LIMIT 1",
            ).fetchone()
            if not sess:
                return []
            rows = con.execute(
                "SELECT role, content, timestamp FROM messages "
                "WHERE session_id=? AND COALESCE(active,1)=1 AND COALESCE(compacted,0)=0 "
                "AND (display_kind IS NULL OR display_kind != 'hidden') "
                "ORDER BY timestamp ASC",
                (sess["id"],),
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    out = []
    for r in rows:
        ts = r["timestamp"]
        if ts is None:
            continue
        if last_forget is not None and ts < last_forget:
            continue
        if any(lo <= ts <= hi for lo, hi in windows):
            continue
        text = (r["content"] or "").strip()
        if not text:
            continue
        out.append({
            "role": "you" if r["role"] == "user" else "agent",
            "text": text,
            "at": ts,
            "ms": None,
            "files": [],
        })
    return out


def _decode_data_url(data):
    # data is a FileReader data: URL; the real bytes begin after the first comma.
    if not isinstance(data, str) or "," not in data:
        return None
    try:
        return base64.b64decode(data.split(",", 1)[1])
    except (ValueError, TypeError):
        return None


def _plan_attachments(files):
    # Keep files in arrival order, dropping the ones over the limits and naming
    # the limit each hit. The message still goes regardless; nothing is dropped
    # silently.
    parsed = []
    dropped = []
    for f in files:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "attachment")
        mtype = str(f.get("type") or "")
        raw = _decode_data_url(f.get("data"))
        if raw is None:
            dropped.append({"name": name, "type": mtype, "size": 0, "limit": "decode"})
            continue
        parsed.append({"name": name, "type": mtype, "raw": raw, "size": len(raw)})
    kept = []
    for p in parsed:  # 1) per-file size
        if p["size"] > MAX_FILE_BYTES:
            dropped.append({"name": p["name"], "type": p["type"], "size": p["size"], "limit": "file_size"})
        else:
            kept.append(p)
    for p in kept[MAX_FILES:]:  # 2) count
        dropped.append({"name": p["name"], "type": p["type"], "size": p["size"], "limit": "count"})
    kept = kept[:MAX_FILES]
    total = sum(p["size"] for p in kept)  # 3) running message total
    while len(kept) > 1 and total > MAX_MESSAGE_BYTES:
        p = kept.pop()
        total -= p["size"]
        dropped.append({"name": p["name"], "type": p["type"], "size": p["size"], "limit": "message_size"})
    if total > MAX_MESSAGE_BYTES:
        p = kept.pop()
        dropped.append({"name": p["name"], "type": p["type"], "size": p["size"], "limit": "message_size"})
    return kept, dropped


def _save_kept(kept):
    FILE_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for p in kept:
        fid = uuid.uuid4().hex  # 32 hex chars
        ext = os.path.splitext(p["name"])[1].lower()
        fname = fid + ext
        (FILE_DIR / fname).write_bytes(p["raw"])
        store.execute(
            "INSERT OR REPLACE INTO chat_files (id, filename, name, type, size, created) "
            "VALUES (?,?,?,?,?,?)",
            (fid, fname, p["name"], p["type"], p["size"], time.time()),
        )
        saved.append({
            "name": p["name"], "type": p["type"], "size": p["size"],
            "url": "/api/chat/file?id=" + fid,
            "path": str(FILE_DIR / fname), "ext": ext,
        })
    return saved


def register(route, ApiError):
    """Wire chat's routes. ApiError is the server's class (isinstance-safe)."""
    _RUN_DIR.mkdir(parents=True, exist_ok=True)

    def hermes_bin():
        # Resolve lazily per turn: a missing binary is a clean 500 on the chat
        # call, not a crash at import that takes the whole dashboard down.
        path = _find_hermes()
        if not path:
            raise ApiError(500, "hermes binary not found in the known install locations or on PATH")
        return path

    # One turn at a time per profile; different agents run in parallel. The
    # dict is keyed by profile and guarded so two threads never mint two locks
    # for the same seat.
    _locks = {}
    _locks_guard = threading.Lock()

    def _profile_lock(profile):
        with _locks_guard:
            lk = _locks.get(profile)
            if lk is None:
                lk = threading.Lock()
                _locks[profile] = lk
            return lk

    # ------------------------------------------------------------------ agents
    def _resolve(agent):
        """Map the page's agent identifier to (profile, code) via the roster.

        Accepts the code, the profile, or the display name — the page holds
        all three — and normalises to the profile (drives -p) and the code
        (drives the conversation name). Unknown agents are a 400 that names the
        seats the page could actually be talking to.
        """
        if not isinstance(agent, str) or not agent.strip():
            raise ApiError(400, "agent is required: an agent code, profile, or name")
        key = agent.strip().lower()
        agents = roster.roster()["agents"]
        found = None
        for a in agents:
            if key in (a["code"].lower(), a["profile"].lower(), a["name"].lower()):
                found = a
                break
        if found is None:
            known = ", ".join(sorted({a["profile"] for a in agents})) or "none"
            raise ApiError(400, f"unknown agent: {agent!r}; known seats: {known}")
        return found["profile"], found["code"]

    # --------------------------------------------------------- state.db (ro)
    def _state_db(profile):
        return (HERMES if profile == "default" else HERMES / "profiles" / profile) / "state.db"

    def _ro_query(profile, sql, args=()):
        path = _state_db(profile)
        if not path.is_file():
            return []
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()

    def _newest_telegram(profile):
        rows = _ro_query(
            profile,
            "SELECT id, chat_id, thread_id, last_activity_at FROM sessions "
            "WHERE source = 'telegram' AND COALESCE(archived,0)=0 "
            "ORDER BY last_activity_at DESC, started_at DESC LIMIT 1",
        )
        return rows[0] if rows else None

    def _last_nexora_activity(profile):
        rows = _ro_query(
            profile,
            "SELECT MAX(last_activity_at) AS t FROM sessions WHERE source = 'nexora'",
        )
        t = rows[0]["t"] if rows else None
        return t if isinstance(t, (int, float)) else None

    def _should_continue_telegram(profile):
        """Decide whether the agent's newest Telegram session owns the thread.

        It does when it was used after our last turn on the nexora
        conversation, or when our last turn already continued it (its session
        id matches the stored nexora session). Otherwise we keep using the
        `nexora-<agent>` name.
        """
        tg = _newest_telegram(profile)
        if not tg:
            return None
        last_nexora = _last_nexora_activity(profile)
        if last_nexora is not None and (tg.get("last_activity_at") or 0) <= last_nexora:
            return None
        # Our own table is authoritative for "did we just continue it".
        ours = store.one(
            "SELECT session_id FROM chat_turns WHERE profile=? AND session_id IS NOT NULL "
            "ORDER BY at DESC, id DESC LIMIT 1",
            (profile,),
        )
        if ours and ours["session_id"] == tg["id"]:
            return tg
        return tg

    # --------------------------------------------------------------- sending
    def _telegram_token():
        # The token lives in the resolved Hermes home's .env (the spec's
        # ~/.hermes/.env, which on this host is $HERMES_HOME/.env).
        for name in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN", "TELEGRAM_TOKEN",
                     "HERMES_TELEGRAM_TOKEN"):
            v = os.environ.get(name)
            if v:
                return v.strip()
        env_file = HERMES / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if re.search(r"telegram|bot", k, re.I):
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
        return None

    def _md_to_html(md):
        """Turn the reply's Markdown into parse_mode HTML for the mirror."""
        # Escape first so the bot API never sees a stray < > &.
        html = (md.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        html = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html)
        html = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", html)
        html = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", html)
        html = re.sub(r"^###\s+(.*)$", r"<b>\1</b>", html, flags=re.M)
        html = re.sub(r"^##\s+(.*)$", r"<b>\1</b>", html, flags=re.M)
        html = re.sub(r"^#\s+(.*)$", r"<b>\1</b>", html, flags=re.M)
        links = re.findall(r"\[([^\]]+)\]\(([^)\s]+)\)", html)
        for label, url in links:
            html = html.replace(f"[{label}]({url})",
                                f'<a href="{url}">{label}</a>')
        return html.strip()

    def _post_telegram(chat_id, thread_id, text):
        """Send one message to the owner's Telegram; log, never fail, the turn."""
        token = _telegram_token()
        if not token:
            store.audit("chat", "telegram_mirror_failed",
                        {"chat_id": str(chat_id), "reason": "no bot token"})
            return False
        payload = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
        }
        # Thread 1 has no message_thread_id; only deeper threads do.
        try:
            tid = int(thread_id)
        except (TypeError, ValueError):
            tid = 0
        if tid and tid != 1:
            payload["message_thread_id"] = tid
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = json.loads(r.read().decode("utf-8", "replace"))
            if body.get("ok"):
                return True
            store.audit("chat", "telegram_mirror_failed",
                        {"chat_id": str(chat_id), "reason": str(body.get("description"))[:200]})
            return False
        except Exception as e:  # network / http error: log, never fail the turn
            store.audit("chat", "telegram_mirror_failed",
                        {"chat_id": str(chat_id), "reason": str(e)[:200]})
            return False

    # ------------------------------------------------------------- the turn
    def _run_turn(profile, code, user_text, send_text, tg, image_path=None, files_out=None):
        """Execute one hermes turn and return (reply, session_id, ms).

        Records the outgoing message in the store BEFORE the subprocess starts
        (so a dashboard that restarts mid-answer can still find it and pick the
        reply up from state.db), then updates that row with the outcome.
        user_text is what we store and mirror (clean); send_text is what hermes
        gets (user text plus the attachment block); image_path drives --image.
        """
        now = time.time()
        run_id = f"{int(now * 1000)}-{os.getpid()}"
        out_path = _RUN_DIR / (run_id + ".out")
        err_path = _RUN_DIR / (run_id + ".err")
        conv_name = _current_conv_name(profile, code)

        # Record before we run: the row is the durable marker of an in-flight
        # turn. ok=0 / reply=NULL until the CLI returns.
        turn_id = store.execute(
            "INSERT INTO chat_turns (at, agent, profile, channel, source, conv_name, "
            "session_id, text, reply, ms, ok, error, files) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, code, profile, "dashboard", SOURCE, conv_name, None, user_text,
             None, None, 0, None, json.dumps(files_out) if files_out else None),
        )[0]

        bin_path = hermes_bin()
        cmd = [bin_path, "chat", "-q", send_text, "-Q", "--source", SOURCE]
        if tg is not None:
            cmd += ["--resume", tg["id"]]
        else:
            cmd += ["-c", conv_name, "--create-if-missing"]
        if image_path:
            cmd += ["--image", image_path]
        if profile and profile != "default":
            # -p must sit before the chat verb; the default profile takes none.
            cmd = [bin_path, "-p", profile] + cmd[1:]

        start = time.monotonic()
        proc = None
        failed = False
        try:
            with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
                # Own session, files not pipes, full timeout.
                proc = subprocess.Popen(
                    cmd,
                    stdout=out_f,
                    stderr=err_f,
                    stdin=subprocess.DEVNULL,
                    cwd=str(HERMES),
                    close_fds=True,
                )
                try:
                    proc.wait(timeout=TURN_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    failed = True
                    store.audit("chat", "turn_timeout",
                                {"agent": code, "profile": profile, "ms": int((time.monotonic() - start) * 1000)})
                    store.execute(
                        "UPDATE chat_turns SET ok=0, error=?, ms=? WHERE id=?",
                        ("timed out after %ds" % TURN_TIMEOUT_S,
                         int((time.monotonic() - start) * 1000), turn_id),
                    )
                    raise ApiError(504, f"hermes did not finish within {TURN_TIMEOUT_S} s")
        except OSError as e:
            store.audit("chat", "turn_spawn_failed", {"agent": code, "profile": profile, "reason": str(e)[:200]})
            store.execute("UPDATE chat_turns SET ok=0, error=? WHERE id=?",
                          ("failed to start hermes: %s" % e, turn_id))
            raise ApiError(500, "failed to start hermes: %s" % e)

        ms = int((time.monotonic() - start) * 1000)
        try:
            out_text = out_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            out_text = ""
        try:
            err_text = err_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            err_text = ""
        # Keep the files for a while for the operator; they are ours to prune.
        reply, session_id = _clean_reply(out_text, err_text)

        # A reply that is really Hermes telling us to run a hermes command is a
        # failure, not the agent's words.
        if _HERMES_FAIL.search(reply):
            detail = (reply or err_text or "hermes returned a command, not an answer").strip()[:500]
            store.audit("chat", "turn_hermes_failure", {"agent": code, "profile": profile, "detail": detail})
            store.execute(
                "UPDATE chat_turns SET ok=0, error=?, ms=?, session_id=COALESCE(session_id,?) WHERE id=?",
                ("hermes failed: " + detail[:480], ms, session_id, turn_id),
            )
            raise ApiError(502, "hermes returned a command instead of an answer: " + detail)

        if not reply:
            tail = (err_text or out_text or "").strip().replace("\n", " ")
            detail = ("hermes produced no answer (exit %s)%s"
                      % (proc.returncode if proc else "?",
                         (" — " + tail[:300]) if tail else ""))
            store.audit("chat", "turn_empty_reply",
                        {"agent": code, "profile": profile, "exit": proc.returncode if proc else None,
                         "tail": tail[:300]})
            store.execute(
                "UPDATE chat_turns SET ok=0, error=?, ms=?, session_id=COALESCE(session_id,?) WHERE id=?",
                (detail[:480], ms, session_id, turn_id),
            )
            raise ApiError(502, detail)

        store.execute(
            "UPDATE chat_turns SET reply=?, ms=?, ok=1, error=NULL, "
            "session_id=COALESCE(?, session_id) WHERE id=?",
            (reply, ms, session_id, turn_id),
        )

        # Mirror to the owner's Telegram when this conversation lives there.
        if tg is not None:
            _post_telegram(tg["chat_id"], tg.get("thread_id"), user_text)
            _post_telegram(tg["chat_id"], tg.get("thread_id"), _md_to_html(reply))

        return reply, session_id, ms

    # --------------------------------------------------------- startup pickup
    def _recover_inflight():
        """Complete turns left half-written by a dashboard that died mid-answer.

        Hermes keeps the reply in its own state.db, so nothing is lost — we just
        fetch it back into our record. Best effort: a failure here is logged,
        never fatal to the server starting.
        """
        try:
            cutoff = time.time() - 6 * 3600
            rows = store.query(
                "SELECT id, profile, session_id FROM chat_turns "
                "WHERE ok=0 AND reply IS NULL AND at > ? "
                "ORDER BY at DESC LIMIT 50",
                (cutoff,),
            )
        except Exception as e:
            store.audit("chat", "recovery_scan_failed", {"reason": str(e)[:200]})
            return
        for r in rows:
            sid = r["session_id"]
            reply = None
            if sid:
                got = _ro_query(
                    r["profile"],
                    "SELECT content FROM messages WHERE session_id=? AND role='assistant' "
                    "AND COALESCE(active,1)=1 AND COALESCE(compacted,0)=0 "
                    "ORDER BY timestamp DESC, id DESC LIMIT 1",
                    (sid,),
                )
                if got and got[0].get("content"):
                    reply = got[0]["content"].strip()
            if not reply:
                continue
            try:
                store.execute(
                    "UPDATE chat_turns SET reply=?, ok=1, "
                    "error='recovered from state.db' WHERE id=?",
                    (reply, r["id"]),
                )
                store.audit("chat", "turn_recovered", {"id": r["id"], "profile": r["profile"]})
            except Exception as e:
                store.audit("chat", "recovery_write_failed",
                            {"id": r["id"], "reason": str(e)[:200]})

    _recover_inflight()

    # ----------------------------------------------------------------- routes
    @route("POST", "/api/chat")
    def chat(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        agent = body.get("agent")
        text = body.get("text")
        channel = body.get("channel")

        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "text is required")
        profile, code = _resolve(agent)

        user_text = text.strip()
        files_in = body.get("files")
        files_in = files_in if isinstance(files_in, list) else []
        kept, dropped = _plan_attachments(files_in)
        saved = _save_kept(kept) if kept else []
        image_path = next((s["path"] for s in saved if s["ext"] in IMAGE_EXTS), None)
        files_out = [{"name": s["name"], "type": s["type"], "size": s["size"], "url": s["url"]}
                     for s in saved]

        # Cap the clean user text; the attachment block is small and appended
        # after. The turn row stores the clean text, so the owner's words are
        # never lost even if the combined send trips the cap.
        send_text = user_text[:SEND_CAP]
        if saved:
            block = "\n[Attachments kept with this turn]"
            for s in saved:
                block += "\n- " + s["name"] + " (" + (s["type"] or "unknown type") + ") — " + s["path"]
            send_text = (send_text + block)[:SEND_CAP]

        # One turn at a time per profile; different agents in parallel.
        lock = _profile_lock(profile)
        if not lock.acquire(timeout=TURN_TIMEOUT_S + 30):
            raise ApiError(429, f"another turn to {profile} is still running; try again")
        try:
            tg = _should_continue_telegram(profile)
            reply, session_id, ms = _run_turn(profile, code, user_text, send_text, tg,
                                              image_path, files_out)
        finally:
            lock.release()

        store.audit("chat", "turn",
                    {"agent": code, "profile": profile, "channel": channel or "dashboard",
                     "ms": ms, "session_id": session_id,
                     "mirrored": tg is not None,
                     "files": files_out,
                     "files_dropped": [{"name": d["name"], "type": d["type"],
                                        "size": d["size"], "limit": d["limit"]}
                                       for d in dropped]})
        return {
            "ok": True,
            "reply": reply,
            "agent": code,
            "ms": ms,
            "session_id": session_id,
            "conversation": _current_conv_name(profile, code),
            "mirrored": tg is not None,
            "files": files_out,
            "files_dropped": [{"name": d["name"], "type": d["type"],
                               "size": d["size"], "limit": d["limit"]}
                              for d in dropped],
        }

    @route("GET", "/api/chat/history")
    def history(req, query, body):
        agent = (query.get("agent") or "").strip()
        if not agent:
            raise ApiError(400, "agent is required: ?agent=<code|profile|name>")
        try:
            limit = int(query.get("limit", "80"))
        except (TypeError, ValueError):
            limit = 80
        limit = max(1, min(limit, 500))
        profile, code = _resolve(agent)

        cur = _current_conv_name(profile, code)
        # Untagged rows belong to the FIRST conversation, so they show only while
        # we're still on that default name. A forget moves us to a fresh name,
        # and that new conversation shows only its own (initially empty) turns:
        # "New conversation holds on a reload."
        if cur == _default_conv_name(code):
            where = "agent=? AND source=? AND (conv_name=? OR conv_name IS NULL)"
        else:
            where = "agent=? AND source=? AND conv_name=?"
        # Only the current conversation name's turns; source is the literal
        # "nexora" — anything else is a different integration and never shows.
        rows = store.query(
            "SELECT at, text, reply, ms, files, channel, source, conv_name "
            "FROM chat_turns WHERE " + where +
            " ORDER BY at DESC, id DESC LIMIT ?",
            (code, SOURCE, cur, limit),
        )
        rows.reverse()  # we selected newest-first; hand back oldest-first

        # Dashboard turns' time windows, to keep out the Telegram lines inside
        # them (the owner sent the same line through both).
        windows = [(r["at"], (r["at"] or 0) + (r["ms"] or 0) / 1000.0) for r in rows]
        conv = store.one("SELECT last_forget FROM chat_conv WHERE profile=?", (profile,))
        last_forget = conv.get("last_forget") if conv else None

        messages = []
        for r in rows:
            at = r["at"]
            f = _parse_files(r["files"])
            messages.append({"role": "you", "text": r["text"], "at": at, "ms": None, "files": f})
            reply = (r["reply"] or "").strip()
            if reply:
                messages.append({"role": "agent", "text": reply, "at": at,
                                 "ms": r["ms"], "files": []})

        messages.extend(_telegram_lines(profile, code, last_forget, windows))
        messages.sort(key=lambda m: (m["at"] or 0, m["role"] != "you"))

        return {
            "agent": code,
            "profile": profile,
            "conversation": _current_conv_name(profile, code),
            "thinking": _thinking(code),
            "messages": messages,
        }

    @route("POST", "/api/chat/forget")
    def forget(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        agent = body.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            raise ApiError(400, "agent is required")
        profile, code = _resolve(agent)
        # A name Hermes has never used: nexora-<code>-<unix time>. The next turn
        # opens a fresh conversation under it. We never delete anything under
        # ~/.hermes — we only stop continuing the old name — and we record the
        # time so an older Telegram conversation is not resumed.
        now = int(time.time())
        name = "nexora-%s-%d" % (code, now)
        store.execute(
            "INSERT INTO chat_conv (profile, name, last_forget) VALUES (?,?,?) "
            "ON CONFLICT(profile) DO UPDATE "
            "SET name=excluded.name, last_forget=excluded.last_forget",
            (profile, name, now),
        )
        store.audit("chat", "forget", {"agent": code, "profile": profile, "name": name})
        return {"agent": code, "profile": profile, "conversation": name, "at": now}

    @route("GET", "/api/chat/file")
    def chat_file(req, query, body):
        import server  # Raw is the handler's way out of JSON; lazy to avoid import coupling
        fid = (query.get("id") or "").strip()
        if not _is_fid(fid):
            raise ApiError(400, "id must be a 32-hex attachment id")
        row = store.one("SELECT filename, name, type FROM chat_files WHERE id=?", (fid,))
        if not row:
            raise ApiError(404, "no such attachment")
        # Resolve and confirm containment before opening: a filename that
        # escaped the chat-files dir is a 404, never a file read.
        path = (FILE_DIR / row["filename"]).resolve()
        if not path.is_relative_to(FILE_DIR.resolve()) or not path.is_file():
            raise ApiError(404, "attachment not in the chat-files directory")
        data = path.read_bytes()
        ctype = (row["type"] or "").strip()
        if not ctype or ctype == "application/octet-stream":
            import mimetypes
            ctype = mimetypes.guess_type(row["filename"])[0] or "application/octet-stream"
        name = row["name"] or row["filename"]
        try:
            disp = "attachment; filename*=UTF-8''" + urllib.parse.quote(name)
        except Exception:
            disp = "attachment"
        return server.Raw(data, ctype, {"Content-Disposition": disp})
