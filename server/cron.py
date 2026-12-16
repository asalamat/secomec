"""Standing orders: every seat's scheduled jobs, flattened onto the names the page reads."""
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import hermesctl
import roster
import store

ACTIONS = {"run": "run", "pause": "pause", "resume": "resume", "delete": "remove"}  # for CRON the verb is remove
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
REPORT_RE = re.compile(r"brampton-utilization-(\d{8}-\d{6})-\d{6}\.html")
ALIVE_S = 300
MANUAL_RUN_TIMEOUT_S = 300
_DOW = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def _ts(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def english(expr):
    """A sentence for a cron expression, or the expression as written whenever it
    cannot be read confidently: a wrong sentence about when a job fires is worse
    than the raw form."""
    if not isinstance(expr, str):
        return expr or ""
    f = expr.split()
    if len(f) != 5:
        return expr
    mi, h, dom, mon, dow = f
    num = lambda s: s.isdigit()
    if f == ["*"] * 5:
        return "Every minute"
    if re.fullmatch(r"\*/\d+", mi) and f[1:] == ["*"] * 4:
        return "Every %s minutes" % mi[2:]
    if num(mi) and h == "*" and f[2:] == ["*"] * 3:
        return "Every hour at minute %s" % mi if mi != "0" else "Every hour on the hour"
    if num(mi) and num(h) and int(mi) < 60 and int(h) < 24:
        at = "%02d:%02d" % (int(h), int(mi))
        if dom == mon == dow == "*":
            return "Every day at " + at
        if dom == mon == "*" and num(dow) and int(dow) <= 7:
            return "Every %s at %s" % (_DOW[int(dow) % 7], at)
        if dom == mon == "*" and dow == "1-5":
            return "Every weekday at " + at
        if num(dom) and mon == "*" and dow == "*":
            return "On day %s of every month at %s" % (dom, at)
    return expr


def heartbeat():
    """~/.hermes/cron/ticker_heartbeat holds an epoch float (newer versions add a pid after it).
    ticker_last_success beside it looks identical and is not the same thing."""
    try:
        raw = (roster.HERMES / "cron" / "ticker_heartbeat").read_text().split()
        age = time.time() - float(raw[0])
        return {"running": age < ALIVE_S, "heartbeat_s": int(age)}
    except (OSError, ValueError, IndexError):
        return {"running": False, "heartbeat_s": None}


def _jobs_of(profile):
    path = roster._home(profile) / "cron" / "jobs.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []  # missing or half written is an empty list, never an exception
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if isinstance(jobs, dict):
        jobs = [{**v, "id": v.get("id") or k} for k, v in jobs.items() if isinstance(v, dict)]
    return [j for j in (jobs or []) if isinstance(j, dict)]


def _flatten(job, agent):
    sched = job.get("schedule") if isinstance(job.get("schedule"), dict) else {"expr": job.get("schedule")}
    expr = sched.get("expr") or sched.get("display") or ""
    paused = job.get("state") == "paused" or bool(job.get("paused_at"))
    rep = job.get("repeat") if isinstance(job.get("repeat"), dict) else {}
    script_only = bool(job.get("no_agent"))
    return {"id": str(job.get("id", "")), "name": job.get("name") or job.get("id"),
            "agent": agent["code"], "agent_name": agent["name"],
            "model": None if script_only else job.get("model") or agent["model"],
            "script_only": script_only,
            "expr": expr, "english": sched.get("display") if sched.get("kind") not in ("cron", None) and sched.get("display") else english(expr),
            # live is a boolean the page counts; without it every job reads as held.
            "live": bool(job.get("enabled", True)) and not paused and job.get("state") != "completed",
            "next_run_at": _ts(job.get("next_run_at")), "last_run_at": _ts(job.get("last_run_at")),
            "last_status": job.get("last_status"), "last_error": job.get("last_error"),
            "runs": rep.get("completed", 0), "deliver": job.get("deliver"),
            "paused_reason": job.get("paused_reason"), "prompt": job.get("prompt") or ""}


def jobs():
    out = []
    for a in roster.roster()["agents"]:
        out += [_flatten(j, a) for j in _jobs_of(a["profile"])]
    return out


def _executions(profile, job_id, limit, offset=0, run_id=None):
    db = roster._home(profile) / "cron" / "executions.db"
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as conn:
            conn.row_factory = sqlite3.Row
            return list(conn.execute(
                "SELECT id, source, status, claimed_at, started_at, finished_at, error FROM executions "
                "WHERE job_id=? AND (? IS NULL OR id=?) "
                "ORDER BY claimed_at DESC, id DESC LIMIT ? OFFSET ?",
                (job_id, run_id, run_id, limit, offset),
            ))
    except (OSError, sqlite3.Error):
        return []


def _report_for(profile, job, row):
    if not job.get("no_agent") or Path(job.get("script") or "").name != "nexora-brampton-hourly.py":
        return None
    if not row["started_at"] or not row["finished_at"]:
        return None
    folder = store.DATA / "runs" / "brampton-hourly"
    log_dir = roster._home(profile) / "cron" / "output" / str(job["id"])
    try:
        start = datetime.fromisoformat(row["started_at"])
        finish = datetime.fromisoformat(row["finished_at"])
    except (ValueError, TypeError):
        return None
    for seconds in (0, -1, 1, -2, 2):
        log_path = log_dir / ((finish + timedelta(seconds=seconds)).strftime("%Y-%m-%d_%H-%M-%S") + ".md")
        try:
            with log_path.open(encoding="utf-8", errors="replace") as stream:
                lines = stream.read(24_000).splitlines()
        except OSError:
            continue
        for line in lines:
            path = Path(line.strip())
            match = REPORT_RE.fullmatch(path.name)
            if not path.is_absolute() or not match:
                continue
            try:
                recorded = datetime.strptime(match[1], "%Y%m%d-%H%M%S")
                if not start.replace(tzinfo=None) - timedelta(seconds=2) <= recorded <= finish.replace(tzinfo=None):
                    continue
                if path.resolve() == folder.resolve() / path.name and path.is_file():
                    return path
            except (OSError, ValueError):
                continue
    return None


def _history_row(agent, job, row):
    public = _flatten(job, agent)
    url = None
    if _report_for(agent["profile"], job, row):
        url = "/api/cron/report?" + urlencode({"agent": public["agent"], "id": public["id"], "run": row["id"]})
    return {"run": row["id"], "job": public["id"], "name": public["name"],
            "agent": public["agent"], "model": public["model"], "script_only": public["script_only"],
            "source": row["source"], "status": row["status"], "error": row["error"],
            "claimed_at": _ts(row["claimed_at"]), "started_at": _ts(row["started_at"]),
            "finished_at": _ts(row["finished_at"]), "report_url": url,
            "recommendations_url": url + "#recommendations" if url else None}


def register(route, ApiError):
    from server import Raw

    def find_job(code, job_id):
        if not isinstance(job_id, str) or not ID_RE.fullmatch(job_id):
            raise ApiError(400, "Invalid job id")
        agent = roster.by_code(code) if isinstance(code, str) else None
        job = next((item for item in _jobs_of(agent["profile"]) if str(item["id"]) == job_id), None) if agent else None
        if not job:
            raise ApiError(404, "Scheduled job not found")
        return agent, job

    @route("GET", "/api/cron")
    def get_cron(req, query, body):
        return {"jobs": jobs(), "scheduler": heartbeat()}

    @route("GET", "/api/cron/history")
    def history(req, query, body):
        job_id = query.get("id")
        if job_id:
            agent, job = find_job(query.get("agent"), job_id)
            try:
                offset = max(int(query.get("offset", 0)), 0)
            except ValueError:
                raise ApiError(400, "Invalid history offset")
            rows = _executions(agent["profile"], job_id, 26, offset)
            return {"job": _flatten(job, agent), "more": len(rows) > 25,
                    "runs": [_history_row(agent, job, row) for row in rows[:25]]}
        recent = []
        for agent in roster.roster()["agents"]:
            for job in _jobs_of(agent["profile"]):
                if ID_RE.fullmatch(str(job.get("id", ""))):
                    recent.extend((agent, job, row) for row in _executions(agent["profile"], str(job["id"]), 8))
        recent.sort(key=lambda item: _ts(item[2]["claimed_at"]) or 0, reverse=True)
        return {"runs": [_history_row(*entry) for entry in recent[:8]]}

    @route("GET", "/api/cron/report")
    def job_report(req, query, body):
        job_id, run_id = query.get("id"), query.get("run")
        agent, job = find_job(query.get("agent"), job_id)
        if not isinstance(run_id, str) or not ID_RE.fullmatch(run_id):
            raise ApiError(400, "Invalid run id")
        rows = _executions(agent["profile"], job_id, 1, run_id=run_id)
        path = _report_for(agent["profile"], job, rows[0]) if rows else None
        try:
            if not path:
                raise FileNotFoundError
            data = path.read_bytes()
        except OSError:
            raise ApiError(404, "Report not found for this run")
        return Raw(data.replace(b"<h2>Recommendations</h2>", b'<h2 id="recommendations">Recommendations</h2>', 1),
                   "text/html; charset=utf-8", {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                   "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    @route("POST", "/api/cron/action")
    def cron_action(req, query, body):
        action, jid, code = body.get("action"), body.get("id"), body.get("agent")
        if action not in ACTIONS:
            raise ApiError(400, "action must be one of: " + ", ".join(ACTIONS))
        if not isinstance(jid, str) or not ID_RE.match(jid):
            raise ApiError(400, "Invalid job id")
        agent = roster.by_code(code) if isinstance(code, str) else None
        if not agent:
            raise ApiError(400, "agent must be a real seat")
        if jid not in {str(j.get("id")) for j in _jobs_of(agent["profile"])}:
            raise ApiError(404, "That job is not in %s's schedule" % agent["short"])
        try:
            # Some Hermes versions run the job inline before the CLI exits.
            timeout = MANUAL_RUN_TIMEOUT_S if action == "run" else 60
            rc, out, err = hermesctl.run(["cron", ACTIONS[action], jid], profile=agent["profile"], timeout=timeout)
        except hermesctl.CtlError as e:
            raise ApiError(500, str(e))
        if rc != 0:
            raise ApiError(500, (err or out).strip()[-300:] or "hermes cron failed")
        store.audit("operator", "cron." + action, {"agent": code, "id": jid})
        # Depending on the version, run either fires now or marks the job for the
        # next tick, and the exit code cannot tell which: so this is "asked for",
        # and the page watches last_run_at until it moves.
        return {"asked": True, "action": action, "id": jid}
