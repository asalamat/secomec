"""GET /api/traffic

One Hermes board, read straight out of kanban.db in read-only mode. A card
addressed to an agent is one agent handing work to another: the title is the
title, the body the brief, and the task_runs row joined on the task id is the
answer. Cards are followed newest first and matched to their mission by the
(NX-nnnn) they carry in the body text.

Read only, never written; an empty board is a normal answer. The assignee's
profile name, not its code, is what the board stores, so the page resolves it
back to a seat itself.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
DB = HERMES / "kanban.db"

_MISSION = re.compile(r"\((NX-\d{1,6})\)")
_LIMIT_DEFAULT = 50
_LIMIT_MAX = 200


def _ro():
    # read-only via URI; Windows paths need forward slashes
    uri = "file:" + str(DB).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _mission_of(title, body):
    for text in (body, title):
        if not text:
            continue
        m = _MISSION.search(text)
        if m:
            return m.group(1)
    return None


def _since(query):
    raw = (query.get("since") or [None])[0]
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _limit(query):
    raw = (query.get("limit") or [None])[0]
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = _LIMIT_DEFAULT
    return max(1, min(n, _LIMIT_MAX))


def register(route, ApiError):
    @route("GET", "/api/traffic")
    def traffic(req, query, body):
        if not DB.is_file():
            return {"ok": True, "exchanges": [], "count": 0, "board": None}

        mission = (query.get("mission") or [None])[0]
        since = _since(query)
        limit = _limit(query)

        conn = _ro()
        try:
            conn.row_factory = sqlite3.Row
            sql = "SELECT * FROM tasks WHERE 1=1"
            args = []
            if since is not None:
                sql += " AND created_at >= ?"
                args.append(since)
            sql += " ORDER BY created_at DESC, id DESC"
            rows = conn.execute(sql, args).fetchall()

            # one waiting-on map and one latest-reply map up front
            parents = {}
            try:
                for r in conn.execute("SELECT parent_id, child_id FROM task_links").fetchall():
                    parents.setdefault(r["child_id"], []).append(r["parent_id"])
            except sqlite3.Error:
                pass

            latest_run = {}
            try:
                for r in conn.execute(
                    "SELECT task_id, summary, error, ended_at, outcome, "
                    "ROW_NUMBER() OVER (PARTITION BY task_id ORDER BY id DESC) AS rn "
                    "FROM task_runs"
                ).fetchall():
                    if r["rn"] == 1:
                        latest_run[r["task_id"]] = r
            except sqlite3.OperationalError:
                # window functions need a recent sqlite; fall back to a plain max
                for tid in {row["task_id"] for row in conn.execute(
                        "SELECT task_id FROM task_runs").fetchall()}:
                    rr = conn.execute(
                        "SELECT summary, error, ended_at, outcome FROM task_runs "
                        "WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
                    if rr:
                        latest_run[tid] = rr

            out = []
            for t in rows:
                mission_id = _mission_of(t["title"], t["body"])
                if mission and mission_id != mission:
                    continue
                run = latest_run.get(t["id"])
                failed = bool(t["consecutive_failures"]) or (
                    run is not None and run["outcome"] == "failed")
                out.append({
                    "card": t["id"],
                    "from": t["created_by"],
                    "to": t["assignee"],
                    "title": t["title"],
                    "brief": t["body"],
                    "mission": mission_id,
                    "sent_at": t["created_at"],
                    "claimed_at": t["started_at"],
                    "done_at": t["completed_at"],
                    "heartbeat_at": t["last_heartbeat_at"],
                    "status": t["status"],
                    "failed": failed,
                    "waiting_on": parents.get(t["id"], []),
                    "reply": {
                        "summary": run["summary"] if run else None,
                        "error": run["error"] if run else None,
                        "ended_at": run["ended_at"] if run else None,
                    } if run else None,
                })
                if len(out) >= limit:
                    break
            return {"ok": True, "exchanges": out, "count": len(out)}
        finally:
            conn.close()
