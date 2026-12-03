"""Everything the company is doing, in one stream. Read only.

Merges what each agent says and calls (its own session database), the board's events, mission events, the
evidence custody log and the audit trail into one list ordered by time. The Flow page asks for what is newer
than the last event it has, a second at a time, so the page follows the work as it happens.
"""
import json
import re
import sqlite3
import time

import roster
import store

WINDOW_S = 6 * 3600       # a first call looks this far back
PER_SOURCE = 120
SHOW_LEN = 220
SKIP_BOARD = ("heartbeat",)
SESSION_LABELS = {
    "nexora": "SOCOMEC", "gui": "Hermes Desktop", "tui": "Hermes TUI",
    "local": "Hermes (local)", "kanban": "Hermes Board", "cron": "Hermes Schedule",
}


def _short(text, n=SHOW_LEN):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:n] + ("…" if len(text) > n else "")


def _tool_line(raw):
    """'terminal: cd /x && ls' from an assistant message's tool_calls JSON."""
    try:
        calls = json.loads(raw)
    except ValueError:
        return ""
    parts = []
    for c in calls if isinstance(calls, list) else []:
        f = c.get("function") or {}
        arg = f.get("arguments") or ""
        try:
            a = json.loads(arg)
            arg = " ".join("%s=%s" % (k, v) for k, v in a.items()) if isinstance(a, dict) else arg
        except ValueError:
            pass
        parts.append("%s %s" % (f.get("name", "tool"), _short(arg, 120)))
    return "; ".join(parts)


def _agent_events(since, agents):
    out = []
    for a in agents:
        db = roster._home(a["profile"]) / "state.db"
        if not db.exists():
            continue
        try:
            c = roster._ro(db)
            try:
                rows = c.execute("SELECT m.role,m.content,m.tool_calls,m.tool_name,m.timestamp,s.source "
                                 "FROM messages m LEFT JOIN sessions s ON s.id=m.session_id WHERE m.timestamp>? "
                                 "ORDER BY m.timestamp DESC LIMIT ?", (since, PER_SOURCE)).fetchall()
            finally:
                c.close()
        except sqlite3.Error:
            continue
        for role, content, calls, tool, ts, source in rows:
            if role == "user":
                label = SESSION_LABELS.get(source, f"Hermes ({source})" if source else "Session input")
                out.append({"t": ts, "src": "chat", "who": label, "to": a["short"], "kind": "you", "text": _short(content)})
            elif role == "assistant" and calls:
                out.append({"t": ts, "src": "agent", "who": a["short"], "kind": "tool", "text": "calls " + _tool_line(calls)})
            elif role == "assistant" and content:
                out.append({"t": ts, "src": "agent", "who": a["short"], "kind": "say", "text": _short(content)})
            elif role == "tool":
                out.append({"t": ts, "src": "agent", "who": a["short"], "kind": "result", "text": "%s returned: %s" % (tool or "tool", _short(content, 120))})
    return out


def _board_events(since, agents):
    name = {a["profile"]: a["short"] for a in agents}
    try:
        c = roster._ro(roster.HERMES / "kanban.db")
    except sqlite3.Error:
        return []
    try:
        rows = c.execute("SELECT e.kind, e.payload, e.created_at, t.title, t.assignee FROM task_events e LEFT JOIN tasks t ON t.id=e.task_id "
                         "WHERE e.created_at > ? AND e.kind NOT IN (%s) ORDER BY e.created_at DESC LIMIT ?" % ",".join("?" * len(SKIP_BOARD)),
                         (since, *SKIP_BOARD, PER_SOURCE)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        c.close()
    out = []
    for kind, payload, ts, title, assignee in rows:
        bad = kind in ("crashed", "timed_out", "spawn_failed", "gave_up", "failed", "blocked")
        out.append({"t": ts, "src": "board", "who": name.get(assignee, assignee or "board"), "kind": "bad" if bad else "board",
                    "text": "card %s: %s" % (kind, _short(title, 110))})
    return out


def _db_events(since):
    out = []
    for sql, mk in (
        ("SELECT ts, kind, text, mission_id FROM mission_events WHERE ts > ? ORDER BY ts DESC LIMIT ?",
         lambda r: {"t": r["ts"], "src": "mission", "who": r["mission_id"], "kind": "board", "text": _short(r["text"])}),
        ("SELECT at, actor, action, detail, matter FROM evidence_log WHERE at > ? ORDER BY at DESC LIMIT ?",
         lambda r: {"t": r["at"], "src": "evidence", "who": r["actor"], "kind": "board",
                    "text": "evidence %s %s: %s" % (r["matter"], r["action"], _short(r["detail"], 140))}),
        ("SELECT at, actor, action FROM audit WHERE at > ? ORDER BY at DESC LIMIT ?",
         lambda r: {"t": r["at"], "src": "audit", "who": r["actor"], "kind": "board", "text": r["action"]}),
    ):
        try:
            out += [mk(r) for r in store.query(sql, (since, PER_SOURCE))]
        except Exception:
            continue  # a table this company has not created yet
    return out


def events(since=None, limit=200):
    now = time.time()
    since = max(float(since or 0), now - WINDOW_S)
    agents = roster.roster()["agents"]
    out = _agent_events(since, agents) + _board_events(since, agents) + _db_events(since)
    out.sort(key=lambda e: e["t"])
    return {"now": now, "events": out[-limit:]}


def register(route, ApiError):
    @route("GET", "/api/live")
    def live(req, query, body):
        try:
            since = float(query["since"]) if query.get("since") else None
            limit = max(1, min(400, int(query.get("limit", 200))))
        except ValueError:
            raise ApiError(400, "since and limit must be numbers")
        return events(since, limit)
