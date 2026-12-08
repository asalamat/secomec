"""The firm's improvement log: what went wrong, what was slow, what an agent wished it had, in one list to review.

Three sources feed one table (ops_issues), merged by fingerprint so a repeat adds to a count instead of a new row:
  1. agents, by the log_issue tool (ops_mcp.py), which appends to NEXORA/Ops/agent-notes.jsonl;
  2. the logs of every agent: tool errors, slow tools, failed cards, prompts cut short by the local model;
  3. the Review page, where the operator marks an item fixed or ignored.
NEXORA/Ops/REVIEW.md is rewritten from the open items, so the next review (or any agent) can just read that file.
"""
import json
import os
import re
import secrets
import subprocess
import threading
import time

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
"""
# Log lines that are noise, not problems.
NOISE = re.compile(r"Telegram|security_audit|context_pin|lifecycle_ledger|Another Hermes home|Shutdown context|DNS-over-HTTPS|set_my_commands|SSH password", re.I)
LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ (WARNING|ERROR|CRITICAL|INFO) (?:\[[^\]]*\] )?([\w.]+): (.*)$")
TOOL_ERR = re.compile(r"^Tool (\S+) returned error \(([\d.]+)s\): (.*)$")
TOOL_DONE = re.compile(r"^tool (\S+) completed \(([\d.]+)s")
_lock = threading.Lock()
VAULT_APPROVAL_SUMMARY = re.compile(r"Vault approval [g-z]{12}")


def _ensure():
    store.ensure(_SCHEMA, "ops")


def mission_vault_approval(mid):
    _ensure()
    references = re.compile(r"(?<![\w-])" + re.escape(mid) + r"(?![\w-])", re.I)
    for row in store.query("SELECT id,status,summary,detail FROM ops_issues "
                           "WHERE kind='suggestion' AND summary LIKE 'Vault approval %' AND detail LIKE ? ORDER BY id DESC",
                           ("%" + mid + "%",)):
        if not VAULT_APPROVAL_SUMMARY.fullmatch(row["summary"]):
            continue
        try:
            detail = json.loads(row["detail"])
        except ValueError:
            continue
        if isinstance(detail, dict) and (detail.get("mission") == mid or
                (not detail.get("mission") and references.search(str(detail.get("purpose", ""))))):
            return {"id": row["id"], "status": row["status"]}
    return None


def request_mission_vault_approval(mid):
    reference = "".join(secrets.choice("ghjklmnpqrstvwxyz") for _ in range(12))
    detail = {"mission": mid, "service": f"Mission {mid}", "purpose": "Approve the access scope recorded on this mission before work starts."}
    return record("operator", "suggestion", "Vault approval " + reference, json.dumps(detail), source="system")


def vault_approval_block(approval, *, required=False):
    if approval and approval["status"] == "ignored":
        return "Vault access approval was declined. Review the decision in Vault."
    if (approval and approval["status"] != "fixed") or (required and not approval):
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
    kind = kind if kind in KINDS else "friction"
    severity = severity if severity in SEVERITIES else "medium"
    summary, detail = str(summary or "").strip()[:300], str(detail or "").strip()[:2000]
    if not summary:
        raise ValueError("summary is required")
    fp = "|".join((kind, str(agent), str(tool), _norm(summary)))
    now = at or time.time()
    with _lock:
        row = store.one("SELECT id FROM ops_issues WHERE fingerprint=?", (fp,))
        if row and not bump:
            return row["id"]
        if row:
            store.execute("UPDATE ops_issues SET count=count+1, last_at=?, detail=CASE WHEN ?<>'' THEN ? ELSE detail END, "
                          "status=CASE WHEN status='fixed' THEN 'open' ELSE status END WHERE id=?", (now, detail, detail, row["id"]))
            return row["id"]
        return store.execute("INSERT INTO ops_issues(fingerprint,kind,severity,agent,tool,matter,summary,detail,source,first_at,last_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (fp, kind, severity, str(agent)[:60], str(tool)[:80], str(matter)[:60], summary, detail, source, now, now))[0]


# -- harvesting ----------------------------------------------------------------------------
def _offset(key):
    r = store.one("SELECT value FROM settings WHERE key=?", ("ops.off." + key,))
    return int(r["value"]) if r else None


def _set_offset(key, v):
    store.save_settings({"ops.off." + key: v})


def _lines(path, key, first_tail=1_500_000):
    """New lines of a log since last time. The first time only the recent tail, so an old log is not replayed."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    off = _offset(key)
    if off is None:
        off = max(0, size - first_tail)
    if size < off:   # rotated
        off = 0
    with open(path, "rb") as f:
        f.seek(off)
        data = f.read(size - off)
    _set_offset(key, size)
    return data.decode("utf-8", "replace").splitlines()


def _ts(s):
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return time.time()


def _harvest_log(profile):
    home = roster._home(profile)
    name = "default" if profile in ("default", "", None) else profile
    who = "lead" if name == "default" else name
    for ln in _lines(str(home / "logs" / "agent.log"), "log:" + name):
        m = LINE.match(ln)
        if not m:
            continue
        ts, level, logger, msg = m.groups()
        if NOISE.search(msg) or NOISE.search(logger):
            continue
        t = TOOL_ERR.match(msg)
        if t:
            record(who, "error", "%s failed: %s" % (t.group(1), t.group(3)[:200]), t.group(3), t.group(1), source="auto", at=_ts(ts))
            continue
        d = TOOL_DONE.match(msg)
        if d and float(d.group(2)) >= SLOW_S:
            record(who, "slow", "%s took over %ds" % (d.group(1), SLOW_S), "Last seen at %ss" % d.group(2), d.group(1), severity="low", source="auto", at=_ts(ts))
            continue
        if level in ("ERROR", "CRITICAL") or level == "WARNING" and re.search(r"truncat|traceback|timed? ?out|rate.?limit|overloaded|failed to", msg, re.I):
            record(who, "error", msg[:200], msg, severity="high" if level != "WARNING" else "medium", source="auto", at=_ts(ts))


def _harvest_board():
    import sqlite3
    db = roster.HERMES / "kanban.db"
    if not db.exists():
        return
    k = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
    try:
        for tid, who, title, err, at in k.execute("SELECT id, assignee, title, last_failure_error, COALESCE(started_at, created_at) FROM tasks "
                                                  "WHERE last_failure_error IS NOT NULL AND status IN ('blocked','failed','ready','running') ").fetchall():
            record(who or "unassigned", "error", "Card %s could not finish: %s" % (tid, str(err)[:160]), "%s\n%s" % (title, err), "kanban", severity="high", source="auto", at=at or time.time(), bump=False)   # a state, not an event: seen once
    finally:
        k.close()


def _harvest_ollama():
    r = subprocess.run(["journalctl", "-u", "ollama", "--since", "10 minutes ago", "--no-pager", "-q"], capture_output=True, text=True, timeout=10)
    n = r.stdout.count("truncated = 1") if r.returncode == 0 else 0
    if n:
        record("local-models", "error", "Ollama cut %d prompt(s) short" % n, "A local agent lost the start of its instructions or the document. Check the model's num_ctx.", "ollama", severity="high", source="auto")


def _harvest_notes():
    f = OPS / "agent-notes.jsonl"
    for ln in _lines(str(f), "notes", first_tail=10_000_000):
        try:
            n = json.loads(ln)
            record(n.get("agent") or "unknown", n.get("kind"), n.get("summary"), n.get("detail", ""), n.get("tool", ""), n.get("matter", ""), n.get("severity", "medium"), "agent", n.get("at"))
        except (ValueError, TypeError):
            continue


def _harvest_text_notes():
    """The local models cannot call a tool reliably but do append one line from the shell: `when | agent | kind | severity | summary`."""
    for ln in _lines(str(OPS / "agent-notes.txt"), "notes-txt", first_tail=2_000_000):
        parts = [x.strip() for x in ln.split("|", 4)]
        if len(parts) == 5 and parts[4]:
            record(parts[1] or "unknown", parts[2].lower(), parts[4], "", "", "", parts[3].lower(), "agent")


def harvest():
    """One pass for the current company. Safe to run often; each log is read from where it stopped."""
    _ensure()
    for fn in [lambda: _harvest_log(p) for p in roster.seats()] + [_harvest_board, _harvest_notes, _harvest_text_notes] + ([_harvest_ollama] if company.current_slug() == "lawfirm" else []):
        try:
            fn()
        except Exception:
            import traceback
            traceback.print_exc()
    export()


def export():
    """NEXORA/Ops/REVIEW.md: the open items, worst first. What the next review reads."""
    _ensure()
    rows = store.query("SELECT * FROM ops_issues WHERE status='open' ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, count DESC, last_at DESC LIMIT 200")
    out = ["# Review list: open problems and ideas\n", "Updated %s. %d open. Worst first; a count is how often it was seen. Mark items fixed on the dashboard Review page.\n" % (time.strftime("%Y-%m-%d %H:%M"), len(rows))]
    for r in rows:
        out.append("- **[%s · %s]** %s (x%d, %s%s, last %s)%s" % (r["severity"], r["kind"], r["summary"], r["count"], r["agent"], (", " + r["tool"]) if r["tool"] else "",
                   time.strftime("%m-%d %H:%M", time.localtime(r["last_at"])), ("\n  - " + r["detail"].replace("\n", " ")[:300]) if r["detail"] and r["detail"] != r["summary"] else ""))
    try:
        OPS.mkdir(parents=True, exist_ok=True)
        (OPS / "REVIEW.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    except OSError:
        pass


def _loop():
    while True:
        time.sleep(30)
        company.each(harvest)
        time.sleep(270)


def register(route, ApiError):
    _ensure()
    threading.Thread(target=_loop, daemon=True, name="ops-harvest").start()

    @route("GET", "/api/ops")
    def listing(req, query, body):
        _ensure()
        status = query.get("status", "open")
        where, args = ("WHERE status=?", (status,)) if status in ("open", "fixed", "ignored") else ("", ())
        rows = store.query("SELECT * FROM ops_issues %s ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, count DESC, last_at DESC LIMIT 300" % where, args)
        counts = {r["status"]: r["n"] for r in store.query("SELECT status, COUNT(*) n FROM ops_issues GROUP BY status")}
        return {"issues": rows, "counts": counts, "file": str(OPS / "REVIEW.md")}

    @route("POST", "/api/ops/status")
    def set_status(req, query, body):
        _ensure()
        if body.get("status") not in ("open", "fixed", "ignored"):
            raise ApiError(400, "status must be open, fixed or ignored")
        try:
            issue_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            issue_id = 0
        if not 0 < issue_id < 2**63:
            raise ApiError(400, "Select a valid review item.")
        issue = store.one("SELECT summary FROM ops_issues WHERE id=?", (issue_id,))
        if issue and VAULT_APPROVAL_SUMMARY.fullmatch(issue["summary"]):
            host = req.headers.get("Host", "").lower()
            port = req.server.server_port
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or req.headers.get("Origin", "").lower() != f"http://{host}":
                raise ApiError(403, "Make the access decision in the local Vault dashboard.")
        _, n = store.execute("UPDATE ops_issues SET status=?, note=? WHERE id=?", (body["status"], str(body.get("note") or "")[:500], issue_id))
        if not n:
            raise ApiError(404, "No such item")
        export()
        return {"ok": True}

    @route("POST", "/api/ops/add")
    def add(req, query, body):
        try:
            i = record(str(body.get("agent") or "operator"), body.get("kind") or "suggestion", body.get("summary"), body.get("detail", ""), severity=body.get("severity") or "medium", source="operator")
        except ValueError as e:
            raise ApiError(400, str(e))
        export()
        return {"id": i}

    @route("POST", "/api/ops/harvest")
    def run_now(req, query, body):
        harvest()
        return {"ok": True}
