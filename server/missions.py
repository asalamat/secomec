"""Missions — the launch console: planning, approval, the seven verbs, delivery.

A mission moves:

    planning -> awaiting_approval -> running -> review -> delivered

and can reach ``stopped`` or ``cancelled`` from any of those.

The operator launches a mission from name + objective + limits. We plan it with
the default profile (a real model call, not a guess) and ask which agents do
each step. On approval each step becomes one kanban card: the step's agent is
the assignee, its ``needs`` list is the parent link, and a per-step runtime cap
is set. While it runs a background watcher polls the cards and moves the mission
to ``review`` the moment every step has finished (or one has stopped being
active without completing — the operator still decides accept or send back).
``accept`` assembles the report from the step docs and delivers it; ``clear``
archives it off the board.

Comments say why, not what.

Response key names are load bearing (the page reads exactly these):

  mission: id, name, objective, status, created_at, planned_at, started_at,
           completed_at, delivered_at, result, error, max_steps, max_turns,
           time_limit_min, time_left_s, team, agents, steps, events, review,
           cleared_at
  step:    idx, title, agent, needs, type, status, started_at, completed_at,
           card_id, doc
  event:   ts, kind, text
  limits:  {"time": [15,30,60,120,240,480], "steps": [2,3,4,5,6,8]}
"""
import json
import os
import re
import subprocess
import threading
import time
import uuid

import roster
import store

# Load-bearing defaults the launch console's dropdowns are filled from.
TIME_CHOICES = [15, 30, 60, 120, 240, 480]
STEP_CHOICES = [2, 3, 4, 5, 6, 8]

# A mission is finished once it reaches any of these.
TERMINAL_STATUSES = ("delivered", "stopped", "cancelled")
VALID_ACTIONS = ("approve", "accept", "send_back", "replan", "stop", "cancel", "clear")

# A plan must be valid JSON; a model sometimes fences it in code blocks. Pull
# the first array out, whatever it is wrapped in.
_PLAN_JSON_RE = re.compile(r"\[.*\]", re.DOTALL)
# Kanban card ids look like ``t_79b56796``; create prints them in plain text.
_CARD_ID_RE = re.compile(r"\bt_[0-9a-f]+\b")

# How long one planning turn may run before we fall back to the single-step plan.
PLAN_TIMEOUT_S = 150
# The kanban watcher's poll period, in seconds.
WATCH_INTERVAL_S = 20
# Card states that mean the step is finished (success or failure both count —
# the operator decides what a failure means).
_CARD_DONE = ("done", "delivered", "complete", "completed", "failed", "blocked", "error")
# Card states that mean "still working or queued".
_CARD_ACTIVE = ("ready", "queued", "claimed", "running", "in_progress", "dispatched", "scheduled")

# Credentials a non-default profile needs on disk to be able to act at all.
CRED_FILES = ("auth.json", ".env", ".secrets.env")

# One daemon, started on first approve, guards the poll loop.
_watcher_lock = threading.Lock()
_watcher_started = False


class PlanError(Exception):
    """The plan came back valid JSON but could not be used as-is."""


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def _now():
    return time.time()


def _ensure():
    store.ensure(
        """
        CREATE TABLE IF NOT EXISTS missions (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            objective TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            planned_at REAL,
            started_at REAL,
            completed_at REAL,
            delivered_at REAL,
            result TEXT,
            error TEXT,
            max_steps INTEGER,
            max_turns INTEGER,
            time_limit_min INTEGER,
            team TEXT,
            agents TEXT
        );
        CREATE TABLE IF NOT EXISTS mission_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id TEXT NOT NULL,
            ord INTEGER NOT NULL,
            title TEXT NOT NULL,
            agent TEXT,
            type TEXT,
            status TEXT NOT NULL DEFAULT 'planned',
            started_at REAL,
            completed_at REAL,
            result TEXT
        );
        CREATE TABLE IF NOT EXISTS mission_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mission_id TEXT NOT NULL,
            at REAL NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_steps_mission ON mission_steps (mission_id, ord);
        CREATE INDEX IF NOT EXISTS idx_events_mission ON mission_events (mission_id, id);
        """,
        "missions",
    )
    _migrate()


def _cols(table):
    con = store.con()
    return {row[1] for row in con.execute("PRAGMA table_info(%s)" % table).fetchall()}


def _migrate():
    """The read-only side shipped first; the launch side needs extra columns.

    ALTER in whatever is missing. Idempotent: a column that is already present
    is skipped, so a restart never double-adds it.
    """
    con = store.con()
    mcols = _cols("missions")
    if "review" not in mcols:
        con.execute("ALTER TABLE missions ADD COLUMN review INTEGER NOT NULL DEFAULT 0")
    if "cleared_at" not in mcols:
        con.execute("ALTER TABLE missions ADD COLUMN cleared_at REAL")
    scols = _cols("mission_steps")
    if "card_id" not in scols:
        con.execute("ALTER TABLE mission_steps ADD COLUMN card_id TEXT")
    if "doc" not in scols:
        con.execute("ALTER TABLE mission_steps ADD COLUMN doc TEXT")
    if "needs" not in scols:
        con.execute("ALTER TABLE mission_steps ADD COLUMN needs TEXT")
    con.commit()


def _json_list(value):
    if not value:
        return []
    try:
        data = json.loads(value)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        return []


def _time_left_s(mission):
    """Seconds of budget remaining for a started mission, else null."""
    limit_min = mission.get("time_limit_min")
    started = mission.get("started_at")
    if not limit_min or not started:
        return None
    used = max(0.0, _now() - started)
    return int(limit_min * 60 - used)


def _step_row(row):
    return {
        "idx": row["ord"],
        "title": row["title"],
        "agent": row["agent"],
        "needs": _json_list(row.get("needs")),
        "type": row["type"],
        "status": row["status"],
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "card_id": row.get("card_id"),
        "doc": row.get("doc"),
    }


def _event_row(row):
    return {"ts": row["at"], "kind": row["kind"], "text": row["text"]}


def _mission(mission_id):
    _ensure()
    m = store.one("SELECT * FROM missions WHERE id=?", (mission_id,))
    if not m:
        return None
    steps = store.query(
        "SELECT * FROM mission_steps WHERE mission_id=? ORDER BY ord ASC, id ASC",
        (mission_id,),
    )
    events = store.query(
        "SELECT * FROM mission_events WHERE mission_id=? ORDER BY id ASC",
        (mission_id,),
    )
    return {
        "id": m["id"],
        "name": m["name"],
        "objective": m["objective"],
        "status": m["status"],
        "created_at": m["created_at"],
        "planned_at": m["planned_at"],
        "started_at": m["started_at"],
        "completed_at": m["completed_at"],
        "delivered_at": m["delivered_at"],
        "result": m["result"],
        "error": m["error"],
        "max_steps": m["max_steps"],
        "max_turns": m["max_turns"],
        "time_limit_min": m["time_limit_min"],
        "time_left_s": _time_left_s(m),
        "team": _json_list(m["team"]),
        "agents": _json_list(m["agents"]),
        "review": bool(m.get("review")),
        "cleared_at": m.get("cleared_at"),
        "steps": [_step_row(s) for s in steps],
        "events": [_event_row(e) for e in events],
    }


def _all_missions(show_all):
    """Cleared missions leave the default board; ?all=1 brings the archive back.

    A mission that is merely terminal (delivered/stopped/cancelled) stays
    visible so the operator can still act on it; ``clear`` is the explicit way
    to hide one, and it is reversible via the archive flag.
    """
    _ensure()
    if show_all:
        return store.query("SELECT * FROM missions ORDER BY created_at DESC, id DESC")
    return store.query(
        "SELECT * FROM missions WHERE cleared_at IS NULL "
        "ORDER BY created_at DESC, id DESC"
    )


def _must(mission_id):
    return _mission(mission_id)


def _append_event(mid, kind, text):
    con = store.con()
    con.execute(
        "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
        (mid, _now(), kind, text),
    )
    con.commit()


def _agent_codes():
    # a roster hiccup must not take the board down with it
    try:
        agents = roster.roster().get("agents", [])
    except Exception:
        return []
    return [a["code"] for a in agents if a.get("code")]


def _code_to_profile():
    # map agent code -> profile name, the value kanban --assignee expects
    try:
        agents = roster.roster().get("agents", [])
    except Exception:
        return {}
    return {a["code"].lower(): a["profile"] for a in agents if a.get("code") and a.get("profile")}


def _respond(query):
    _ensure()
    params = query or {}
    show_all = (params.get("all") or "") == "1"
    missions = [_mission(r["id"]) for r in _all_missions(show_all)]
    return {
        "ok": True,
        "missions": missions,
        "agents": _agent_codes(),
        "limits": {"time": TIME_CHOICES, "steps": STEP_CHOICES},
    }


def _one_response(mid):
    return {"ok": True, "mission": _mission(mid)}


# ---------------------------------------------------------------------------
# planning (a real model call; the fallback is a single operator step, never a
# fabricated plan)
# ---------------------------------------------------------------------------
def _hermes_bin():
    import chat
    try:
        return chat._find_hermes()
    except Exception:
        return None


def _run_hermes_chat(profile, text, conv, timeout=PLAN_TIMEOUT_S):
    binp = _hermes_bin()
    if not binp:
        raise RuntimeError("hermes binary not found")
    cmd = [binp, "chat", "-q", text, "-Q", "--source", "nexora", "-c", conv, "--create-if-missing"]
    if profile and profile != "default":
        # -p must sit before the chat verb; the default profile takes none.
        cmd = [binp, "-p", profile] + cmd[1:]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout,
        cwd=str(roster.HERMES), stdin=subprocess.DEVNULL, close_fds=True,
    )
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def _plan_prompt(objective, max_steps):
    codes = ", ".join(_agent_codes())
    return (
        "You are planning one mission for the NEXORA crew. Return ONLY a JSON "
        "array of the steps needed to complete the objective (no markdown, no "
        "surrounding prose). Use at most %d steps. Each item is an object with: "
        "agent (exactly one of: %s), title (a short imperative step name), "
        "needs (a list of ZERO-based indices of the EARLIER steps this one "
        "depends on; the first step must use []), type (either \"research\" or "
        "\"work\"). "
        "Example: [{\"agent\":\"RE\",\"title\":\"Gather current patch compliance\","
        "\"needs\":[],\"type\":\"research\"},{\"agent\":\"CW\",\"title\":\"Write the "
        "status report\",\"needs\":[0],\"type\":\"work\"}].\n\n"
        "Objective: %s" % (max_steps, codes, objective)
    )


def _parse_plan(stdout):
    """Pull the first JSON array out of a model reply and normalise the steps."""
    match = _PLAN_JSON_RE.search(stdout or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    steps = []
    for i, raw in enumerate(data):
        if not isinstance(raw, dict):
            continue
        agent = str(raw.get("agent") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not agent or not title:
            continue
        needs = raw.get("needs") or []
        if not isinstance(needs, list):
            needs = []
        # keep only zero-based references to EARLIER steps (0..i-1)
        needs = [int(n) for n in needs if isinstance(n, int) and 0 <= n < i]
        typ = str(raw.get("type") or "").strip() or "work"
        steps.append({"agent": agent, "title": title, "needs": needs, "type": typ})
    return steps or None


def _capable(profile):
    """The default profile always has something to say; everyone else needs a
    credential file on disk (no file, no answer — we do not pretend otherwise)."""
    if profile == "default":
        return True
    home = str(roster._home(profile))
    return any(os.path.exists(os.path.join(home, name)) for name in CRED_FILES)


def _validate_plan(steps):
    """Every step must be a known agent whose profile has the credentials to act."""
    codes = {c.lower() for c in _agent_codes()}
    c2p = _code_to_profile()
    out = []
    for i, s in enumerate(steps):
        code = (s["agent"] or "").strip()
        low = code.lower()
        if low not in codes:
            raise PlanError("unknown agent %r at step %d" % (code, i + 1))
        profile = c2p.get(low, "default")
        if not _capable(profile):
            raise PlanError("%s cannot act (profile %s has no credentials)" % (code, profile))
        out.append(dict(s, code=code, profile=profile))
    return out


def _fallback_plan(objective):
    """One step, done by the operator's own profile (always capable).

    An honest degradation, not a fake plan: the default profile is the only one
    guaranteed to exist and to be able to answer.
    """
    code = "HE"
    for agent_code, profile in _code_to_profile().items():
        if profile == "default":
            code = agent_code
            break
    return [{
        "agent": code, "title": objective, "needs": [], "type": "work",
        "code": code, "profile": "default",
    }]


def _plan_worker(mid):
    _ensure()
    m = store.one("SELECT * FROM missions WHERE id=?", (mid,))
    if not m:
        return
    objective = m["objective"]
    max_steps = m["max_steps"] or 4
    steps = None
    note = None
    try:
        rc, out, err = _run_hermes_chat(
            "default", _plan_prompt(objective, max_steps), "nexora-mission-%s" % mid,
        )
        if rc != 0:
            note = "planner returned rc=%d: %s" % (rc, (err or out).strip()[:300])
        steps = _parse_plan(out)
        if steps is None and rc == 0:
            note = "planner did not return a usable JSON plan"
    except Exception as exc:  # timeout, spawn failure, missing binary
        note = "planning call failed: %s" % exc

    used_fallback = False
    if steps is None:
        steps = _fallback_plan(objective)
        used_fallback = True
    else:
        try:
            steps = _validate_plan(steps)
        except PlanError as pe:
            note = str(pe)
            steps = _fallback_plan(objective)
            steps = _validate_plan(steps)  # the default profile always passes
            used_fallback = True

    con = store.con()
    now = _now()
    con.execute(
        "UPDATE missions SET status='awaiting_approval', planned_at=?, error=? WHERE id=?",
        (now, ("planned with fallback: " if used_fallback else "") + (note or "plan ready"), mid),
    )
    for i, s in enumerate(steps, start=1):
        con.execute(
            "INSERT INTO mission_steps (mission_id, ord, title, agent, type, status, needs) "
            "VALUES (?,?,?,?,?,?,?)",
            (mid, i, s["title"], s["code"], s["type"], "planned", json.dumps(s["needs"])),
        )
    con.execute(
        "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
        (mid, now, "planned",
         "Plan ready: %d step(s)%s" % (len(steps), " (fallback)" if used_fallback else "")),
    )
    store.audit("missions", "planned",
                {"mission": mid, "steps": len(steps), "fallback": used_fallback, "note": note})
    con.commit()


# ---------------------------------------------------------------------------
# kanban cards (approve: one card per step, needs -> parent link)
# ---------------------------------------------------------------------------
def _kanbin_run(args, timeout=40):
    binp = _hermes_bin()
    if not binp:
        raise RuntimeError("hermes binary not found")
    proc = subprocess.run(
        [binp] + args, capture_output=True, text=True, timeout=timeout,
        cwd=str(roster.HERMES), stdin=subprocess.DEVNULL, close_fds=True,
    )
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def _kanbin_create_card(profile, title):
    # The board is shared across profiles; --assignee picks the executor, so no
    # -p is needed here (unlike `chat`, which is profile-scoped).
    rc, out, err = _kanbin_run(
        ["kanban", "create", title, "--assignee", profile, "--max-runtime", "15m"],
    )
    if rc != 0:
        raise RuntimeError("kanban create failed (rc=%d): %s" % (rc, (err or out).strip()[:200]))
    match = _CARD_ID_RE.search(out)
    if not match:
        raise RuntimeError("kanban create returned no card id: %s" % out.strip()[:200])
    return match.group(0)


def _kanban_link(card_id, parent_id):
    try:
        _kanbin_run(["kanban", "link", card_id, "--parent", parent_id], timeout=30)
    except (RuntimeError, subprocess.SubprocessError):
        pass


def _kanban_show(card_id):
    """Return the ``show --json`` payload for a card, or None if unreadable."""
    try:
        rc, out, _ = _kanbin_run(["kanban", "show", card_id, "--json"], timeout=40)
    except (RuntimeError, subprocess.SubprocessError):
        return None
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def _kanban_archive(card_id):
    if not card_id:
        return
    try:
        _kanbin_run(["kanban", "archive", card_id], timeout=30)
    except (RuntimeError, subprocess.SubprocessError):
        pass


def _kanban_halt_all(card_ids):
    """Reclaim then archive every card we can reach. A stop or cancel must leave
    the board clean: nothing queued, claimed, or running."""
    seen = set()
    for card_id in card_ids:
        if not card_id or card_id in seen:
            continue
        seen.add(card_id)
        for verb in ("reclaim", "archive"):
            try:
                _kanbin_run(["kanban", verb, card_id], timeout=30)
            except (RuntimeError, subprocess.SubprocessError):
                pass


def _card_step_doc(card_id):
    """The step's deliverable: the workspace's deliverable.md, else the card's
    result text, else its latest summary. None if none of those exist."""
    if not card_id:
        return None
    payload = _kanban_show(card_id)
    if not payload:
        return None
    task = payload.get("task") or {}
    workspace = task.get("workspace_path")
    if workspace:
        path = os.path.join(workspace, "deliverable.md")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    return fh.read().strip()
            except OSError:
                pass
    value = task.get("result")
    if value:
        return str(value).strip()
    value = payload.get("latest_summary")
    if value:
        return str(value).strip()
    return None


# ---------------------------------------------------------------------------
# the launch: POST /api/missions
# ---------------------------------------------------------------------------
def _launch(body, ApiError):
    body = body or {}
    name = str(body.get("name") or "").strip()
    objective = str(body.get("objective") or "").strip()
    if not name:
        raise ApiError(400, "name is required")
    if not objective:
        raise ApiError(400, "objective is required")
    team = body.get("team") or []
    agents = body.get("agents") or []
    if not isinstance(team, list) or not isinstance(agents, list):
        raise ApiError(400, "team and agents must be lists")

    try:
        max_steps = int(body.get("max_steps"))
    except (ValueError, TypeError):
        max_steps = 4
    max_steps = max_steps if max_steps in STEP_CHOICES else 4

    try:
        time_limit_min = int(body.get("time_limit_min"))
    except (ValueError, TypeError):
        time_limit_min = 60
    time_limit_min = time_limit_min if time_limit_min in TIME_CHOICES else 60

    max_turns = body.get("max_turns")
    if max_turns is not None:
        try:
            max_turns = int(max_turns)
        except (ValueError, TypeError):
            max_turns = None

    _ensure()
    con = store.con()
    # P23: ids are NX-#### (4-6 digits); monotonic above any existing
    suffix = 1000
    for row in con.execute("SELECT id FROM missions"):
        m = re.match(r"NX-(\d+)$", row[0])
        if m:
            suffix = max(suffix, int(m.group(1)))
    suffix += 1
    while con.execute("SELECT 1 FROM missions WHERE id = ?",
                      ("NX-%d" % suffix,)).fetchone():
        suffix += 1
    mid = "NX-%d" % suffix
    con.execute(
        "INSERT INTO missions (id, name, objective, status, created_at, max_steps, "
        "max_turns, time_limit_min, team, agents) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (mid, name, objective, "planning", _now(), max_steps, max_turns, time_limit_min,
         json.dumps(team), json.dumps(agents)),
    )
    con.execute(
        "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
        (mid, _now(), "created", "Mission created: %s" % name),
    )
    store.audit("missions", "created",
                {"mission": mid, "name": name, "objective": objective})
    con.commit()

    threading.Thread(target=_plan_worker, args=(mid,), daemon=True).start()
    return _one_response(mid)


# ---------------------------------------------------------------------------
# the seven verbs
# ---------------------------------------------------------------------------
def _mission_steps(mid):
    _ensure()
    return store.query(
        "SELECT * FROM mission_steps WHERE mission_id=? ORDER BY ord ASC, id ASC", (mid,)
    )


def _approve_create_cards(steps):
    """Create one kanban card per step, linking each step's needs to the parent
    card. Returns the card ids in step order."""
    c2p = _code_to_profile()
    cards = []
    for i, s in enumerate(steps):
        profile = c2p.get((s.get("agent") or "").lower(), "default")
        cards.append(_kanbin_create_card(profile, s["title"]))
        needs = _json_list(s.get("needs"))
        if i > 0 and needs:
            parent_no = max(needs) + 1  # zero-based -> 1-based card number
            if 1 <= parent_no <= i:
                _kanban_link(cards[i], cards[parent_no - 1])
    return cards


def _do_action(mid, action, note, ApiError):
    m = _must(mid)
    if not m:
        raise ApiError(404, "no such mission: %s" % mid)
    note = (note or "").strip()

    if action == "approve":
        if m["status"] != "awaiting_approval":
            raise ApiError(400, "mission is not awaiting approval (status=%s)" % m["status"])
        steps = _mission_steps(mid)
        if not steps:
            raise ApiError(500, "no steps to approve")
        try:
            cards = _approve_create_cards(steps)
        except RuntimeError as exc:
            _append_event(mid, "approve_failed", "Card creation failed: %s" % exc)
            store.audit("missions", "approve_failed", {"mission": mid, "error": str(exc)})
            raise ApiError(500, "card creation failed: %s" % exc)
        now = _now()
        con = store.con()
        con.execute("UPDATE missions SET status='running', started_at=? WHERE id=?", (now, mid))
        for i, s in enumerate(steps):
            con.execute(
                "UPDATE mission_steps SET card_id=?, status='running', started_at=? WHERE id=?",
                (cards[i], now, s["id"]),
            )
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, now, "approved", "Approved: %d card(s) dispatched" % len(cards)),
        )
        store.audit("missions", "approved", {"mission": mid, "cards": cards, "note": note})
        con.commit()
        _watcher_start()
        return _one_response(mid)

    if action == "accept":
        if m["status"] != "review":
            raise ApiError(400, "mission is not in review (status=%s)" % m["status"])
        steps = _mission_steps(mid)
        report = _build_report(m, steps)
        now = _now()
        con = store.con()
        # attach each step's doc so the report is reproducible later
        for s in steps:
            doc = s.get("doc") or _card_step_doc(s.get("card_id"))
            if doc:
                con.execute(
                    "UPDATE mission_steps SET doc=?, status='completed', completed_at=? WHERE id=?",
                    (doc, now, s["id"]),
                )
            else:
                con.execute(
                    "UPDATE mission_steps SET status='completed', completed_at=? WHERE id=?",
                    (now, s["id"]),
                )
        con.execute(
            "UPDATE missions SET status='delivered', delivered_at=?, completed_at=?, "
            "result=?, error=NULL WHERE id=?",
            (now, now, report, mid),
        )
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, now, "delivered", "Report delivered"),
        )
        store.audit("missions", "accepted", {"mission": mid, "note": note})
        con.commit()
        return _one_response(mid)

    if action == "send_back":
        if m["status"] != "review":
            raise ApiError(400, "mission is not in review (status=%s)" % m["status"])
        now = _now()
        con = store.con()
        con.execute(
            "UPDATE missions SET status='awaiting_approval', error=? WHERE id=?",
            (note or "sent back for rework", mid),
        )
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, now, "sent_back", "Sent back for rework%s" % ((":" + note) if note else "")),
        )
        store.audit("missions", "send_back", {"mission": mid, "note": note})
        con.commit()
        return _one_response(mid)

    if action == "replan":
        if m["status"] not in ("awaiting_approval", "review"):
            raise ApiError(400, "mission cannot be replanned (status=%s)" % m["status"])
        con = store.con()
        con.execute("DELETE FROM mission_steps WHERE mission_id=?", (mid,))
        con.execute("UPDATE missions SET status='planning', error=NULL WHERE id=?", (mid,))
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, _now(), "replanned", "Replanning%s" % ((":" + note) if note else "")),
        )
        store.audit("missions", "replan", {"mission": mid, "note": note})
        con.commit()
        threading.Thread(target=_plan_worker, args=(mid,), daemon=True).start()
        return _one_response(mid)

    if action == "stop":
        if m["status"] not in ("planning", "awaiting_approval", "running"):
            raise ApiError(400, "mission cannot be stopped (status=%s)" % m["status"])
        _kanban_halt_all([s.get("card_id") for s in _mission_steps(mid)])
        now = _now()
        con = store.con()
        con.execute(
            "UPDATE missions SET status='stopped', completed_at=?, error=? WHERE id=?",
            (now, note or "stopped by operator", mid),
        )
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, now, "stopped", "Stopped%s" % ((":" + note) if note else "")),
        )
        store.audit("missions", "stop", {"mission": mid, "note": note})
        con.commit()
        return _one_response(mid)

    if action == "cancel":
        if m["status"] in TERMINAL_STATUSES:
            raise ApiError(400, "mission already %s" % m["status"])
        _kanban_halt_all([s.get("card_id") for s in _mission_steps(mid)])
        now = _now()
        con = store.con()
        con.execute(
            "UPDATE missions SET status='cancelled', completed_at=?, error=? WHERE id=?",
            (now, note or "cancelled by operator", mid),
        )
        con.execute(
            "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
            (mid, now, "cancelled", "Cancelled%s" % ((":" + note) if note else "")),
        )
        store.audit("missions", "cancel", {"mission": mid, "note": note})
        con.commit()
        return _one_response(mid)

    if action == "clear":
        _clear_one(mid, note, ApiError)
        return _one_response(mid)

    raise ApiError(400, "unknown action %r (expected one of: %s)"
                   % (action, ", ".join(VALID_ACTIONS)))


def _clear_one(mid, note, ApiError):
    m = _must(mid)
    if not m:
        raise ApiError(404, "no such mission: %s" % mid)
    if m["status"] not in TERMINAL_STATUSES:
        raise ApiError(400, "only finished missions can be cleared (status=%s)" % m["status"])
    for card_id in [s.get("card_id") for s in _mission_steps(mid)]:
        _kanban_archive(card_id)
    now = _now()
    con = store.con()
    con.execute("UPDATE missions SET cleared_at=?, error=? WHERE id=?", (now, note or None, mid))
    con.execute(
        "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
        (mid, now, "cleared", "Cleared from the board%s" % ((":" + note) if note else "")),
    )
    store.audit("missions", "clear", {"mission": mid, "note": note})
    con.commit()


def _clear_many(body, ApiError):
    body = body or {}
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise ApiError(400, "ids must be a non-empty list")
    cleared = []
    errors = []
    for mid in ids:
        mid = str(mid)
        try:
            m = _must(mid)
            if not m:
                errors.append({"id": mid, "error": "no such mission"})
                continue
            _clear_one(mid, "", ApiError)
            cleared.append(mid)
        except ApiError as exc:
            errors.append({"id": mid, "error": exc.message})
    return {"ok": True, "cleared": cleared, "errors": errors}


# ---------------------------------------------------------------------------
# the report (no bold, no em dash; blank lines around headings and list items)
# ---------------------------------------------------------------------------
def _clean(text):
    """Strip markdown emphasis and em dashes from a step's doc; keep it plain."""
    if not text:
        return ""
    text = text.replace("—", "-").replace("–", "-")
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)\*(?!\*)", r"\1", text)
    return text.strip()


def _build_report(m, steps):
    now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(_now()))
    lines = []
    lines.append("NEXORA mission report")
    lines.append("")
    lines.append("Mission: %s" % m["name"])
    lines.append("Objective: %s" % m["objective"])
    lines.append("Status: delivered")
    lines.append("Delivered: %s" % now)
    lines.append("")

    for s in steps:
        lines.append("Step %d: %s" % (s["ord"], s["title"]))
        lines.append("")
        lines.append("Agent: %s" % (s.get("agent") or ""))
        doc = s.get("doc") or _card_step_doc(s.get("card_id"))
        if doc:
            lines.append(_clean(doc))
        else:
            lines.append("(no deliverable recorded for this step)")
        lines.append("")

    lines.append("Summary")
    lines.append("")
    total = len(steps)
    with_doc = sum(1 for s in steps if (s.get("doc") or _card_step_doc(s.get("card_id"))))
    lines.append("Steps: %d total, %d with a recorded deliverable." % (total, with_doc))
    lines.append("")
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# the watcher: 20 s poll, moves running -> review when every step is finished
# ---------------------------------------------------------------------------
def _step_card_state(card_id):
    """Return 'done', 'active', or 'unknown' for a card."""
    payload = _kanban_show(card_id)
    if not payload:
        return "unknown"
    task = payload.get("task") or {}
    status = str(task.get("status") or "").lower()
    if status in _CARD_DONE or task.get("completed_at") is not None or task.get("result"):
        return "done"
    if status in _CARD_ACTIVE:
        return "active"
    return "unknown"


def _watcher_tick():
    _ensure()
    rows = store.query("SELECT * FROM missions WHERE status='running'")
    for row in rows:
        mid = row["id"]
        steps = _mission_steps(mid)
        if not steps:
            continue
        card_ids = [s.get("card_id") for s in steps if s.get("card_id")]
        if not card_ids:
            continue
        states = [_step_card_state(cid) for cid in card_ids]
        if all(st == "done" for st in states):
            _finish_to_review(mid, "All steps finished; ready for review")
            continue
        # A card that is no longer active but not marked done is a stall or a
        # failure. Only escalate after the mission has actually been running a
        # while, so a single tick right after approve is not a false positive.
        if any(st == "unknown" for st in states) and row.get("started_at") \
                and (_now() - row["started_at"]) > WATCH_INTERVAL_S * 2:
            _finish_to_review(mid, "A step did not finish cleanly; ready for review")


def _finish_to_review(mid, text):
    now = _now()
    steps = _mission_steps(mid)
    con = store.con()
    con.execute(
        "UPDATE missions SET status='review', completed_at=?, error=NULL WHERE id=?",
        (now, mid),
    )
    for s in steps:
        doc = s.get("doc") or _card_step_doc(s.get("card_id"))
        if doc:
            con.execute(
                "UPDATE mission_steps SET doc=?, status='completed', completed_at=? WHERE id=?",
                (doc, now, s["id"]),
            )
        else:
            con.execute(
                "UPDATE mission_steps SET status='completed', completed_at=? WHERE id=?",
                (now, s["id"]),
            )
    con.execute(
        "INSERT INTO mission_events (mission_id, at, kind, text) VALUES (?,?,?,?)",
        (mid, now, "review", text),
    )
    store.audit("missions", "review", {"mission": mid, "reason": text})
    con.commit()


def _watcher_loop():
    while True:
        try:
            _watcher_tick()
        except Exception:
            # the watcher must never take the process down with it; keep polling
            pass
        time.sleep(WATCH_INTERVAL_S)


def _watcher_start():
    global _watcher_started
    with _watcher_lock:
        if _watcher_started:
            return
        _watcher_started = True
        threading.Thread(target=_watcher_loop, daemon=True).start()


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
def register(route, ApiError):
    @route("GET", "/api/missions")
    def get_missions(req, query, body):
        return _respond(query)

    @route("POST", "/api/missions")
    def create_mission(req, query, body):
        return _launch(body, ApiError)

    @route("POST", "/api/missions/action")
    def mission_action(req, query, body):
        body = body or {}
        mid = str(body.get("id") or "").strip()
        action = str(body.get("action") or "").strip()
        note = str(body.get("note") or "").strip()
        if not mid:
            raise ApiError(400, "id is required")
        if not re.fullmatch(r"NX-[0-9]{4,6}", mid):
            raise ApiError(400, "malformed mission id %r (expected NX-####)" % mid)
        if action not in VALID_ACTIONS:
            raise ApiError(400, "unknown action %r (expected one of: %s)"
                           % (action, ", ".join(VALID_ACTIONS)))
        return _do_action(mid, action, note, ApiError)

    @route("POST", "/api/missions/clear")
    def clear_missions(req, query, body):
        return _clear_many(body, ApiError)


def _routes():
    _ensure()
    return {
        "ok": True,
        "table": "missions",
        "missions": len(_all_missions(False)),
        "agents": _agent_codes(),
        "limits": {"time": TIME_CHOICES, "steps": STEP_CHOICES},
    }
