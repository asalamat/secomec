"""Missions: an objective, planned into steps, run as cards on the Hermes board."""
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import chat
import changes
import company
import credential_vault
import docs
import hermesctl
import knowledge
import ops
import roster
import soc_grp_directory
import store
import vault

LIMITS = {"time": [5, 10, 15, 30, 60, 120, 240, 480], "steps": [1, 2, 3, 4, 5, 6, 8], "attempts": [1, 2, 3]}
# "About N words" was read as a hard limit: a worker re-counted and re-trimmed its own draft until it ran out
# of output tokens and crashed (NX-1006, "Still 610 - need 10 more words trimmed"). The brief now says the
# number is a rough target and forbids counting.
LENGTHS = {"short": "roughly 150 to 250 words", "medium": "roughly 400 to 600 words",
           "long": "roughly 900 to 1300 words"}
ACTIONS = ("approve", "accept", "send_back", "replan", "stop", "cancel", "archive", "restore", "clear")
ID_RE = re.compile(r"^NX-[0-9]{4,6}$")
OPEN_CARD = ("triage", "todo", "ready", "running", "scheduled", "review")
RETRY_CAP = 3
POLL_S = 20
TERMINAL = ("delivered", "stopped", "cancelled")
WAITING_FOR_VAULT = "awaiting_credentials"
ARCHIVABLE = TERMINAL + (WAITING_FOR_VAULT, "awaiting_approval", "review")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS missions(
  id TEXT PRIMARY KEY, num INTEGER NOT NULL, name TEXT, objective TEXT NOT NULL, status TEXT NOT NULL,
  created_at REAL NOT NULL, planned_at REAL, started_at REAL, completed_at REAL, delivered_at REAL,
  result TEXT, error TEXT, max_steps INTEGER NOT NULL, max_turns INTEGER NOT NULL DEFAULT 20,
  time_limit_min INTEGER NOT NULL, review INTEGER NOT NULL DEFAULT 1, length TEXT NOT NULL DEFAULT 'medium',
  priority TEXT, deadline TEXT, team TEXT NOT NULL DEFAULT '[]', auto_team INTEGER NOT NULL DEFAULT 1,
  cleared_at REAL);
CREATE TABLE IF NOT EXISTS mission_steps(
  id INTEGER PRIMARY KEY, mission_id TEXT NOT NULL, idx INTEGER NOT NULL, agent TEXT NOT NULL,
  title TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'task', status TEXT NOT NULL DEFAULT 'pending',
  started_at REAL, completed_at REAL, needs TEXT NOT NULL DEFAULT '[]', card TEXT,
  summary TEXT, doc TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS mission_steps_m ON mission_steps(mission_id, idx);
CREATE TABLE IF NOT EXISTS mission_events(
  id INTEGER PRIMARY KEY, mission_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS mission_events_m ON mission_events(mission_id, id);
CREATE TABLE IF NOT EXISTS mission_controls(
  mission_id TEXT PRIMARY KEY REFERENCES missions(id), max_attempts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS mission_vault_references(
  mission_id TEXT PRIMARY KEY REFERENCES missions(id), entry_id TEXT NOT NULL, target TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mission_vault_controls(
  mission_id TEXT PRIMARY KEY REFERENCES missions(id), approval_required INTEGER NOT NULL DEFAULT 0);
"""

# Mutations by the watcher and by the verbs must not interleave: a tick that
# reads a mission half way through approve would see cards that are not there yet.
_mlock = threading.RLock()
_directory_in_progress = set()


def _ev(mid, kind, text):
    # Every change appends a plain sentence, because the dashboard replays them
    # and "planning failed" is not a useful thing to read three days later.
    store.execute("INSERT INTO mission_events(mission_id,ts,kind,text) VALUES(?,?,?,?)",
                  (mid, time.time(), kind, text))


def _set(mid, **kw):
    cols = ", ".join("%s=?" % k for k in kw)
    store.execute("UPDATE missions SET %s WHERE id=?" % cols, tuple(kw.values()) + (mid,))


def _mission(mid):
    return store.one("SELECT m.*, c.max_attempts FROM missions m LEFT JOIN mission_controls c ON c.mission_id=m.id WHERE m.id=?", (mid,))


def _steps(mid):
    return store.query("SELECT * FROM mission_steps WHERE mission_id=? ORDER BY idx", (mid,))


def _change_for_mission(mid):
    return store.one("SELECT c.id,c.status,c.target FROM change_requests c "
                     "JOIN mission_changes mc ON mc.change_id=c.id WHERE mc.mission_id=?", (mid,))


def _can_archive(status, change=None):
    return status in ARCHIVABLE or (
        status == "change_control" and change is not None and change["status"] in changes.CLOSED + ("archived",)
    )


def _set_archived(mission, archive, ApiError):
    mid = mission["id"]
    if (mission["cleared_at"] is not None) == archive:
        return False
    db = store.con()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if archive:
            state = mission["status"]
            linked = _change_for_mission(mid) if state == "change_control" else None
            if not _can_archive(state, linked):
                message = ("Close or archive the linked change before archiving this mission."
                           if state == "change_control" else "Stop or finish the mission before archiving it.")
                raise ApiError(409, message)
        at = time.time()
        db.execute("UPDATE missions SET cleared_at=? WHERE id=?", (at if archive else None, mid))
        db.execute("INSERT INTO mission_events(mission_id,ts,kind,text) VALUES(?,?,?,?)",
                   (mid, at, "archive" if archive else "restore",
                    "Mission moved to Archive." if archive else "Mission restored from Archive."))
    return True


def can_answer(profile):
    """A profile created without the login takes a card and dies on it, and the
    board retries it all night. Check before the plan is accepted, not after."""
    home = roster._home(profile)
    try:
        if (home / "auth.json").stat().st_size > 2:
            return True
    except OSError:
        pass
    env = roster._read(home / ".env")
    return bool(re.search(r"^[A-Z0-9_]*(API_KEY|TOKEN)=\S+", env, re.M))


def _agents():
    return roster.roster()["agents"]


# -- serialisation -------------------------------------------------------------
def _saved_vault_reference(mid):
    return store.one(
        "SELECT r.entry_id,r.target,c.target AS change_target FROM mission_vault_references r "
        "LEFT JOIN mission_changes mc ON mc.mission_id=r.mission_id LEFT JOIN change_requests c ON c.id=mc.change_id "
        "WHERE r.mission_id=?", (mid,),
    )


_LIVE_SSH = re.compile(
    r"^Known approved access method: SSH\s*$|"
    r"\b(?:using|via|over|with|through)\s+(?:the\s+)?(?:nexora_ssh|ssh)\b|"
    r"\b(?:run|use|invoke)\s+(?:the\s+)?nexora_ssh\b|"
    r"\bssh\s+(?:(?:into|to)\b|[\w.-]+@)|"
    r"\b(?:log|sign)\s*in(?:to)?\s+(?:to\s+)?(?:[^.\n]{0,65}\b(?:switch(?:es)?|router(?:s)?|server(?:s)?|device(?:s)?)\b|(?:\d{1,3}\.){3}\d{1,3}\b)",
    re.IGNORECASE | re.MULTILINE,
)


def _ssh_preflight(texts, vault_available):
    if not any(_LIVE_SSH.search(text) for text in texts):
        return None
    access = ("A Vault credential is linked for operator sign-in." if vault_available else
              "There is no current Vault credential linked for operator sign-in.")
    return ("This plan requires live SSH. " + access +
            " Standard missions require a redacted export for this work. Use an approved SSH connector for live collection.")


def _vault_available(mid):
    reference = _saved_vault_reference(mid)
    return bool(reference and credential_vault.reference(reference["entry_id"]) == reference["target"])


def _vault_requirement(mid):
    control = store.one("SELECT approval_required FROM mission_vault_controls WHERE mission_id=?", (mid,))
    return bool(control and control["approval_required"]), ops.mission_vault_approval(mid)


def _directory_request(m):
    if company.current_slug() != company.MAIN or m["status"] == "change_control":
        return None
    request = soc_grp_directory.directory_request(m["objective"])
    return request if request and request[0] in ("email", "lookup") and request[1] else None


def _vault_block(ssh_needed, available, approval_required, approval):
    if (ssh_needed or approval_required or approval) and not available:
        return "Link an available Vault credential before this mission can start."
    return ops.vault_approval_block(approval, required=approval_required)


def _planning_vault_block(m, steps=None):
    mid = m["id"]
    approval_required, approval = _vault_requirement(mid)
    if _directory_request(m):
        return ops.vault_approval_block(approval, required=True)
    steps = _steps(mid) if steps is None else steps
    ssh_needed = bool(_LIVE_SSH.search(m["objective"])) or any(_LIVE_SSH.search(step["title"]) for step in steps)
    return _vault_block(ssh_needed, _vault_available(mid), approval_required, approval)


def _run_preflight(m, steps):
    return _planning_vault_block(m, steps) or _ssh_preflight(
        [m["objective"], *(step["title"] for step in steps)], _vault_available(m["id"])
    )


def _public(m, with_children=True):
    now = time.time()
    steps = _steps(m["id"])
    codes = json.loads(m["team"] or "[]") or sorted({s["agent"] for s in steps})
    by_code = {a["code"]: a for a in _agents()}
    left = None
    if m["status"] == "running" and m["started_at"]:
        left = max(0, int(m["started_at"] + m["time_limit_min"] * 60 - now))
    out = {k: m[k] for k in ("id", "name", "objective", "status", "created_at", "planned_at", "started_at",
                             "completed_at", "delivered_at", "result", "error", "max_steps", "max_turns",
                             "time_limit_min", "priority", "deadline", "length")}
    if m["status"] == "change_control":
        out["change"] = _change_for_mission(m["id"])
        if out["change"] and out["change"]["status"] == "scheduled":
            schedule = store.one("SELECT starts_at FROM change_schedule WHERE change_id=?", (out["change"]["id"],))
            if schedule:
                out["change"]["scheduled_for"] = schedule["starts_at"]
                out["change"]["schedule_due"] = schedule["starts_at"] <= now
    out["archived_at"] = m["cleared_at"]
    out["can_archive"] = m["cleared_at"] is None and _can_archive(m["status"], out.get("change"))
    out["max_attempts"] = m["max_attempts"] or RETRY_CAP
    out["vault_approval_required"], out["vault_approval"] = _vault_requirement(m["id"])
    out["directory_lookup"] = bool(_directory_request(m))
    saved_reference = _saved_vault_reference(m["id"])
    if saved_reference:
        expected = saved_reference["change_target"]
        out["vault_reference"] = {
            "target": saved_reference["target"],
            "available": (expected is None or expected.casefold() == saved_reference["target"].casefold())
                         and credential_vault.reference(saved_reference["entry_id"]) == saved_reference["target"],
        }
    if m["status"] == WAITING_FOR_VAULT and m["cleared_at"] is None:
        out["planning_preflight"] = _planning_vault_block(m, steps) or (
            "Vault access is ready. Run the directory lookup from this mission." if out["directory_lookup"]
            else "Vault access is ready. Planning will start shortly.")
    if m["status"] == "awaiting_approval" and m["cleared_at"] is None and steps:
        blocked = _run_preflight(m, steps)
        if blocked:
            out["run_preflight"] = blocked
    out.update({"review": bool(m["review"]), "auto_team": bool(m["auto_team"]), "time_left_s": left, "team": codes,
                "agents": [{"code": c, "name": by_code[c]["name"], "short": by_code[c]["short"]}
                           for c in codes if c in by_code],
                "steps": [{"idx": s["idx"], "title": s["title"], "agent": s["agent"], "type": s["type"],
                           "status": s["status"], "started_at": s["started_at"], "completed_at": s["completed_at"],
                           "needs": json.loads(s["needs"] or "[]")} for s in steps]})
    if with_children:
        out["events"] = [{"ts": e["ts"], "kind": e["kind"], "text": e["text"]} for e in
                         store.query("SELECT * FROM mission_events WHERE mission_id=? ORDER BY id DESC LIMIT 200", (m["id"],))]
    return out


# -- planning ------------------------------------------------------------------
def _fence_strip(t):
    t = re.sub(r"```[a-zA-Z]*", "", t)
    a, b = t.find("["), t.rfind("]")
    return t[a:b + 1] if a != -1 and b > a else t


DESIGN_RE = re.compile(r"\b(image|images|picture|design|logo|poster|graphic|banner|flyer|infographic|thumbnail|instagram post|canva)\b", re.I)


def _parse_plan(reply, allowed, max_steps, stay_in_team=False):
    """Returns (steps, problem). Parsed defensively: a plan that names a
    seat that does not exist, or has too many steps, is rejected whole."""
    try:
        raw = json.loads(_fence_strip(reply))
    except ValueError:
        return None, "the planner's answer was not valid JSON"
    if not isinstance(raw, list) or not raw:
        return None, "the planner's answer was not a list of steps"
    if len(raw) > max_steps:
        return None, "the plan had %d steps and the limit is %d" % (len(raw), max_steps)
    by_key = {}
    for a in allowed:
        for k in (a["code"], a["short"], a["name"]):
            by_key[k.lower()] = a["code"]
    out = []
    for i, it in enumerate(raw):
        if not isinstance(it, dict) or not isinstance(it.get("title"), str) or not it["title"].strip():
            return None, "step %d had no title" % (i + 1)
        code = by_key.get(str(it.get("agent", "")).strip().lower())
        if not code and stay_in_team and allowed:
            # The operator picked the team. A model that names someone else gets its step given to a picked
            # agent, not the whole plan thrown away.
            code = allowed[0]["code"]
        if not code:
            return None, "step %d named an agent that is not on the crew: %r" % (i + 1, it.get("agent"))
        needs = [n for n in (it.get("needs") or []) if isinstance(n, int) and 0 <= n < i]
        out.append({"agent": code, "title": it["title"].strip()[:200], "needs": sorted(set(needs))})
    return out, None


def _plan(mid):
    try:
        with _mlock:
            m = _mission(mid)
            if not m or m["status"] != "planning":
                return
            blocked = _planning_vault_block(m)
            if blocked:
                _set(mid, status=WAITING_FOR_VAULT)
                _ev(mid, "warning", blocked)
                return
            if _directory_request(m):
                _set(mid, status="awaiting_approval", planned_at=time.time())
                _ev(mid, "planned", "Ready for an operator to run the read-only Active Directory lookup.")
                return
        agents = _agents()
        team = json.loads(m["team"] or "[]")
        pool = [a for a in agents if a["present"] and can_answer(a["profile"])]
        allowed = [a for a in pool if a["code"] in team] if (team and not m["auto_team"]) else pool
        orch = next((a for a in agents if a["profile"] == "default"), agents[0])
        design = bool(DESIGN_RE.search(m["objective"] + " " + (m["name"] or "")))
        if design and m["auto_team"]:
            # An image or design request goes to the designer (who has Canva) and the writer, never to research or the executor.
            narrowed = [a for a in allowed if a["profile"] in ("brand-designer", "writer")]
            if any(a["profile"] == "brand-designer" for a in narrowed):
                allowed = narrowed
        if not allowed:
            allowed = [orch]
        roster_txt = "\n".join("- %s (%s): %s" % (a["code"], a["short"], a["role"] or "general work") for a in allowed)
        prompt = (
            "Plan this mission as a JSON list of at most %d steps. Reply with the JSON list only, no prose.\n"
            "Each step is {\"agent\": <code>, \"title\": <one sentence>, \"needs\": [<zero based indexes of earlier "
            "steps this one waits on>]}.\nUse only these agents:\n%s\n\n"
            "Rules: use the fewest steps and agents that finish the job. Do not add a research step unless the objective asks for facts. "
            "Never make a step about approval, sign-off or publishing: the owner approves after the mission. "
            "Every step produces a finished piece of work, not a plan for one.%s\n\nMission: %s\nObjective: %s"
            % (m["max_steps"], roster_txt,
               (" The objective asks for an image or design: the designer's step must say 'create the design in Canva and give its link', "
                "not 'write a brief'." if design else ""), m["name"] or "", m["objective"]))
        steps, problem = None, None
        try:
            if len(team) == 1 and not m["auto_team"] and m["max_steps"] == 1:
                if not any(a["code"] == team[0] for a in pool):
                    with _mlock:
                        if _mission(mid)["status"] == "planning":
                            _set(mid, status="stopped", completed_at=time.time(), error="The selected agent is unavailable.")
                            _ev(mid, "error", "The selected agent is unavailable.")
                    return
                steps = [{"agent": team[0], "title": m["objective"][:200], "needs": []}]
            else:
                # Use a separate conversation so a previous mission cannot leak into this plan.
                reply, _ = chat.ask(orch["code"], prompt, suffix="-mission-" + mid.lower())
                steps, problem = _parse_plan(reply, allowed, m["max_steps"], stay_in_team=bool(team) and not m["auto_team"])
        except RuntimeError as e:
            problem = "the planner could not be reached (%s)" % e
        with _mlock:
            cur = _mission(mid)
            if not cur or cur["status"] != "planning":
                return  # replanned or cancelled while this ran
            if steps is None:
                _ev(mid, "plan", "The plan could not be used (%s), so one step was made for %s with the objective as its title."
                    % (problem, next((a for a in allowed if not m["auto_team"] and a["code"] in team), orch)["short"]))
                # The seat the operator picked, if they picked one: falling back to the Executor ignored their choice.
                pick = next((a for a in allowed if not m["auto_team"] and a["code"] in team), orch)
                steps = [{"agent": pick["code"], "title": m["objective"][:200], "needs": []}]
            db = store.con()
            with db:
                db.execute("DELETE FROM mission_steps WHERE mission_id=?", (mid,))
                db.executemany("INSERT INTO mission_steps(mission_id,idx,agent,title,needs) VALUES(?,?,?,?,?)",
                               ((mid, i, s["agent"], s["title"], json.dumps(s["needs"])) for i, s in enumerate(steps)))
            # An operator-picked team stays as picked, so a replan starts from their choice and not from
            # whatever a fallback plan happened to use.
            _set(mid, status="awaiting_approval", planned_at=time.time(),
                 **({"team": json.dumps(sorted({s["agent"] for s in steps}))} if m["auto_team"] else {}))
            _ev(mid, "planned", "Planned %d step%s. Waiting for your approval; nothing has started."
                % (len(steps), "" if len(steps) == 1 else "s"))
            blocked = _run_preflight(cur, steps)
            if blocked:
                _ev(mid, "warning", blocked)
                return
            if store.settings().get("auto_approve_missions") == "1":
                # The operator switched this company to start planned missions on its own. Only the start is
                # automatic: the review at the end, and a lawyer's sign-off on anything outbound, are not.
                class _NoApi(Exception):
                    def __init__(self, status, message):
                        super().__init__(message)
                with _mlock:
                    cur = _mission(mid)
                    if cur and cur["status"] == "awaiting_approval":
                        _ev(mid, "auto_approved", "This company starts planned missions automatically.")
                        _approve(cur, _NoApi)
    except Exception as e:  # a planning thread must never die silently
        import traceback
        traceback.print_exc()
        _set(mid, status="stopped", error="Planning crashed: %s" % e)
        _ev(mid, "error", "Planning crashed: %s" % e)


def _start_plan(mid):
    company.spawn(_plan, mid, daemon=True, name="plan-" + mid).start()


# -- the board -----------------------------------------------------------------
def _board_ro():
    return sqlite3.connect("file:%s?mode=ro" % (roster.HERMES / "kanban.db"), uri=True, timeout=5)


def _depth_share(steps, limit_min):
    """This step's share of the time: the limit over the longest chain of steps
    that wait on one another."""
    depth = {}
    for s in steps:
        needs = json.loads(s["needs"] or "[]")
        depth[s["idx"]] = 1 + max([depth.get(n, 0) for n in needs] or [0])
    return max(1, limit_min // max(depth.values() or [1]))


def _brief(m, s, steps, agent):
    share = _depth_share(steps, m["time_limit_min"])
    linked = _saved_vault_reference(m["id"])
    access = ("\n\nThe mission has a Vault reference for operator sign-in. Tell the operator that it is linked, "
              "and ask for a redacted export if you need evidence from the service.") if linked else ""
    directory_policy = "\n\n" + soc_grp_directory.POLICY if company.current_slug() == company.MAIN else ""
    return (
        'You are working in the NEXORA mission "%s" (%s).\n\nMission objective: %s\n\nYour step (%d of %d): %s\n\n'
        "Write your work as deliverable.md in this card's workspace, %s long. That length is a rough target, not a limit: "
        "do NOT count words and do NOT trim or rewrite the draft to hit a number. Write it once, save it, and stop. "
        "Close your reply with one paragraph that ends with the path of that file.\n\nTime: the whole mission has %d minutes, counted from approval. "
        "Your step's share is about %d minutes.\n\nIf earlier steps handed you results, they are in your context."
        "\n\nIf this step requires the operator to sign in or provide an approved export, "
        "use the socomec-vault-approval skill before blocking the card. Include this mission ID in the request purpose "
        "and put the Vault request ID in the card's block reason. Ask the operator to handle authentication in the service. "
        "Do not search password stores, profile files, or browser data for credentials. "
        "Keep credentials out of card text and deliverables."
        % (m["name"] or m["objective"][:60], m["id"], m["objective"], s["idx"] + 1, len(steps), s["title"],
           LENGTHS.get(m["length"], LENGTHS["medium"]), m["time_limit_min"], share)) + access + directory_policy


def _card_id(out):
    try:
        a = out.index("{")
        return json.loads(out[a:]).get("id")
    except (ValueError, AttributeError):
        mm = re.search(r"\bt_[0-9a-f]{6,}\b", out)
        return mm.group(0) if mm else None


def _create_card(m, s, steps, parent_cards, note=None):
    ag = next((a for a in _agents() if a["code"] == s["agent"]), None)
    if not ag:
        raise hermesctl.CtlError("agent %s is no longer on the crew" % s["agent"])
    minutes = _depth_share(steps, m["time_limit_min"]) if m["max_attempts"] is not None else m["time_limit_min"]
    args = ["kanban", "create", hermesctl.Text("[%s] %s" % (m["id"], s["title"])), "--assignee", ag["profile"],
            "--created-by", "nexora", "--max-runtime", "%dm" % minutes, "--json", "--body-file", "-"]
    if m["max_attempts"] is not None:
        args += ["--max-retries", str(m["max_attempts"])]
    for p in parent_cards:
        args += ["--parent", p]
    topic = m["objective"] + " " + s["title"]
    body = (vault.customer_context(topic) + knowledge.context(topic) + _brief(m, s, steps, ag)
            + ("\n\nOwner's note for this revision: %s" % note if note else ""))
    rc, out, err = hermesctl.run(args, input=body)
    cid = _card_id(out)
    if rc != 0 or not cid:
        raise hermesctl.CtlError((err or out).strip()[-300:] or "hermes kanban create failed")
    return cid


def _close_cards(mid):
    """For every open card, IN THIS ORDER: reclaim (kills the worker), assign to
    none, archive. Assigning none to a card that is still running is silently
    ignored, and reclaim alone does not unassign, so any other order leaves the
    card archived and still owned by an agent. Three calls, never int(): ids are
    opaque strings."""
    unclosed = []
    for s in _steps(mid):
        c = s["card"]
        if not c or s["status"] in ("done", "failed", "skipped") and not _card_open(c):
            continue
        for verb in (["kanban", "reclaim", c], ["kanban", "assign", c, "none"], ["kanban", "archive", c]):
            try:
                hermesctl.run(verb)
            except hermesctl.CtlError:
                pass  # reclaim on a card that is not running fails; the next two still matter
        if _card_open(c):
            unclosed.append(c)
    return unclosed


def _card_open(cid):
    try:
        c = _board_ro()
        try:
            r = c.execute("SELECT status FROM tasks WHERE id=?", (cid,)).fetchone()
        finally:
            c.close()
        return bool(r and r[0] in OPEN_CARD)
    except sqlite3.Error:
        return True


def _find_doc(task_id, ws):
    """deliverable.md, else the largest .md, in the workspace OR where Hermes
    moves a finished card's folder (kanban/attachments/<card>)."""
    dirs = ([Path(ws)] if ws else []) + [roster.HERMES / "kanban" / "attachments" / task_id]
    for d in dirs:
        try:
            if (d / "deliverable.md").is_file():
                return (d / "deliverable.md").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    best = None
    for d in dirs:
        try:
            for p in d.rglob("*.md"):
                if p.is_file() and (best is None or p.stat().st_size > best.stat().st_size):
                    best = p
        except OSError:
            continue
    return best.read_text(encoding="utf-8", errors="replace") if best else None


def _clean(t):
    return (t or "").replace("**", "").replace("—", " - ").replace("–", "-")


def _correct_linked_vault_claims(text):
    text = re.sub(
        r", and no credentials exist in the browser vault, profile vault, or the project secret store"
        r"\s*-\s*re-checked this run; per policy I do not guess or brute-force\.",
        ". This mission links to Vault for operator sign-in. The agent did not verify the live configuration.",
        text, flags=re.IGNORECASE,
    )
    return re.sub(
        r"(?m)^- If operator credentials for [^\n]+ are provisioned into the vault/secret store, "
        r"re-running this step returns[^\n]+",
        "- Confirm the actual device configuration before applying the change.",
        text, flags=re.IGNORECASE,
    )


def _report(m, steps):
    """The mission's result, built from the step documents. Written the way the
    Docs reader reads: a blank line around every heading and list item."""
    names = {a["code"]: a["short"] for a in _agents()}
    out = ["# %s" % _clean(m["name"] or m["objective"][:60]), "", "## Summary", ""]
    for i, s in enumerate(steps, 1):
        first = _clean((s["summary"] or s["error"] or "No summary was written.").strip().splitlines()[0][:240]) \
            if (s["summary"] or s["error"]) else "No summary was written."
        out += ["%d. %s: %s" % (i, names.get(s["agent"], s["agent"]), first), ""]
    for i, s in enumerate(steps, 1):
        out += ["## Step %d: %s" % (i, _clean(s["title"])), "", "By %s." % names.get(s["agent"], s["agent"]), ""]
        if s["status"] == "failed":
            out += ["This step failed: %s" % _clean(s["error"] or "no reason was recorded."), ""]
        elif s["doc"]:
            out += [_clean(s["doc"]).strip(), ""]
        else:
            said = _clean((s["summary"] or "").strip())
            out += ["This step wrote nothing." + (" The agent said: " + said if said else ""), ""]
    report = "\n".join(out).strip() + "\n"
    return _correct_linked_vault_claims(report) if _saved_vault_reference(m["id"]) else report


def _stop(m, status, why):
    unclosed = _close_cards(m["id"])
    if unclosed:
        message = "Could not confirm that these cards stopped: " + ", ".join(unclosed)
        if m["error"] != message:
            _set(m["id"], error=message)
            _ev(m["id"], "error", message)
        return False
    now = time.time()
    store.execute("UPDATE mission_steps SET status='skipped',completed_at=?,error=? "
                  "WHERE mission_id=? AND status IN ('pending','running')", (now, why, m["id"]))
    _set(m["id"], status=status, completed_at=now, error=why if status == "stopped" else None)
    _ev(m["id"], status, why)
    store.audit("operator", "mission." + status, {"id": m["id"], "why": why})
    journal(m["id"])
    return True


def _finish(m, steps):
    now = time.time()
    # A step whose card has finished by now: look once more for its document
    # before the report is composed.
    report = _report(m, steps)
    # A card can be marked done by an agent that merely REFUSED the job ("completed by refusing...", NX-1008):
    # it looked like a success and nothing was delivered. A mission where no step wrote a document is never
    # delivered on its own: it goes to review with a plain warning on top.
    produced = [s for s in steps if s["status"] == "done" and s["doc"]]
    if not produced:
        report = ("# Nothing was produced\n\nNo step of this mission wrote a deliverable. Read each step below to see what the agent said, "
                  "then reword the objective and press Run again.\n\n") + report
        _ev(m["id"], "warning", "No step produced a deliverable, so this is held for your review instead of being delivered.")
    final = "review" if (m["review"] or not produced) else "delivered"
    _set(m["id"], status=final, result=report, completed_at=now, delivered_at=now if final == "delivered" else None)
    first = next((a for a in _agents() if a["profile"] == "default"), None)
    docs.file_mission(m["id"], (first or {"code": "YOU"})["code"], m["name"] or m["objective"][:60], report,
                      "In review" if final == "review" else "Delivered")
    _ev(m["id"], final, "All steps are finished. The report is %s." %
        ("ready for your review" if final == "review" else "delivered"))
    journal(m["id"])


def _tick():
    with _mlock:
        for m in store.query("SELECT id,objective,status FROM missions WHERE status=? AND cleared_at IS NULL", (WAITING_FOR_VAULT,)):
            mid = m["id"]
            if not _planning_vault_block(m):
                _set(mid, status="planning", planned_at=None, completed_at=None, error=None)
                _ev(mid, "plan", "Vault access is ready. Planning started.")
                _start_plan(mid)
        for m in store.query("SELECT m.*,c.max_attempts FROM missions m LEFT JOIN mission_controls c ON c.mission_id=m.id "
                             "WHERE m.status='running' AND m.cleared_at IS NULL"):
            try:
                _watch(m)
            except Exception:
                import traceback
                traceback.print_exc()


VAULT = company.LazyPath("vault")


def journal(mid):
    """A durable note per mission in the Obsidian vault the agents already read through their obsidian
    tool. Chat sessions and a 2 KB memory file cannot answer "what was NX-1008?" a week later; a note can.
    Rewritten on every finish, so it never goes stale. Never raises: a missing vault must not break a mission."""
    try:
        m = _mission(mid)
        if not m or not VAULT.parent.exists():
            return
        steps = _steps(mid)
        d = VAULT / "NEXORA" / "Missions"
        d.mkdir(parents=True, exist_ok=True)
        names = {a["code"]: a["short"] for a in _agents()}
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else ""
        lines = ["---", "mission: %s" % mid, "status: %s" % m["status"], "created: %s" % fmt(m["created_at"]),
                 "finished: %s" % fmt(m["completed_at"]), "team: %s" % ", ".join(names.get(c, c) for c in json.loads(m["team"] or "[]")),
                 "tags: [nexora, mission]", "---", "", "# %s: %s" % (mid, m["name"] or m["objective"][:60]), "",
                 "**Objective:** %s" % m["objective"], "", "## Steps", ""]
        for s in steps:
            lines.append("- %d. %s [%s] %s%s" % (s["idx"] + 1, names.get(s["agent"], s["agent"]), s["status"], s["title"],
                         (" (" + s["error"][:200] + ")") if s["error"] else ""))
        if m["error"]:
            lines += ["", "**Error:** %s" % m["error"]]
        if m["result"]:
            lines += ["", "## Report", "", m["result"]]
        (d / ("%s.md" % mid)).write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        import traceback
        traceback.print_exc()


def _watch(m):
    steps = _steps(m["id"])
    now = time.time()
    if m["started_at"] and now > m["started_at"] + m["time_limit_min"] * 60:
        return _stop(m, "stopped", "The time limit of %d minutes was reached." % m["time_limit_min"])
    try:
        c = _board_ro()
    except sqlite3.Error:
        return
    try:
        for s in steps:
            if not s["card"] or s["status"] in ("done", "failed", "skipped"):
                continue
            t = c.execute("SELECT status, started_at, completed_at, workspace_path, consecutive_failures, "
                          "last_failure_error FROM tasks WHERE id=?", (s["card"],)).fetchone()
            if not t:
                continue
            status, started, completed, ws, fails, lerr = t
            runs = c.execute("SELECT summary, outcome, error FROM task_runs WHERE task_id=? ORDER BY id", (s["card"],)).fetchall()
            crashes = sum(1 for r in runs if r[1] in ("crashed", "timed_out", "spawn_failed", "gave_up"))
            # A crashed card does not stay crashed: the dispatcher requeues it, so a
            # step already marked failed could run a third time. Count and cap.
            limit = m["max_attempts"] or RETRY_CAP
            if status in OPEN_CARD and max(crashes, fails or 0) >= limit:
                return _stop(m, "stopped", "Step %d reached its limit of %d failed attempt(s)." % (s["idx"] + 1, limit))
            if status == "done":
                summary = next((r[0] for r in reversed(runs) if r[0]), None)
                doc = _find_doc(s["card"], ws)
                store.execute("UPDATE mission_steps SET status='done', completed_at=?, summary=?, doc=? WHERE id=?",
                              (completed or now, summary, doc, s["id"]))
                _ev(m["id"], "step", "Step %d finished: %s" % (s["idx"] + 1, s["title"]))
            elif status == "blocked" or status == "archived":
                # When an agent blocks its own card the reason lives in the card's 'blocked' event and the
                # run summary, not in last_failure_error, so it was reported as a bare "The card was blocked."
                why = None
                ev = c.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='blocked' ORDER BY id DESC LIMIT 1",
                               (s["card"],)).fetchone()
                if ev and ev[0]:
                    try:
                        why = json.loads(ev[0]).get("reason")
                    except ValueError:
                        why = None
                why = why or next((r[0] for r in reversed(runs) if r[1] == "blocked" and r[0]), None)
                err = lerr or why or next((r[2] for r in reversed(runs) if r[2]), None) or "The card was %s." % status
                if status == "blocked" and why:
                    err = "The agent stopped and blocked this step: " + why
                store.execute("UPDATE mission_steps SET status='failed', completed_at=?, error=? WHERE id=?",
                              (now, err[:600], s["id"]))
                _ev(m["id"], "step", "Step %d failed: %s" % (s["idx"] + 1, err[:200]))
            elif (status == "running" or started) and s["status"] != "running":
                store.execute("UPDATE mission_steps SET status='running', started_at=? WHERE id=?",
                              (started or now, s["id"]))
                _ev(m["id"], "step", "Step %d started: %s" % (s["idx"] + 1, s["title"]))
    finally:
        c.close()
    steps = _steps(m["id"])
    # A step that waits on a failed one can never run: close it out so the
    # mission does not wait for it for ever.
    failed = {s["idx"] for s in steps if s["status"] in ("failed", "skipped")}
    for s in steps:
        if s["status"] in ("pending", "running") and set(json.loads(s["needs"] or "[]")) & failed:
            for verb in (["kanban", "reclaim", s["card"]], ["kanban", "assign", s["card"], "none"], ["kanban", "archive", s["card"]]):
                if s["card"]:
                    try:
                        hermesctl.run(verb)
                    except hermesctl.CtlError:
                        pass
            store.execute("UPDATE mission_steps SET status='skipped', completed_at=?, error=? WHERE id=?",
                          (now, "Skipped because a step it depended on failed.", s["id"]))
            failed.add(s["idx"])
            _ev(m["id"], "step", "Step %d was skipped because a step it depends on failed." % (s["idx"] + 1))
    steps = _steps(m["id"])
    if steps and all(s["status"] in ("done", "failed", "skipped") for s in steps):
        _finish(m, steps)


def _loop():
    while True:
        time.sleep(POLL_S)
        try:
            company.each(_tick)
        except Exception:
            import traceback
            traceback.print_exc()


# -- verbs ---------------------------------------------------------------------
def _approve(m, ApiError):
    if _directory_request(m):
        raise ApiError(409, "Use Run directory lookup for this mission.")
    steps = _steps(m["id"])
    if not steps:
        raise ApiError(400, "This mission has no steps to run")
    blocked = _run_preflight(m, steps)
    if blocked:
        raise ApiError(409, blocked)
    _set(m["id"], status="running", started_at=time.time(), error=None)
    cards, placed, failed = {}, 0, set()
    for s in steps:
        needs = json.loads(s["needs"] or "[]")
        if set(needs) & failed:
            store.execute("UPDATE mission_steps SET status='skipped', error=? WHERE id=?",
                          ("Skipped because a step it depended on could not be placed.", s["id"]))
            failed.add(s["idx"])
            continue
        try:
            cid = _create_card(m, s, steps, [cards[n] for n in needs if n in cards])
            cards[s["idx"]] = cid
            placed += 1
            store.execute("UPDATE mission_steps SET card=?, status='pending' WHERE id=?", (cid, s["id"]))
        except hermesctl.CtlError as e:
            # No card means nothing to watch: left alone, the mission would wait for ever.
            store.execute("UPDATE mission_steps SET status='failed', error=? WHERE id=?", (str(e)[:400], s["id"]))
            failed.add(s["idx"])
            _ev(m["id"], "error", "Step %d could not be placed on the board: %s" % (s["idx"] + 1, e))
    if placed == 0:
        _stop(_mission(m["id"]), "stopped", "No step could be placed on the board.")
    else:
        _ev(m["id"], "approved", "Approved. %d card%s placed on the board." % (placed, "" if placed == 1 else "s"))
        store.audit("operator", "mission.approve", {"id": m["id"], "cards": placed})


def _send_back(m, note, ApiError):
    required, approval = _vault_requirement(m["id"])
    available = _vault_available(m["id"])
    blocked = _vault_block(bool(_LIVE_SSH.search(note)), available, required, approval) or _ssh_preflight([note], available)
    if blocked:
        raise ApiError(409, blocked)
    steps = _steps(m["id"])
    last = steps[-1] if steps else None
    agent = last["agent"] if last else next(a["code"] for a in _agents() if a["profile"] == "default")
    idx = len(steps)
    title = ("Revision: " + note.strip())[:200]
    store.execute("INSERT INTO mission_steps(mission_id,idx,agent,title,needs) VALUES(?,?,?,?,?)",
                  (m["id"], idx, agent, title, json.dumps([last["idx"]] if last else [])))
    new = _steps(m["id"])[-1]
    _set(m["id"], status="running", started_at=time.time(), completed_at=None, delivered_at=None)
    try:
        cid = _create_card(_mission(m["id"]), new, _steps(m["id"]), [last["card"]] if last and last["card"] else [], note)
        store.execute("UPDATE mission_steps SET card=? WHERE id=?", (cid, new["id"]))
        _ev(m["id"], "send_back", "Sent back for a revision: %s" % note.strip()[:200])
    except hermesctl.CtlError as e:
        store.execute("UPDATE mission_steps SET status='failed', error=? WHERE id=?", (str(e)[:400], new["id"]))
        _ev(m["id"], "error", "The revision step could not be placed: %s" % e)


def register(route, ApiError):
    store.ensure(_SCHEMA, "missions")
    store.ensure(changes.SCHEMA, "changes")
    # A plan interrupted by a restart has no thread any more.
    def _resume():
        for m in store.query("SELECT id FROM missions WHERE status='planning' AND cleared_at IS NULL"):
            _start_plan(m["id"])
    company.each(_resume)
    threading.Thread(target=_loop, daemon=True, name="mission-watch").start()

    def _int_in(v, allowed, default, name):
        if v is None:
            return default
        if not isinstance(v, int) or isinstance(v, bool) or v not in allowed:
            raise ApiError(400, "%s must be one of %s" % (name, allowed))
        return v

    @route("GET", "/api/missions")
    def list_missions(req, query, body):
        if query.get("archived") == "1":
            where = "WHERE m.cleared_at IS NOT NULL"
            order = "m.cleared_at DESC, m.num DESC"
        else:
            where = "" if query.get("all") == "1" else "WHERE m.cleared_at IS NULL"
            order = "m.num DESC"
        rows = store.query("SELECT m.*,c.max_attempts FROM missions m LEFT JOIN mission_controls c ON c.mission_id=m.id "
                           + where + " ORDER BY " + order)
        return {"missions": [_public(m) for m in rows], "limits": LIMITS,
                "vault_references": True, "change_evidence": True}

    @route("GET", "/api/missions/runs")
    def mission_runs(req, query, body):
        mid = query.get("id", "")
        if not ID_RE.fullmatch(mid) or not _mission(mid):
            raise ApiError(404, "Mission not found.")
        steps = _steps(mid)
        if not any(s["card"] for s in steps):
            return {"steps": []}
        try:
            db = _board_ro()
        except sqlite3.Error as exc:
            raise ApiError(503, "The Hermes board is unavailable.") from exc
        try:
            output = []
            for s in steps:
                if not s["card"]:
                    continue
                card = db.execute(
                    "SELECT status,last_heartbeat_at,consecutive_failures FROM tasks WHERE id=?", (s["card"],)
                ).fetchone()
                if not card:
                    continue
                recent = db.execute(
                    "SELECT started_at,ended_at,COALESCE(outcome,status),(SELECT COUNT(*) FROM task_runs WHERE task_id=?) "
                    "FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 8", (s["card"], s["card"]),
                ).fetchall()
                output.append({"step": s["idx"] + 1, "agent": s["agent"], "title": s["title"], "card": s["card"],
                               "status": card[0], "heartbeat": card[1], "failures": card[2] or 0,
                               "attempts": [{"number": row[3] - i, "started_at": row[0], "ended_at": row[1], "outcome": row[2]}
                                            for i, row in enumerate(recent)]})
        except sqlite3.Error as exc:
            raise ApiError(503, "Could not read Hermes worker attempts.") from exc
        finally:
            db.close()
        return {"steps": output}

    @route("POST", "/api/missions")
    def launch(req, query, body):
        obj = body.get("objective")
        if not isinstance(obj, str) or not obj.strip():
            raise ApiError(400, "objective is required")
        if len(obj) > 4000:
            raise ApiError(400, "objective is limited to 4000 characters")
        name = (body.get("name") or "").strip()[:120] or obj.strip()[:60]
        change_control = body.get("change_control", False)
        vault_approval_required = body.get("vault_approval_required", False)
        target = body.get("change_target", "")
        if not isinstance(change_control, bool) or not isinstance(vault_approval_required, bool) or not isinstance(target, str) or len(target.strip()) > changes.FIELDS["target"]:
            raise ApiError(400, "Use a valid mission type and a change target of up to 300 characters.")
        status = "change_control" if change_control else "planning"
        directory_lookup = bool(_directory_request({"objective": obj, "status": status}))
        vault_approval_required = vault_approval_required or directory_lookup
        evidence_id = body.get("evidence_id")
        evidence = None
        if evidence_id is not None:
            if not change_control or type(evidence_id) is not int or not 0 < evidence_id < 2**63:
                raise ApiError(400, "Choose a valid Knowledge document for a change mission.")
            try:
                evidence = knowledge.selected_evidence(evidence_id, target + " " + obj)
            except knowledge.DocumentError as exc:
                raise ApiError(400, str(exc)) from exc
        entry_id = body.get("vault_entry")
        vault_target = None
        if entry_id is not None:
            vault_target = credential_vault.reference(entry_id)
            if vault_target is None:
                raise ApiError(400, "Select an available credential from this company's Vault.")
            if change_control and vault_target.casefold() != target.strip().casefold():
                raise ApiError(400, "The change target must match the selected Vault service label.")
        if not change_control and (vault_approval_required or (_LIVE_SSH.search(obj) and vault_target is None)):
            status = WAITING_FOR_VAULT
        length = body.get("length") or "medium"
        if length not in LENGTHS:
            raise ApiError(400, "length must be short, medium or long")
        agents = body.get("agents") or []
        if not isinstance(agents, list) or not all(isinstance(a, str) for a in agents):
            raise ApiError(400, "agents must be a list of agent codes")
        real = {a["code"] for a in _agents()}
        bad = [a for a in agents if a not in real]
        if bad:
            raise ApiError(400, "Not on the crew: " + ", ".join(bad))
        auto = bool(body.get("auto_team", not agents))
        limit = _int_in(body.get("time_limit_min"), LIMITS["time"], 60, "time_limit_min")
        maxs = _int_in(body.get("max_steps"), LIMITS["steps"], 4, "max_steps")
        max_attempts = _int_in(body.get("max_attempts"), LIMITS["attempts"], None, "max_attempts")
        with _mlock:
            last = store.one("SELECT MAX(num) AS n FROM missions")
            num = (last["n"] or 1000) + 1
            mid = "NX-%d" % num
            at = time.time()
            db = store.con()
            with db:
                db.execute(
                    "INSERT INTO missions(id,num,name,objective,status,created_at,max_steps,time_limit_min,review,length,"
                    "priority,deadline,team,auto_team) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (mid, num, name, obj.strip(), status, at, maxs, limit, 1 if body.get("review", True) else 0,
                     length, str(body.get("priority") or "")[:20], str(body.get("deadline") or "")[:40],
                     json.dumps(agents), 1 if auto else 0))
                change_id = changes.queue_draft(db, name, target.strip(), at, mission_id=mid, evidence=evidence) if change_control else None
                if not change_control and max_attempts is not None:
                    db.execute("INSERT INTO mission_controls(mission_id,max_attempts) VALUES(?,?)", (mid, max_attempts))
                if vault_target is not None:
                    db.execute("INSERT INTO mission_vault_references(mission_id,entry_id,target) VALUES(?,?,?)",
                               (mid, entry_id, vault_target))
                if vault_approval_required:
                    db.execute("INSERT INTO mission_vault_controls(mission_id,approval_required) VALUES(?,1)", (mid,))
                event = "ITSM proposal #%d queued for drafting." % change_id if change_control else "Mission created. Planning has started."
                if status == WAITING_FOR_VAULT:
                    event = "Mission saved. Waiting for Vault access before planning."
                db.execute("INSERT INTO mission_events(mission_id,ts,kind,text) VALUES(?,?,?,?)", (mid, at, "created", event))
            store.audit("operator", "mission.launch", {"id": mid})
            if vault_approval_required:
                ops.request_mission_vault_approval(mid)
        if change_control:
            return {"id": mid, "status": status, "change_id": change_id}
        if status == "planning":
            _start_plan(mid)
        return {"id": mid, "status": status, "directory_lookup": directory_lookup}

    @route("POST", "/api/missions/directory-lookup")
    def directory_lookup(req, query, body):
        ops.require_operator(req, body, ApiError)
        mid = body.get("id")
        if not isinstance(mid, str) or not ID_RE.fullmatch(mid):
            raise ApiError(400, "Invalid mission id")
        with _mlock:
            m = _mission(mid)
            if not m:
                raise ApiError(404, "No such mission")
            request = _directory_request(m)
            if (not request or m["cleared_at"] is not None
                    or m["status"] not in (WAITING_FOR_VAULT, "awaiting_approval", "review", "stopped", "delivered")):
                raise ApiError(409, "This mission is unavailable for a directory lookup.")
            blocked = _planning_vault_block(m)
            if blocked:
                raise ApiError(409, blocked)
            if mid in _directory_in_progress:
                raise ApiError(409, "A directory lookup is already running for this mission.")
            _directory_in_progress.add(mid)
        try:
            kind, identifier = request
            result = soc_grp_directory.lookup(identifier, by_display_name=kind == "email")
            reply = soc_grp_directory.answer(request, authorized=True, read_user=lambda *_a, **_kw: result)
            succeeded = result["status"] == "found" and (
                kind != "email" or bool((result.get("user") or {}).get("email")))
            # Keep the live record in the operator's response only.
            report = ("The directory lookup completed. Use Run directory lookup to view a fresh result."
                      if succeeded else reply)
            with _mlock:
                current = _mission(mid)
                if (not current or current["cleared_at"] is not None or current["status"] == "cancelled"
                        or _planning_vault_block(current)):
                    raise ApiError(409, "The mission or its Vault approval changed during the directory lookup.")
                now = time.time()
                _set(mid, status="delivered" if succeeded else "stopped", result=report,
                     completed_at=now, delivered_at=now if succeeded else None, error=None)
                _ev(mid, "directory", "The operator's read-only directory lookup completed."
                    if succeeded else "The directory lookup did not verify the requested information.")
            return {"reply": reply}
        finally:
            with _mlock:
                _directory_in_progress.discard(mid)

    @route("POST", "/api/missions/action")
    def action(req, query, body):
        act, mid = body.get("action"), body.get("id")
        # Validated before any subprocess can be started.
        if act not in ACTIONS:
            raise ApiError(400, "action must be one of: " + ", ".join(ACTIONS))
        if not isinstance(mid, str) or not ID_RE.fullmatch(mid):
            raise ApiError(400, "Invalid mission id")
        note = body.get("note") if isinstance(body.get("note"), str) else ""
        with _mlock:
            m = _mission(mid)
            if not m:
                raise ApiError(404, "No such mission")
            st = m["status"]
            if mid in _directory_in_progress:
                raise ApiError(409, "Wait for the directory lookup to finish.")
            if act in ("archive", "restore", "clear"):
                if act == "clear" and st not in TERMINAL:
                    raise ApiError(400, "Clear is only available for finished missions.")
                _set_archived(m, act != "restore", ApiError)
                return {"mission": _public(_mission(mid))}
            if m["cleared_at"] is not None:
                raise ApiError(409, "Restore the mission from Archive before changing it.")
            if st == "change_control":
                raise ApiError(409, "Review and manage this mission in Changes.")

            def need(*states):
                if st not in states:
                    raise ApiError(400, "Cannot %s a mission that is %s" % (act, st))
            if act == "approve":
                if _directory_request(m):
                    need(WAITING_FOR_VAULT, "awaiting_approval", "review", "stopped", "delivered")
                    blocked = _planning_vault_block(m)
                    if blocked:
                        raise ApiError(409, blocked)
                    return {"mission": _public(m), "next_action": "directory_lookup"}
                need("awaiting_approval")
                _approve(m, ApiError)
            elif act == "accept":
                need("review")
                _set(mid, status="delivered", delivered_at=time.time())
                docs.file_mission(mid, "YOU", m["name"] or mid, m["result"] or "", "Delivered")
                _ev(mid, "delivered", "Accepted and delivered.")
                journal(mid)
                store.audit("operator", "mission.accept", {"id": mid})
            elif act == "send_back":
                need("review")
                if not note.strip():
                    raise ApiError(400, "A note is required to send a mission back")
                _send_back(m, note, ApiError)
                store.audit("operator", "mission.send_back", {"id": mid})
            elif act == "replan":
                need("awaiting_approval", "review", "stopped")
                blocked = _planning_vault_block(m)
                if blocked:
                    _set(mid, status=WAITING_FOR_VAULT)
                    _ev(mid, "replan", "Replan requested. " + blocked)
                else:
                    _set(mid, status="planning", planned_at=None, completed_at=None, error=None)
                    _ev(mid, "replan", "Replanning started.")
                    _start_plan(mid)
                store.audit("operator", "mission.replan", {"id": mid})
            elif act in ("stop", "cancel"):
                need(WAITING_FOR_VAULT, "planning", "awaiting_approval", "running", "review")
                if not _stop(m, "stopped" if act == "stop" else "cancelled",
                             "Stopped by the operator." if act == "stop" else "Cancelled by the operator."):
                    raise ApiError(409, "The stop could not be confirmed on the Hermes board.")
            return {"mission": _public(_mission(mid))}

    @route("POST", "/api/missions/clear")
    def clear_many(req, query, body):
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) and ID_RE.fullmatch(i) for i in ids):
            raise ApiError(400, "ids must be a list of mission ids")
        n = 0
        with _mlock:
            for i in ids:
                m = _mission(i)
                if m and m["status"] in TERMINAL and _set_archived(m, True, ApiError):
                    n += 1
        return {"cleared": n}
