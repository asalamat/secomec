"""Standing orders: every seat's scheduled jobs, flattened onto the names the page reads."""
import json
import re
import time
from datetime import datetime

import hermesctl
import roster
import store

ACTIONS = {"run": "run", "pause": "pause", "resume": "resume", "delete": "remove"}  # for CRON the verb is remove
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ALIVE_S = 300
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
    return {"id": str(job.get("id", "")), "name": job.get("name") or job.get("id"),
            "agent": agent["code"], "agent_name": agent["name"], "model": job.get("model") or agent["model"],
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


def register(route, ApiError):
    @route("GET", "/api/cron")
    def get_cron(req, query, body):
        return {"jobs": jobs(), "scheduler": heartbeat()}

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
            rc, out, err = hermesctl.run(["cron", ACTIONS[action], jid], profile=agent["profile"])
        except hermesctl.CtlError as e:
            raise ApiError(500, str(e))
        if rc != 0:
            raise ApiError(500, (err or out).strip()[-300:] or "hermes cron failed")
        store.audit("operator", "cron." + action, {"agent": code, "id": jid})
        # Depending on the version, run either fires now or marks the job for the
        # next tick, and the exit code cannot tell which: so this is "asked for",
        # and the page watches last_run_at until it moves.
        return {"asked": True, "action": action, "id": jid}
