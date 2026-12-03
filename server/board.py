"""Read the current company's Hermes Kanban cards without changing the board."""
import sqlite3
from contextlib import closing

import roster


def register(route, ApiError):
    def connection():
        path = roster.HERMES / "kanban.db"
        if not path.is_file():
            return None
        try:
            db = roster._ro(path)
            db.row_factory = sqlite3.Row
            return db
        except sqlite3.Error as exc:
            raise ApiError(503, "The Hermes board could not be opened") from exc

    @route("GET", "/api/board")
    def listing(req, query, body):
        state = query.get("status", "all")
        db = connection()
        if db is None:
            return {"available": False, "cards": [], "counts": {}}
        with closing(db):
            counts = {row["status"]: row["total"] for row in db.execute(
                "SELECT status,count(*) AS total FROM tasks GROUP BY status"
            )}
            if state == "open":
                clause, params = "WHERE status NOT IN ('done','archived','cancelled')", ()
            elif state == "all":
                clause, params = "", ()
            else:
                clause, params = "WHERE status=?", (state,)
            cards = [dict(row) for row in db.execute(
                "SELECT id,title,assignee,status,priority,created_at,started_at,completed_at "
                f"FROM tasks {clause} ORDER BY created_at DESC LIMIT 200", params,
            )]
        names = {a["profile"]: a["name"] for a in roster.roster()["agents"]}
        for card in cards:
            card["agent"] = names.get(card["assignee"], card["assignee"])
        return {"available": True, "cards": cards, "counts": counts}

    @route("GET", "/api/board/card")
    def detail(req, query, body):
        db = connection()
        if db is None:
            raise ApiError(404, "No Hermes board for this company")
        with closing(db):
            card = db.execute(
                "SELECT id,title,status,assignee,substr(body,1,50000) AS body,"
                "substr(result,1,50000) AS result FROM tasks WHERE id=?", (query.get("id", ""),),
            ).fetchone()
            if not card:
                raise ApiError(404, "Card not found")
            events = [dict(row) for row in db.execute(
                "SELECT kind,created_at FROM task_events WHERE task_id=? AND kind<>'heartbeat' "
                "ORDER BY created_at DESC LIMIT 30", (card["id"],),
            )]
        return {"card": dict(card), "events": events}
