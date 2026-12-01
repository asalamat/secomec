"""GET /api/cron  and  POST /api/cron/action

Reads each seat's cron/jobs.json (an object with a "jobs" key) and flattens the
nested schedule out into plain fields. The expression lives at schedule.expr
with schedule.kind and schedule.display beside it; english is the expression as
a sentence and is handed back exactly as written whenever it cannot be read
confidently.

The scheduler's heartbeat is <home>/cron/ticker_heartbeat, one bare epoch
float; the daemon is alive while it is under 300 seconds old. Actions (run,
pause, resume, delete) go through the hermes CLI for that seat; delete is the
"remove" verb. Read-side is read-only; a seat with no jobs.json simply has none.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))

import roster
from chat import _find_hermes

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ACTIONS = {"run": "run", "pause": "pause", "resume": "resume", "delete": "remove"}
_HB_MAX_S = 300


def _seats():
    r = roster.roster()
    out = []
    for a in r.get("agents", []):
        out.append((a.get("code"), a.get("name"), a.get("profile")))
    return out


def _home(profile):
    return HERMES if profile == "default" else HERMES / "profiles" / profile


def _jobs_for(profile):
    p = _home(profile) / "cron" / "jobs.json"
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return []
    out = []
    for j in jobs:
        if not isinstance(j, dict):
            continue
        sched = j.get("schedule") if isinstance(j.get("schedule"), dict) else {}
        expr = j.get("expr") or sched.get("expr")
        english = j.get("english") or sched.get("display") or expr
        out.append({
            "id": j.get("id"),
            "name": j.get("name"),
            "model": j.get("model"),
            "expr": expr,
            "english": english,
            "live": j.get("live"),
            "next_run_at": j.get("next_run_at") or sched.get("next_run_at"),
            "last_run_at": j.get("last_run_at"),
            "last_status": j.get("last_status"),
            "last_error": j.get("last_error"),
            "runs": j.get("runs"),
            "deliver": j.get("deliver"),
            "paused_reason": j.get("paused_reason"),
            "prompt": j.get("prompt"),
        })
    return out


def _scheduler():
    hb = HERMES / "cron" / "ticker_heartbeat"
    if not hb.is_file():
        return {"running": False, "heartbeat_s": None}
    import time
    try:
        ts = float(hb.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return {"running": False, "heartbeat_s": None}
    now = time.time()
    age = max(0, int(now - ts))
    return {"running": (now - ts) < _HB_MAX_S, "heartbeat_s": age}


def _run_cli(profile, args, timeout=120):
    bin_path = _find_hermes()
    if not bin_path:
        raise ApiError(500, "hermes binary not found")
    cmd = [bin_path] + list(args)
    if profile and profile != "default":
        cmd = [bin_path, "-p", profile] + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(HERMES))


def register(route, ApiError):
    @route("GET", "/api/cron")
    def cron_list(req, query, body):
        jobs = []
        for code, name, profile in _seats():
            for j in _jobs_for(profile):
                j2 = dict(j)
                j2["agent"] = code
                j2["agent_name"] = name
                jobs.append(j2)
        jobs.sort(key=lambda x: (x.get("next_run_at") or "", x.get("agent") or ""))
        return {"ok": True, "jobs": jobs, "scheduler": _scheduler()}

    @route("POST", "/api/cron/action")
    def cron_action(req, query, body):
        b = body or {}
        code = b.get("agent")
        job_id = str(b.get("id") or "").strip()
        action = str(b.get("action") or "").strip()

        if action not in _ACTIONS:
            raise ApiError(400, "action must be one of: run, pause, resume, delete")
        if not _ID.match(job_id):
            raise ApiError(400, "id must be 1-64 letters, digits, _ or -")

        seat = None
        for c, n, p in _seats():
            if c == code:
                seat = (c, n, p)
                break
        if seat is None:
            raise ApiError(404, "no such seat: %s" % code)
        _, seat_name, profile = seat

        # the job must exist in THIS seat's store
        if job_id not in {j["id"] for j in _jobs_for(profile)}:
            raise ApiError(404, "no such cron job %s for seat %s" % (job_id, code))

        try:
            r = _run_cli(profile, [_ACTIONS[action], job_id])
        except subprocess.TimeoutExpired:
            raise ApiError(504, "hermes cron %s timed out" % action)
        except (OSError, ValueError) as e:
            raise ApiError(500, "could not run hermes cron: %s" % e)

        out_text = (r.stdout or "").strip()
        parsed = None
        if out_text:
            try:
                parsed = json.loads(out_text)
            except ValueError:
                parsed = None
        detail = parsed if parsed is not None else {
            "exit": r.returncode,
            "stdout": out_text,
            "stderr": (r.stderr or "").strip(),
        }
        if r.returncode != 0:
            raise ApiError(500, "hermes cron %s failed" % action)
        if action == "run":
            return {"ok": True, "agent": code, "job": job_id, "action": "run", "result": "asked for"}
        return {"ok": True, "agent": code, "job": job_id, "action": action, "result": detail}
