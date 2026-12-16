"""Chat: one real hermes turn per message, remembered per agent."""
import base64
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

import company
import knowledge
import roster
import soc_grp_directory
import store
import vault

SOURCE = "nexora"  # Stored with dashboard messages for history and activity.
MAX_TEXT = 6000
TIMEOUT_S = 300
FILE_DIR = store.DATA / "chat-files"


def _directory_context():
    return soc_grp_directory.POLICY + "\n\n" if company.current_slug() == company.MAIN else ""


MAX_FILE, MAX_TOTAL, MAX_FILES = 8 * 1024 * 1024, 16 * 1024 * 1024, 4
IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
ID_RE = re.compile(r"^[0-9a-f]{32}$")
CODE_RE = re.compile(r"^[A-Za-z0-9]{2,4}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_turns(
  id INTEGER PRIMARY KEY, agent TEXT NOT NULL, conv TEXT, source TEXT NOT NULL,
  role TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', at REAL NOT NULL, ms INTEGER,
  files TEXT, thinking INTEGER NOT NULL DEFAULT 0, channel TEXT);
CREATE INDEX IF NOT EXISTS chat_turns_agent ON chat_turns(agent, source, id);
CREATE TABLE IF NOT EXISTS chat_conv(agent TEXT PRIMARY KEY, gen INTEGER NOT NULL DEFAULT 0);
"""

_locks = {}
_locks_guard = threading.Lock()
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]")
# The CLI prints these to stdout AHEAD of the answer even with -Q, so without
# stripping every reply would open with a warning the agent never said.
_NOISE = re.compile(r"^\s*(session_id:|.*tirith|warning[: ]|\[warn|⚠|note: )", re.I)


def _lock(profile):
    with _locks_guard:
        return _locks.setdefault((company.current_slug(), profile), threading.Lock())


def hermes_bin():
    home = Path.home()
    candidates = [Path("/usr/local/bin/hermes"), home / ".local/bin/hermes", Path("/usr/bin/hermes")]
    if os.name == "nt":
        apps = home / "AppData/Local/Microsoft/WindowsApps"
        candidates.extend(sorted(apps.glob("*/app/resources/agent-payload/bin/hermes*")))
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return shutil.which("hermes")


def clean(out):
    out = _ANSI.sub("", out).replace("\r", "")
    lines = out.split("\n")
    # Noise only ever sits above the answer; an answer that happens to
    # contain the word "warning" later must survive.
    i = 0
    while i < len(lines) and (not lines[i].strip() or _NOISE.match(lines[i])):
        i += 1
    kept = [l for l in lines[i:] if not l.startswith("session_id:")]
    return "\n".join(kept).strip()


def conv_name(code, suffix=""):
    row = store.one("SELECT gen FROM chat_conv WHERE agent=?", (code,))
    gen = row["gen"] if row else 0
    return "nexora-%s%s%s" % (code.lower(), suffix, "-%d" % gen if gen else "")


def _cmd(profile, conv, image=None):
    exe = hermes_bin()
    if not exe:
        raise RuntimeError("Hermes was not found in its install directories or on PATH")
    cmd = [exe]
    if profile != "default":
        cmd += ["-p", profile]  # before the chat verb; the default profile takes no -p
    # The text goes over stdin (--query-file -), not as -q: a message that starts
    # with "-" is otherwise read by argparse as a flag, and argv shows up in ps.
    # Let Hermes choose a source supported by its installed gateway. The
    # conversation title identifies the dashboard session across turns.
    cmd += ["chat", "--query-file", "-", "-Q", "-c", conv, "--create-if-missing"]
    if image:
        cmd += ["--image", image]
    return cmd


def run_turn(profile, conv, text, image=None):
    """One turn is one hermes subprocess, run to completion. Returns (reply, ms).
    One turn at a time per agent; different agents run in parallel."""
    text = text[:MAX_TEXT + 10000]  # the message is already capped; this leaves room for vault notes in front of it
    cmd = _cmd(profile, conv, image)
    with _lock(profile):
        t0 = time.time()
        try:
            p = subprocess.run(cmd, input=text, capture_output=True, text=True,
                               timeout=TIMEOUT_S, cwd=str(Path.home()), env=company.env())
        except subprocess.TimeoutExpired:
            raise RuntimeError("The agent did not answer within %d seconds" % TIMEOUT_S)
        ms = int((time.time() - t0) * 1000)
    reply = clean(p.stdout)
    # Success is judged by the reply, not the exit code: hermes exits 0 with no output.
    if not reply:
        tail = clean(p.stderr)[-300:]
        raise RuntimeError("The agent returned no reply" + (": " + tail if tail else ""))
    return reply, ms


def _sse(event, payload):
    return "event: %s\ndata: %s\n\n" % (event, json.dumps(payload, ensure_ascii=False))


def _stream_chat_turn(profile, conv, prompt, image, turn_id, dropped):
    """Stream Hermes JSONL text deltas to the browser and persist the final answer."""
    lock = _lock(profile)
    acquired = False
    process = None
    finished = False
    reply_parts = []
    stderr_tail = bytearray()
    t0 = time.monotonic()
    try:
        yield _sse("status", {"message": "Starting the agent…"})
        acquired = lock.acquire(timeout=TIMEOUT_S)
        if not acquired:
            raise RuntimeError("This agent is still answering another request. Try again shortly.")
        command = _cmd(profile, conv, image) + ["--format", "stream-json"]
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, encoding="utf-8", errors="replace", bufsize=1,
                                       cwd=str(Path.home()), env=company.env())
        except OSError as exc:
            raise RuntimeError("Could not start the Hermes agent: " + str(exc)) from exc

        lines = queue.Queue()

        def read_stdout():
            try:
                for line in process.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        def read_stderr():
            while True:
                block = process.stderr.read(2048)
                if not block:
                    return
                stderr_tail.extend(block.encode("utf-8", "replace"))
                if len(stderr_tail) > 8192:
                    del stderr_tail[:-8192]

        stdout_thread = threading.Thread(target=read_stdout, name="chat-stream-stdout", daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, name="chat-stream-stderr", daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError("Hermes stopped before accepting the question.") from exc

        result = None
        stdout_done = False
        while not stdout_done:
            if time.monotonic() - t0 > TIMEOUT_S:
                process.kill()
                process.wait()
                raise RuntimeError("The agent did not answer within %d seconds." % TIMEOUT_S)
            try:
                line = lines.get(timeout=0.25)
            except queue.Empty:
                continue
            if line is None:
                stdout_done = True
                continue
            try:
                item = json.loads(line)
            except (TypeError, ValueError):
                continue
            kind = item.get("type") if isinstance(item, dict) else None
            if kind == "text" and isinstance(item.get("text"), str):
                delta = item["text"]
                if delta:
                    reply_parts.append(delta)
                    yield _sse("text", {"delta": delta})
            elif kind == "result":
                result = item
            elif kind == "tool_use":
                name = str(item.get("name") or "tool")[:64]
                yield _sse("status", {"message": "Using " + name + "…"})
            elif kind == "tool_result":
                yield _sse("status", {"message": "Continuing the answer…"})

        return_code = process.wait(timeout=5)
        stdout_thread.join(timeout=1)
        stderr_thread.join(timeout=1)
        if return_code != 0 or (result and result.get("exit_code", 0) != 0):
            error = clean(stderr_tail.decode("utf-8", "replace"))[-300:]
            raise RuntimeError(error or "The agent could not finish this answer.")
        final_reply = clean(str((result or {}).get("text") or "")) or clean("".join(reply_parts))
        if not final_reply:
            error = clean(stderr_tail.decode("utf-8", "replace"))[-300:]
            raise RuntimeError(error or "The agent returned no reply.")
        streamed = "".join(reply_parts)
        if final_reply != streamed:
            yield _sse("replace", {"text": final_reply})
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        store.execute("UPDATE chat_turns SET text=?, ms=?, thinking=0, at=? WHERE id=?",
                      (final_reply, elapsed_ms, time.time(), turn_id))
        finished = True
        payload = {"ms": elapsed_ms}
        if dropped:
            payload["left_behind"] = dropped
        yield _sse("done", payload)
    except GeneratorExit:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        partial = "".join(reply_parts).strip()
        if partial:
            store.execute("UPDATE chat_turns SET text=?, thinking=0, at=? WHERE id=?",
                          (partial + "\n\n[Response interrupted]", time.time(), turn_id))
        else:
            store.execute("DELETE FROM chat_turns WHERE id=?", (turn_id,))
        finished = True
        raise
    except Exception as exc:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        store.execute("DELETE FROM chat_turns WHERE id=?", (turn_id,))
        finished = True
        yield _sse("error", {"message": str(exc) or "The agent could not finish this answer."})
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if not finished:
            store.execute("DELETE FROM chat_turns WHERE id=?", (turn_id,))
        if acquired:
            lock.release()


def ask(code, text, suffix="-mission"):
    """Used by the planner and by hire probes: a conversation of their own, so
    they never appear in the owner's chat history."""
    ag = roster.by_code(code)
    if not ag:
        raise RuntimeError("No such agent: %s" % code)
    store.ensure(_SCHEMA, "chat")
    return run_turn(ag["profile"], "nexora-%s%s" % (code.lower(), suffix), text)


def _save_files(files, ApiError):
    """Returns (kept, dropped, image_path). Limits are on DECODED size, applied
    in order: file size, then count, then running total. Nothing is dropped silently."""
    kept, dropped, total = [], [], 0
    if not isinstance(files, list):
        return kept, dropped, None
    FILE_DIR.mkdir(parents=True, exist_ok=True)
    for f in files:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "file")[:120]
        data_url = f.get("data") or ""
        try:
            data = base64.b64decode(data_url.split(",", 1)[1] if "," in data_url else data_url)
        except ValueError:
            dropped.append({"name": name, "reason": "its data was not valid base64"})
            continue
        if len(data) > MAX_FILE:
            dropped.append({"name": name, "reason": "over the 8 MB per file limit"})
        elif len(kept) >= MAX_FILES:
            dropped.append({"name": name, "reason": "over the 4 files per message limit"})
        elif total + len(data) > MAX_TOTAL:
            dropped.append({"name": name, "reason": "over the 16 MB per message limit"})
        else:
            # Keep the original extension: Hermes decides what an image is from
            # the name, and an id with no .png comes back as "Not a supported image file".
            ext = re.sub(r"[^A-Za-z0-9]", "", name.rsplit(".", 1)[1].lower())[:8] if "." in name else ""
            fid = secrets.token_hex(16)
            path = FILE_DIR / (fid + ("." + ext if ext else ""))
            path.write_bytes(data)
            total += len(data)
            kept.append({"name": name, "type": f.get("type") or mimetypes.guess_type(name)[0] or "application/octet-stream",
                         "size": len(data), "url": "/api/chat/file?id=" + fid, "_path": str(path), "_ext": ext})
    image = next((k["_path"] for k in kept if k["_ext"] in IMAGE_EXT), None)
    return kept, dropped, image


def register(route, ApiError):
    from server import AUTH_ON, Raw, Stream
    store.ensure(_SCHEMA, "chat")

    def agent_of(code):
        if not isinstance(code, str) or not CODE_RE.match(code):
            raise ApiError(400, "agent must be an agent code")
        ag = roster.by_code(code)
        if not ag:
            raise ApiError(404, "No such agent: " + code)
        return ag

    def directory_reply(req, request, code):
        host = req.headers.get("Host", "").lower()
        port = req.server.server_port
        authorized = (AUTH_ON and company.current_slug() == company.MAIN
                      and host in (f"127.0.0.1:{port}", f"localhost:{port}")
                      and req.headers.get("Origin", "").lower() == f"http://{host}")
        return {"reply": soc_grp_directory.answer(request, authorized=authorized),
                "agent": code, "ms": 0, "transient": True}

    def directory_stream(req, request, code):
        yield _sse("status", {"message": "Checking live Active Directory…"})
        result = directory_reply(req, request, code)
        yield _sse("text", {"delta": result["reply"]})
        yield _sse("done", result)

    @route("POST", "/api/chat")
    def chat(req, query, body):
        ag = agent_of(body.get("agent"))
        text = body.get("text")
        if not isinstance(text, str) or (not text.strip() and not body.get("files")):
            raise ApiError(400, "text is required")
        if company.current_slug() == company.MAIN:
            if directory_request := soc_grp_directory.directory_request(text):
                return directory_reply(req, directory_request, ag["code"])
        kept, dropped, image = _save_files(body.get("files"), ApiError)
        prompt = _directory_context() + vault.customer_context(text, ag["code"]) + knowledge.context(text) + text[:MAX_TEXT]
        extra = [k for k in kept if k["_path"] != image]
        if extra:
            prompt += "\n\nAttached files (open them with your file tools):\n" + "\n".join(
                "- %s (%s) at %s" % (k["name"], k["type"], k["_path"]) for k in extra)
        public = [{k: v for k, v in x.items() if not k.startswith("_")} for x in kept]
        conv = conv_name(ag["code"])
        now = time.time()
        store.execute("INSERT INTO chat_turns(agent,conv,source,role,text,at,files,channel) VALUES(?,?,?,?,?,?,?,?)",
                      (ag["code"], conv, SOURCE, "you", text, now, json.dumps(public), body.get("channel")))
        tid, _ = store.execute("INSERT INTO chat_turns(agent,conv,source,role,text,at,thinking) VALUES(?,?,?,?,?,?,1)",
                               (ag["code"], conv, SOURCE, "agent", "", now))
        try:
            reply, ms = run_turn(ag["profile"], conv, prompt, image)
        except RuntimeError as e:
            store.execute("DELETE FROM chat_turns WHERE id=?", (tid,))
            raise ApiError(502, str(e))
        store.execute("UPDATE chat_turns SET text=?, ms=?, thinking=0, at=? WHERE id=?",
                      (reply, ms, time.time(), tid))
        out = {"reply": reply, "agent": ag["code"], "ms": ms}
        if dropped:
            out["left_behind"] = dropped
        return out

    @route("POST", "/api/chat/stream")
    def chat_stream(req, query, body):
        ag = agent_of(body.get("agent"))
        text = body.get("text")
        if not isinstance(text, str) or (not text.strip() and not body.get("files")):
            raise ApiError(400, "text is required")
        if company.current_slug() == company.MAIN:
            if directory_request := soc_grp_directory.directory_request(text):
                return Stream(directory_stream(req, directory_request, ag["code"]))
        kept, dropped, image = _save_files(body.get("files"), ApiError)
        prompt = _directory_context() + vault.customer_context(text, ag["code"]) + knowledge.context(text) + text[:MAX_TEXT]
        extra = [item for item in kept if item["_path"] != image]
        if extra:
            prompt += "\n\nAttached files (open them with your file tools):\n" + "\n".join(
                "- %s (%s) at %s" % (item["name"], item["type"], item["_path"]) for item in extra)
        public = [{key: value for key, value in item.items() if not key.startswith("_")} for item in kept]
        conv = conv_name(ag["code"])
        now = time.time()
        store.execute("INSERT INTO chat_turns(agent,conv,source,role,text,at,files,channel) VALUES(?,?,?,?,?,?,?,?)",
                      (ag["code"], conv, SOURCE, "you", text, now, json.dumps(public), body.get("channel")))
        turn_id, _ = store.execute("INSERT INTO chat_turns(agent,conv,source,role,text,at,thinking) VALUES(?,?,?,?,?,?,1)",
                                   (ag["code"], conv, SOURCE, "agent", "", now))
        return Stream(_stream_chat_turn(ag["profile"], conv, prompt, image, turn_id, dropped))

    @route("GET", "/api/chat/history")
    def history(req, query, body):
        ag = agent_of(query.get("agent"))
        try:
            limit = max(1, min(500, int(query.get("limit", 80))))
        except ValueError:
            raise ApiError(400, "limit must be a number")
        conv = conv_name(ag["code"])
        first = "nexora-%s" % ag["code"].lower()
        # Untagged turns count as the first conversation.
        rows = store.query(
            "SELECT * FROM chat_turns WHERE agent=? AND source=? AND (conv=? OR (conv IS NULL AND ?=?)) "
            "ORDER BY id DESC LIMIT ?", (ag["code"], SOURCE, conv, conv, first, limit))
        rows.reverse()  # most recent N, handed back oldest first
        return {"messages": [{"role": r["role"], "text": r["text"], "at": r["at"], "ms": r["ms"],
                              "files": json.loads(r["files"] or "[]"), "thinking": bool(r["thinking"])}
                             for r in rows]}

    @route("GET", "/api/chat/activity")
    def activity(req, query, body):
        profile = query.get("profile", "itsm-reporting")
        if profile != "itsm-reporting":
            raise ApiError(400, "Flow activity is available for the ITSM Reporting Agent only.")
        ag = next((item for item in roster.roster()["agents"] if item["profile"] == profile), None)
        if not ag:
            return {"agent": None, "messages": []}
        try:
            limit = max(1, min(60, int(query.get("limit", 30))))
        except ValueError:
            raise ApiError(400, "limit must be a number")
        rows = store.query("SELECT id,role,text,at,ms,thinking FROM chat_turns "
                           "WHERE agent=? AND source=? AND role IN ('you','agent') "
                           "ORDER BY id DESC LIMIT ?", (ag["code"], SOURCE, limit))
        rows.reverse()
        return {"agent": ag["code"], "messages": [
            {"id": row["id"], "role": row["role"], "text": row["text"][:500], "at": row["at"],
             "ms": row["ms"], "thinking": bool(row["thinking"])} for row in rows]}

    @route("POST", "/api/chat/forget")
    def forget(req, query, body):
        ag = agent_of(body.get("agent"))
        # A new session name; nothing under ~/.hermes is deleted.
        store.execute("INSERT INTO chat_conv(agent,gen) VALUES(?,1) ON CONFLICT(agent) DO UPDATE SET gen=gen+1",
                      (ag["code"],))
        store.audit("operator", "chat.forget", {"agent": ag["code"]})
        return {"agent": ag["code"], "conversation": conv_name(ag["code"])}

    @route("GET", "/api/chat/file")
    def chat_file(req, query, body):
        fid = query.get("id", "")
        if not ID_RE.match(fid):
            raise ApiError(400, "Invalid file id")
        base = FILE_DIR.resolve()
        for p in base.glob(fid + "*"):
            p = p.resolve()
            if base in p.parents and p.is_file():
                ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "max-age=86400"}
                if not (ctype.startswith("image/") or ctype == "application/pdf"):
                    # Never let an uploaded .html render as a page on our origin.
                    headers["Content-Disposition"] = 'attachment; filename="%s"' % quote(p.name)
                    ctype = "application/octet-stream"
                return Raw(p.read_bytes(), ctype, headers)
        raise ApiError(404, "Not found")
