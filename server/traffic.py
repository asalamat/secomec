"""What they said to each other: the Hermes board read as a conversation. Read only.

Nothing here creates a card. Creating one makes an agent start work within
seconds, which costs money, and no dashboard route may do that by accident.
"""
import re
import sqlite3

import roster
import store

MISSION_RE = re.compile(r"[\[(](NX-[0-9]{4,6})[\])]")
ID_RE = re.compile(r"^NX-[0-9]{4,6}$")
FAIL_OUTCOMES = ("crashed", "timed_out", "spawn_failed", "gave_up", "failed")
LIMIT_MAX = 300


def _board():
    return sqlite3.connect("file:%s?mode=ro" % (roster.HERMES / "kanban.db"), uri=True, timeout=5)


def _mission_cards(mid):
    """The cards a mission's own steps created, if we know them."""
    try:
        rows = store.query("SELECT card FROM mission_steps WHERE mission_id=? AND card IS NOT NULL", (mid,))
        return {r["card"] for r in rows}
    except Exception:
        return set()


def exchanges(since=None, mission=None, limit=100, active=False):
    if not (roster.HERMES / "kanban.db").exists():
        return []
    agents = roster.roster()["agents"]
    code_of = {a["profile"]: a["code"] for a in agents}
    orch = next((a["code"] for a in agents if a["profile"] == "default"), "YOU")
    mcreated = None
    cards = set()
    if mission:
        cards = _mission_cards(mission)
        try:
            r = store.one("SELECT created_at FROM missions WHERE id=?", (mission,))
            mcreated = r["created_at"] if r else None
        except Exception:
            pass
    c = _board()
    try:
        active_clause = " AND status IN ('running','ready','todo')" if active else ""
        tasks = c.execute("SELECT id, title, body, assignee, status, created_by, created_at, started_at, completed_at, "
                          "last_heartbeat_at, consecutive_failures, last_failure_error FROM tasks "
                          "WHERE created_at >= ?" + active_clause + " ORDER BY created_at DESC LIMIT 2000",
                          (int(since or 0),)).fetchall()
        out = []
        for (tid, title, bodytext, assignee, status, creator, created, started, done, hb, fails, lerr) in tasks:
            m = MISSION_RE.search(bodytext or "") or MISSION_RE.search(title or "")
            tmission = m.group(1) if m else None
            if mission:
                # Ids restart at NX-1001 on a fresh install, so an old archived card with
                # the same id must not bleed in: cards the steps made, else cards that
                # name the id AND were created after the mission.
                if cards:
                    if tid not in cards:
                        continue
                elif tmission != mission or (mcreated and created < mcreated - 5):
                    continue
            run = c.execute("SELECT summary, error, ended_at, outcome FROM task_runs WHERE task_id=? "
                            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
            parents = c.execute("SELECT t.assignee, t.status FROM task_links l JOIN tasks t ON t.id=l.parent_id "
                                "WHERE l.child_id=?", (tid,)).fetchall()
            waiting = [code_of.get(p[0], p[0] or "unassigned") for p in parents if p[1] not in ("done", "archived")]
            frm = code_of.get(creator) or (orch if (tmission or creator == "nexora") else "YOU")
            reply = None
            if status == "done" or (run and run[2]):
                reply = {"summary": run[0] if run else None, "error": run[1] if run else None, "ended_at": (run[2] if run else None) or done}
            out.append({"card": tid, "from": frm, "to": code_of.get(assignee, assignee) if assignee else "unassigned",
                        "title": title, "brief": bodytext or "", "mission": tmission, "sent_at": created,
                        "claimed_at": started, "done_at": done, "heartbeat_at": hb, "status": status,
                        "failed": status == "blocked" or bool(run and run[3] in FAIL_OUTCOMES) or (fails or 0) > 0 and status != "done",
                        "waiting_on": waiting, "reply": reply})
    finally:
        c.close()
    out = out[:limit]
    out.reverse()  # in the order they happened
    return out


def register(route, ApiError):
    @route("GET", "/api/traffic")
    def traffic(req, query, body):
        mission = query.get("mission")
        if mission and not ID_RE.match(mission):
            raise ApiError(400, "Invalid mission id")
        try:
            since = float(query["since"]) if query.get("since") else None
            limit = max(1, min(LIMIT_MAX, int(query.get("limit", 100))))
        except ValueError:
            raise ApiError(400, "since and limit must be numbers")
        try:
            return {"exchanges": exchanges(since, mission, limit, active=query.get("active") == "1")}
        except sqlite3.Error as e:
            raise ApiError(500, "Could not read the board: %s" % e)
