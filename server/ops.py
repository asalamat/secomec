"""The firm's improvement log: what went wrong, what was slow, what an agent wished it had, in one list to review.

Three sources feed one table (ops_issues), merged by fingerprint so a repeat adds to a count instead of a new row:
  1. agents, by the log_issue tool (ops_mcp.py), which appends to NEXORA/Ops/agent-notes.jsonl;
  2. the logs of every agent: tool errors, slow tools, failed cards, prompts cut short by the local model;
  3. the Review page, where the operator marks an item fixed or ignored.
NEXORA/Ops/REVIEW.md is rewritten from the open items, so the next review (or any agent) can just read that file.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

import company
import roster
import store

OPS = company.LazyPath("vault") / "NEXORA" / "Ops"
KINDS = ("error", "slow", "friction", "suggestion", "quality")
SEVERITIES = ("high", "medium", "low")
SLOW_S = 20
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_issues(
  id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, severity TEXT NOT NULL,
  agent TEXT NOT NULL, tool TEXT NOT NULL DEFAULT '', matter TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '', source TEXT NOT NULL, first_at REAL NOT NULL, last_at REAL NOT NULL,
  count INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ops_status ON ops_issues(status, last_at);
CREATE TABLE IF NOT EXISTS vault_access_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, service TEXT NOT NULL,
  purpose TEXT NOT NULL, mission TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','declined')),
  decided_at REAL);
CREATE INDEX IF NOT EXISTS vault_access_mission ON vault_access_requests(mission, id);
"""
# Log lines that are noise, not problems.
NOISE = re.compile(r"Telegram|security_audit|context_pin|lifecycle_ledger|Another Hermes home|Shutdown context|DNS-over-HTTPS|set_my_commands|SSH password", re.I)
LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (WARNING|ERROR|CRITICAL|INFO) (?:\[[^\]]*\] )?([\w.]+): (.*)$")
TOOL_ERR = re.compile(r"^Tool (\S+) returned error \(([\d.]+)s\): (.*)$")
TOOL_DONE = re.compile(r"^tool (\S+) completed \(([\d.]+)s")
_lock = threading.Lock()
_export_lock = threading.Lock()
_logger = logging.getLogger(__name__)
_operator_token = os.environ.pop("NEXORA_OPERATOR_TOKEN", "")
_operator_digest = (hashlib.sha256(_operator_token.encode(errors="surrogatepass")).digest()
                    if 24 <= len(_operator_token) <= 1024 else None)
del _operator_token
VAULT_APPROVAL_SUMMARY = re.compile(r"Vault approval [g-z]{12}")
MISSION_ID = re.compile(r"(?<![\w-])NX-[0-9]{4,6}(?![\w-])", re.I)
_SECRET = re.compile(
    r"(?i)\b[\"']?(?:password|passphrase|passwd|secret|(?:client|access|refresh|auth|bearer)[ ._-]?(?:token|secret)|"
    r"token|api[ ._-]?key|authorization|cookie)[\"']?\s*[:=]\s*"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|(?:bearer|basic)\s+[^\s,;]+|[^\s,;]+)"
)
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)")
_URL_CREDENTIAL = re.compile(r"(?i)(https?://)[^/\s@]+@")
_TOKEN_VALUE = re.compile(r"(?i)\b(?:bearer\s+\S+|(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[\w-]{12,})")
_COOKIE_HEADER = re.compile(r"(?im)\b(?:set-)?cookie:\s*[^\r\n]+")
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_LEGACY = "legacy-approval"
_REVIEW_FIELDS = "id,kind,severity,agent,tool,matter,summary,detail,source,first_at,last_at,count,status,note"
_APPROVAL_FIELDS = "id,agent,service,purpose,mission,created_at,status,decided_at"
_MIGRATION = "ops.review_security_v1"


def _ensure():
    store.ensure(_SCHEMA, "ops")
    db = store.con()
    if db.execute("SELECT 1 FROM settings WHERE key=?", (_MIGRATION,)).fetchone():
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM settings WHERE key=?", (_MIGRATION,)).fetchone():
            return
        for row in db.execute("SELECT * FROM ops_issues").fetchall():
            if row["kind"] == "suggestion" and VAULT_APPROVAL_SUMMARY.fullmatch(row["summary"]):
                _migrate_approval(db, row)
                continue
            fields = [_redact(row[key]) for key in ("agent", "tool", "matter", "summary", "detail", "note")]
            if row["source"] == "auto" and row["kind"] == "error":
                fields[0] = _safe_name(row["agent"], "unknown")
                fields[1] = _safe_name(row["tool"], "")
                fields[3] = f"{fields[1] or 'Agent'} error; see the source log."
                fields[4] = ""
            fingerprint = hashlib.sha256(row["fingerprint"].encode()).hexdigest()
            db.execute("UPDATE ops_issues SET agent=?,tool=?,matter=?,summary=?,detail=?,note=?,fingerprint=? WHERE id=?",
                       (*fields, fingerprint, row["id"]))
        db.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)", (_MIGRATION, "1", time.time()))


def _redact(value):
    text = str(value or "")
    text = _PRIVATE_KEY.sub("[redacted private key]", text)
    text = _COOKIE_HEADER.sub("[redacted cookie]", text)
    text = _URL_CREDENTIAL.sub(r"\1[redacted]@", text)
    text = _SECRET.sub("[redacted credential]", text)
    return _TOKEN_VALUE.sub("[redacted token]", text)


def _safe_name(value, fallback):
    return value if isinstance(value, str) and _SAFE_NAME.fullmatch(value) and _redact(value) == value else fallback


def _migrate_approval(db, row):
    try:
        detail = json.loads(row["detail"])
    except ValueError:
        detail = None
    if isinstance(detail, dict) and isinstance(detail.get("service"), str) and isinstance(detail.get("purpose"), str):
        mission = str(detail.get("mission") or "")
        if not mission:
            references = {mid.upper() for mid in MISSION_ID.findall(detail["purpose"])}
            mission = next(iter(references)) if len(references) == 1 else ""
        db.execute(
            "INSERT INTO vault_access_requests(id,agent,service,purpose,mission,created_at,status) VALUES(?,?,?,?,?,?,?)",
            (row["id"], _redact(row["agent"]), _redact(detail["service"]), _redact(detail["purpose"]),
             mission.upper() if MISSION_ID.fullmatch(mission) else "", row["first_at"],
             "declined" if row["status"] == "ignored" else "pending"),
        )
    db.execute("UPDATE ops_issues SET source=?,fingerprint=?,agent='',tool='',matter='',summary='',detail='',note='' WHERE id=?",
               (_LEGACY, f"reserved:{row['id']}", row["id"]))


def mission_vault_approval(mid):
    _ensure()
    return store.one("SELECT id,status FROM vault_access_requests WHERE mission=? ORDER BY id DESC LIMIT 1", (mid,))


def request_mission_vault_approval(mid):
    return _request_approval("operator", f"Mission {mid}",
                             "Approve the access scope recorded on this mission before work starts.", mid)


def _request_approval(agent, service, purpose, mission):
    _ensure()
    db = store.con()
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT id,status FROM vault_access_requests WHERE agent=? AND service=? AND purpose=? AND mission=? "
            "ORDER BY id DESC LIMIT 1", (agent, service, purpose, mission)
        ).fetchone()
        if existing and existing["status"] == "pending":
            return existing["id"]
        return db.execute(
            "INSERT INTO vault_access_requests(agent,service,purpose,mission,created_at) VALUES(?,?,?,?,?)",
            (agent, service, purpose, mission, time.time()),
        ).lastrowid


def vault_approval_block(approval, *, required=False):
    if approval and approval["status"] == "declined":
        return "Vault access approval was declined. Review the decision in Vault."
    if (approval and approval["status"] != "approved") or (required and not approval):
        if _operator_digest is None:
            return "Vault approvals are disabled. The Nexora server administrator must configure the operator access token."
        return "Approve the mission’s access request in Vault before work can start."
    return None


def _norm(s):
    """What makes two errors 'the same': no numbers, ids, paths' tails or quotes."""
    s = re.sub(r"\d+", "#", s or "")
    s = re.sub(r"[0-9a-f]{8,}", "#", s)
    return re.sub(r"\s+", " ", s).strip()[:160]


def record(agent, kind, summary, detail="", tool="", matter="", severity="medium", source="agent", at=None, bump=True):
    """Add an issue, or bump the count of the same one. A fixed item that comes back is reopened."""
    _ensure()
    with store.con() as db:
        return _record(db, agent, kind, summary, detail, tool, matter, severity, source, at, bump)


def _record(db, agent, kind, summary, detail="", tool="", matter="", severity="medium", source="agent", at=None, bump=True):
    kind = kind if kind in KINDS else "friction"
    severity = severity if severity in SEVERITIES else "medium"
    agent, tool, matter = _redact(agent)[:60], _redact(tool)[:80], _redact(matter)[:60]
    summary, detail = _redact(summary).strip()[:300], _redact(detail).strip()[:2000]
    if not summary:
        raise ValueError("summary is required")
    fp = hashlib.sha256("|".join((kind, agent, tool, _norm(summary))).encode()).hexdigest()
    now = at or time.time()
    db.execute(
        "INSERT INTO ops_issues(fingerprint,kind,severity,agent,tool,matter,summary,detail,source,first_at,last_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(fingerprint) DO " +
        ("UPDATE SET count=count+1,last_at=excluded.last_at,"
         "detail=coalesce(nullif(excluded.detail,''),ops_issues.detail),"
         "status=CASE WHEN status='fixed' THEN 'open' ELSE status END" if bump else "NOTHING"),
        (fp, kind, severity, agent, tool, matter, summary, detail, source, now, now),
    )
    return db.execute("SELECT id FROM ops_issues WHERE fingerprint=?", (fp,)).fetchone()["id"]


# -- harvesting ----------------------------------------------------------------------------
@contextmanager
def _lines(path, key, first_tail=1_500_000):
    """Commit complete lines and the corresponding file position in one transaction."""
    db = store.con()
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        yield db, ()
        return
    with f, db:
        db.execute("BEGIN IMMEDIATE")
        stat = os.fstat(f.fileno())
        size = stat.st_size
        identity = [stat.st_dev, stat.st_ino]
        setting = "ops.off." + key
        row = db.execute("SELECT value FROM settings WHERE key=?", (setting,)).fetchone()
        if row:
            previous = json.loads(row["value"])
            off = previous if isinstance(previous, int) else previous["offset"]
            if size < off or (isinstance(previous, dict) and previous["file"] != identity):
                off = 0
        else:
            off = max(0, size - first_tail)
            if off:
                f.seek(off - 1)
                if f.read(1) != b"\n":
                    fragment = f.readline(size - off)
                    # Skip the older partial record only after its end exists.
                    if not fragment.endswith(b"\n"):
                        yield db, ()
                        return
                    off = f.tell()
        f.seek(off)

        def complete_lines():
            while f.tell() < size:
                start = f.tell()
                line = f.readline(size - start)
                if not line.endswith(b"\n"):
                    f.seek(start)
                    return
                yield line.decode("utf-8", "replace").rstrip("\r\n")

        yield db, complete_lines()
        updated = json.dumps({"file": identity, "offset": f.tell()})
        db.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                   (setting, updated, time.time()))


def _ts(s):
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return time.time()


def _harvest_log(profile):
    home = roster._home(profile)
    name = "default" if profile in ("default", "", None) else profile
    who = "lead" if name == "default" else _safe_name(name, "unknown")
    with _lines(home / "logs" / "agent.log", "log:" + name) as (db, lines):
        for line in lines:
            _record_log_line(db, who, line)


def _record_log_line(db, who, ln):
    m = LINE.match(ln)
    if not m:
        return
    ts, level, logger, msg = m.groups()
    if NOISE.search(msg) or NOISE.search(logger):
        return
    t = TOOL_ERR.match(msg)
    if t:
        tool = _safe_name(t.group(1), "Tool")
        _record(db, who, "error", f"{tool} failed; see the source log.", tool=tool, source="auto", at=_ts(ts))
        return
    d = TOOL_DONE.match(msg)
    if d and re.fullmatch(r"\d+(?:\.\d+)?", d.group(2)) and float(d.group(2)) >= SLOW_S:
        tool = _safe_name(d.group(1), "Tool")
        _record(db, who, "slow", f"{tool} took over {SLOW_S}s", f"Last seen at {d.group(2)}s",
                tool, severity="low", source="auto", at=_ts(ts))
        return
    if level in ("ERROR", "CRITICAL") or level == "WARNING" and re.search(r"truncat|traceback|timed? ?out|rate.?limit|overloaded|failed to", msg, re.I):
        name = _safe_name(logger, "Agent")
        _record(db, who, "error", f"{name} {level.lower()}; see the source log.", tool=name,
                severity="high" if level != "WARNING" else "medium", source="auto", at=_ts(ts))


def _harvest_board():
    import sqlite3
    db = roster.HERMES / "kanban.db"
    if not db.exists():
        return
    k = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
    try:
        for tid, who, at in k.execute("SELECT id, assignee, COALESCE(started_at, created_at) FROM tasks "
                                                  "WHERE last_failure_error IS NOT NULL AND status IN ('blocked','failed','ready','running') ").fetchall():
            card = _safe_name(tid, "unknown")
            record(_safe_name(who, "unassigned"), "error", "Card could not finish; see the board.",
                   f"Card {card}", f"kanban.{card}", severity="high", source="auto", at=at, bump=False)
    finally:
        k.close()


def _harvest_ollama():
    r = subprocess.run(["journalctl", "-u", "ollama", "--since", "10 minutes ago", "--no-pager", "-q"],
                       capture_output=True, text=True, timeout=10, check=True)
    n = r.stdout.count("truncated = 1")
    if n:
        record("local-models", "error", "Ollama cut %d prompt(s) short" % n, "A local agent lost the start of its instructions or the document. Check the model's num_ctx.", "ollama", severity="high", source="auto")


def _harvest_notes():
    with _lines(OPS / "agent-notes.jsonl", "notes", first_tail=10_000_000) as (db, lines):
        for line in lines:
            try:
                note = json.loads(line)
            except ValueError:
                continue
            if not isinstance(note, dict) or not isinstance(note.get("summary"), str) or not note["summary"].strip():
                continue
            at = note.get("at")
            if not isinstance(at, (float, int)) or not 0 < at < 253402214400:
                at = None
            _record(db, note.get("agent") or "unknown", note.get("kind"), note["summary"],
                    note.get("detail"), note.get("tool"), note.get("matter"), note.get("severity"), "agent", at)


def _harvest_text_notes():
    """The local models cannot call a tool reliably but do append one line from the shell: `when | agent | kind | severity | summary`."""
    with _lines(OPS / "agent-notes.txt", "notes-txt", first_tail=2_000_000) as (db, lines):
        for line in lines:
            parts = [x.strip() for x in line.split("|", 4)]
            if len(parts) == 5 and parts[4]:
                _record(db, parts[1] or "unknown", parts[2].lower(), parts[4], severity=parts[3].lower())


def harvest():
    """One pass for the current company. Safe to run often; each log is read from where it stopped."""
    _ensure()
    failures = []
    sources = [(f"agent log ({p})", lambda p=p: _harvest_log(p)) for p in roster.seats()]
    sources.extend([("agent board", _harvest_board), ("agent notes", _harvest_notes),
                    ("agent text notes", _harvest_text_notes)])
    if company.current_slug() == "lawfirm" and shutil.which("journalctl"):
        sources.append(("Ollama logs", _harvest_ollama))
    sources.append(("Review export", export))
    with _lock:
        for name, fn in sources:
            try:
                fn()
            except Exception:
                failures.append(name)
                _logger.exception("Could not collect %s", name)
    return failures


def export():
    """NEXORA/Ops/REVIEW.md: the open items, worst first. What the next review reads."""
    _ensure()
    with _export_lock:
        rows = store.query("SELECT * FROM ops_issues WHERE status='open' AND source<>? "
                           "ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
                           "count DESC, last_at DESC LIMIT 200", (_LEGACY,))
        out = ["# Review list: open problems and ideas\n",
               f"Updated {time.strftime('%Y-%m-%d %H:%M')}. Showing {len(rows)} open items.\n"]
        for row in rows:
            summary, agent, tool, detail = (_markdown_text(row[key]) for key in ("summary", "agent", "tool", "detail"))
            last = time.strftime("%m-%d %H:%M", time.localtime(row["last_at"]))
            out.append(f"- **[{row['severity']} · {row['kind']}]** {summary} "
                       f"(x{row['count']}, {agent}{', ' + tool if tool else ''}, last {last})")
            if detail and detail != summary:
                out.append("  - " + detail[:300])
        OPS.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=OPS, prefix=".review-", delete=False, mode="w", encoding="utf-8") as f:
                temp_path = f.name
                f.write("\n".join(out) + "\n")
            os.replace(temp_path, OPS / "REVIEW.md")
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)


def _markdown_text(value):
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", " ".join(value.splitlines()))


def _loop():
    while True:
        company.each(harvest)
        time.sleep(300)


def require_operator(req, body, ApiError):
    local_request(ApiError, req, write=True, browser=True)
    if _operator_digest is None:
        raise ApiError(503, "Configure NEXORA_OPERATOR_TOKEN on the SOCOMEC server to use this operator workflow.")
    token = body.get("operator_token")
    if (not isinstance(token, str) or len(token) > 1024
            or not hmac.compare_digest(hashlib.sha256(token.encode(errors="surrogatepass")).digest(), _operator_digest)):
        raise ApiError(403, "The operator access token is incorrect.")


def local_request(ApiError, req, *, write=False, browser=False):
    host = req.headers.get("Host", "").lower()
    origin = req.headers.get("Origin", "").lower()
    port = req.server.server_port
    if (host not in (f"127.0.0.1:{port}", f"localhost:{port}")
            or ((browser or origin) and origin != f"http://{host}")):
        raise ApiError(403, "Open this workflow from the local SOCOMEC dashboard.")
    if write and req.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise ApiError(415, "This endpoint requires application/json.")


def register(route, ApiError):
    _ensure()
    threading.Thread(target=_loop, daemon=True, name="ops-harvest").start()

    def identifier(value, label):
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
            value = int(value)
        if type(value) is not int or not 0 < value < 2**63:
            raise ApiError(400, f"Select a valid {label}.")
        return value

    @route("GET", "/api/ops")
    def listing(req, query, body):
        local_request(ApiError, req)
        _ensure()
        status = query.get("status", "open")
        where, args = (" AND status=?", (_LEGACY, status)) if status in ("open", "fixed", "ignored") else ("", (_LEGACY,))
        rows = store.query(f"SELECT {_REVIEW_FIELDS} FROM ops_issues WHERE source<>?{where} "
                           "ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
                           "count DESC, last_at DESC LIMIT 300", args)
        counts = {r["status"]: r["n"] for r in store.query(
            "SELECT status, COUNT(*) n FROM ops_issues WHERE source<>? GROUP BY status", (_LEGACY,))}
        return {"issues": rows, "counts": counts, "file": str(OPS / "REVIEW.md")}

    @route("POST", "/api/ops/status")
    def set_status(req, query, body):
        local_request(ApiError, req, write=True)
        _ensure()
        if body.get("status") not in ("open", "fixed", "ignored"):
            raise ApiError(400, "status must be open, fixed or ignored")
        issue_id = identifier(body.get("id"), "review item")
        _, n = store.execute("UPDATE ops_issues SET status=?, note=? WHERE id=? AND source<>?",
                             (body["status"], _redact(body.get("note"))[:500], issue_id, _LEGACY))
        if not n:
            raise ApiError(404, "No such item")
        export()
        return {"ok": True}

    @route("POST", "/api/ops/add")
    def add(req, query, body):
        local_request(ApiError, req, write=True)
        try:
            i = record(str(body.get("agent") or "operator"), body.get("kind") or "suggestion", body.get("summary"), body.get("detail", ""), severity=body.get("severity") or "medium", source="operator")
        except ValueError as e:
            raise ApiError(400, str(e))
        export()
        return {"id": i}

    @route("POST", "/api/ops/harvest")
    def run_now(req, query, body):
        local_request(ApiError, req, write=True)
        failures = harvest()
        if failures:
            raise ApiError(500, "Review collection failed for " + ", ".join(failures) + ". Try again after checking those sources.")
        return {"ok": True}

    @route("GET", "/api/vault/approvals")
    def approvals(req, query, body):
        local_request(ApiError, req)
        _ensure()
        configured = _operator_digest is not None
        if "id" in query:
            request_id = identifier(query["id"], "Vault request")
            approval = store.one(f"SELECT {_APPROVAL_FIELDS} FROM vault_access_requests WHERE id=?", (request_id,))
            if not approval:
                raise ApiError(404, "No such Vault request in this company.")
            return {"request": approval, "decisions_configured": configured}
        after = identifier(query["after"], "page cursor") if "after" in query else 0
        status = query.get("status", "pending")
        if status not in ("pending", "approved", "declined", "all"):
            raise ApiError(400, "Select a valid Vault request status.")
        where, args = (" AND status=?", (after, status)) if status != "all" else ("", (after,))
        rows = store.query(f"SELECT {_APPROVAL_FIELDS} FROM vault_access_requests WHERE id>?{where} "
                           "ORDER BY id LIMIT 51", args)
        return {"requests": rows[:50], "next": rows[49]["id"] if len(rows) > 50 else None,
                "decisions_configured": configured}

    @route("POST", "/api/vault/approvals/request")
    def submit_approval(req, query, body):
        local_request(ApiError, req, write=True)
        fields = []
        for name, limit in (("agent", 60), ("service", 100), ("purpose", 240)):
            value = body.get(name)
            if not isinstance(value, str) or not 0 < len(value.strip()) <= limit or any(ord(c) < 32 for c in value):
                raise ApiError(400, f"Provide a one-line {name} of up to {limit} characters.")
            if _redact(value) != value:
                raise ApiError(400, "Vault requests accept descriptions without credentials.")
            fields.append(value.strip())
        if fields[0].casefold() == "operator":
            raise ApiError(400, "Choose the Fleet agent the request is for.")
        mission = body.get("mission", "")
        if not isinstance(mission, str) or (mission and not MISSION_ID.fullmatch(mission)):
            raise ApiError(400, "Select a valid mission.")
        mission = mission.upper()
        if mission and not store.one("SELECT id FROM missions WHERE id=?", (mission,)):
            raise ApiError(404, "No such mission in this company.")
        request_id = _request_approval(*fields, mission)
        return {"id": request_id, "status": "pending"}

    @route("POST", "/api/vault/approvals/decision")
    def decide_approval(req, query, body):
        require_operator(req, body, ApiError)
        request_id = identifier(body.get("id"), "Vault request")
        status = body.get("status")
        if status not in ("approved", "declined"):
            raise ApiError(400, "Select a valid Vault decision.")
        _ensure()
        db = store.con()
        with db:
            now = time.time()
            updated = db.execute("UPDATE vault_access_requests SET status=?,decided_at=? WHERE id=? AND status='pending'",
                                 (status, now, request_id))
            if updated.rowcount:
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                           (now, "operator", f"vault.{status}", json.dumps({"request_id": request_id})))
            else:
                row = db.execute("SELECT status FROM vault_access_requests WHERE id=?", (request_id,)).fetchone()
                if not row:
                    raise ApiError(404, "No such Vault request in this company.")
                if row["status"] != status:
                    raise ApiError(409, "This Vault request already has a decision. Refresh the queue.")
        return {"status": status}
