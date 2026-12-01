"""roster.py — the crew, seat by seat.

Reads the HOST Hermes install strictly read-only (sqlite opened mode=ro,
SOUL.md and config.yaml as plain text) and never writes anywhere under it.
Our own state (the two-letter code memory) lives in the shared store under
~/nexora/data — a code is written down the first time a profile is seen and
reused forever, because portraits are keyed by code and a code that
re-letters reassigns everyone's face.

The dashboard consumes the exact shape in the record spec: roster() returns
{"agents": [...], "generated_at": ..., "fleet": {...}} and the route adds
"ok": true. Every error is an ApiError; a seat whose files cannot be read
is unreachable, never an exception.
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import avatars
import store

# The HOST install: $HERMES_HOME when set, ~/.hermes otherwise. Resolved
# once here and used everywhere; this module must not scatter two answers.
HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))

# Only these four words ever appear in a seat's "status": the dashboard's
# filters match exactly these and nothing else.
STATUSES = ("working", "active", "ready", "unreachable")
LABELS = {"working": "Working", "active": "Active today",
          "ready": "Ready", "unreachable": "Unreachable"}

# A card on the board counts as "working" while its heartbeat is this fresh.
WORKING_WINDOW_S = 15 * 60
# A seat with a turn inside this window is "active"; older is "ready".
ACTIVE_WINDOW_S = 24 * 3600
# How many recent user->assistant gaps feed the response-time average.
TURN_SAMPLES = 50
# A seat counts as a seat when it holds at least one of these; a deleted
# profile's folder can outlive the delete (profiles/.deleted on Windows),
# and counting bare folders would keep a removed agent on the page.
SEAT_MARKERS = ("config.yaml", "SOUL.md", "profile.yaml")
# Trailing role nouns a "short" name drops: "Executor Agent" -> "Executor".
SHORT_NOUNS = {"agent", "agents", "assistant", "bot", "ai"}
VOWELS = set("aeiou")
# finish_reason values that mean "the turn finished normally"; anything else
# on an assistant message is counted as a failed turn.
NORMAL_FINISH = {None, "stop", "tool_calls"}

# The store owns our writable state; the codes table is declared through the
# shared layer so every module's tables live in one place.
CODES_DDL = """
CREATE TABLE IF NOT EXISTS roster_codes (
    profile TEXT PRIMARY KEY,
    code    TEXT NOT NULL
)
"""
store.ensure(CODES_DDL, "roster")

# Dashboard polls every 5 s; re-reading fifteen databases every time is
# wasted work, so the roster is cached for a short window.
CACHE_TTL_S = 2.0
_cache = {"ts": 0.0, "data": None}


def _home(profile):
    """One helper every other function goes through."""
    return HERMES if profile == "default" else HERMES / "profiles" / profile


def _read_only(path):
    r"""sqlite3 connection, read-only via URI; Windows paths need / not \."""
    uri = "file:" + str(path).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def seats():
    """Profiles that actually exist on disk, default first, then A->Z.

    Discovery, not a list: an agent that was removed disappears from the
    dashboard on the next poll.
    """
    out = []
    try:
        if any((_home("default") / m).exists() for m in SEAT_MARKERS):
            out.append("default")
    except OSError:
        pass
    profiles = HERMES / "profiles"
    try:
        for d in sorted(os.listdir(profiles)):
            if d.startswith(".") or not (profiles / d).is_dir():
                continue
            if any((profiles / d / m).exists() for m in SEAT_MARKERS):
                out.append(d)
    except OSError:
        pass
    return out


def _soul_text(profile):
    """First ~40 lines of SOUL.md — names and roles open with the file."""
    p = _home(profile) / "SOUL.md"
    text = p.read_text(encoding="utf-8", errors="replace")
    return "\n".join(text.splitlines()[:40])


def _name_from_soul(text):
    """Match both customised openings; a heading is never a name, and the
    factory line 'You are Hermes Agent' has no 'the', so a fresh install
    falls through to the folder name. The name runs to the end of the line
    (minus the period) — 'Your name is CONTENT WRITER.' is one name."""
    for line in text.splitlines()[:5]:
        m = re.search(r"Your name is (.+?)[.]?\s*$", line)
        if m:
            return m.group(1).strip()
        m = re.search(r"You are the ([A-Za-z][A-Za-z0-9 .'-]*?)"
                      r"(?:[.,]|\s+of\b|$)", line)
        if m:
            return m.group(1).strip()
    return None


def _title_case(folder):
    return " ".join(w[:1].upper() + w[1:] for w in folder.split("-") if w)


def _role_from_soul(text, name):
    """The agent's own line: the first full sentence of the first line after
    the name line. A factory SOUL has no such line, so nameless seats get
    an empty role rather than a description we made up."""
    lines = [l for l in text.splitlines() if l.strip()]
    for i, line in enumerate(lines):
        if name and name.lower() in line.lower() and re.search(r"(Your name is|You are the)", line):
            if i + 1 < len(lines):
                m = re.search(r"[^.!?]+[.!?]", lines[i + 1])
                if m:
                    return m.group(0).strip()
            break
    return ""


def _model_from_config(profile):
    """model.default in config.yaml. No YAML parser exists and none may be
    installed, so scan lines: track the top-level key and take the first
    indented 'default:' line under 'model:'."""
    try:
        lines = (_home(profile) / "config.yaml").read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    top = None
    for line in lines:
        m = re.match(r"^([A-Za-z_][\w-]*):", line)
        if m:
            top = m.group(1)
            continue
        if top == "model":
            m = re.match(r"^\s+default:\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip().strip("'\"")
    return ""


def _short(name):
    words = name.split()
    while len(words) > 1 and words[-1].lower() in SHORT_NOUNS:
        words.pop()
    return " ".join(words)


# --- two-letter codes -------------------------------------------------------

def _base_code(name):
    words = [w for w in re.split(r"[\s-]+", name) if w]
    if len(words) > 1:
        # A crew name is addressed by its word initials (CW, BR), which is
        # also how the SOULs refer to each other.
        return "".join(w[0].upper() for w in words[:2])
    letters = [c for c in name[:2] if c.isalnum()]
    return "".join(c.upper() for c in letters) or name[:1].upper()


def _consonant_code(word, taken):
    """First letter + first later consonant: designer/dev/developer all give
    DE, so the collision takes the next consonant."""
    if not word:
        return None
    first = word[0].upper()
    for ch in word[1:]:
        if ch.isalpha() and ch.lower() not in VOWELS:
            cand = first + ch.upper()
            if cand not in taken:
                return cand
    return None


def _digit_code(word, taken):
    if not word:
        return None
    first = word[0].upper()
    for d in "0123456789":
        cand = first + d
        if cand not in taken:
            return cand
    return None


def _assign_codes(profile_names):
    """Resolve every seat's code, reusing whatever was written down before.

    Memory is first: a code written on first sight is that profile's code
    forever. New seats get the base code if free, else the consonant tie
    break, else a digit; the order of first sight is deterministic (default
    first, then A->Z), so the result is stable.
    """
    names = dict(profile_names)
    taken = {}
    for row in store.query("SELECT profile, code FROM roster_codes"):
        taken[row["profile"]] = row["code"]
    assigned = {}
    for profile in taken:
        assigned[profile] = taken[profile]
    used = set(taken.values())
    new = []
    for profile in seats():
        if profile in assigned:
            continue
        name = names.get(profile, profile)
        base = _base_code(name)
        code = None
        if base not in used:
            code = base
        else:
            words = [w for w in re.split(r"[\s-]+", name) if w]
            code = _consonant_code(words[0], used) or _digit_code(words[0], used)
        if code is None:
            raise store.ApiError(500, "no free two-letter code for " + profile)
        used.add(code)
        assigned[profile] = code
        new.append((profile, code))
    if new:
        for profile, code in new:
            store.execute("INSERT INTO roster_codes (profile, code) VALUES (?, ?)",
                          (profile, code))
    return assigned


# --- per-seat data ----------------------------------------------------------

def _state_stats(profile, now):
    """Everything the spec pulls out of state.db, or None if there is no
    state.db (a profile never spoken to is ready, not unreachable)."""
    path = _home(profile) / "state.db"
    if not path.exists():
        return None
    c = _read_only(path)
    try:
        sessions_total, = c.execute("SELECT count(*) FROM sessions").fetchone()
        row = c.execute(
            "SELECT max(last_activity_at), max(started_at) FROM sessions"
        ).fetchone()
        last_active = next((v for v in (row[0], row[1]) if v is not None),
                           None)
        day_ago = now - 24 * 3600
        sessions_24h, = c.execute(
            "SELECT count(*) FROM sessions WHERE last_activity_at >= ?",
            (day_ago,)).fetchone()
        week_ago = now - 7 * 24 * 3600
        messages_7d, = c.execute(
            "SELECT count(*) FROM messages WHERE timestamp >= ?",
            (week_ago,)).fetchone()
        # Tokens of the sessions that were alive in the last day, straight
        # from the session rows (no join needed for the roster).
        tokens_24h, = c.execute(
            "SELECT coalesce(sum(input_tokens + output_tokens"
            " + cache_read_tokens + cache_write_tokens + reasoning_tokens), 0)"
            " FROM sessions WHERE last_activity_at >= ?",
            (day_ago,)).fetchone()

        you = [0] * 24
        agent = [0] * 24
        failed = [0] * 24
        rows = c.execute(
            "SELECT role, timestamp, finish_reason FROM messages"
            " WHERE timestamp >= ?", (day_ago,)
        ).fetchall()
        for role, ts, finish in rows:
            bucket = min(23, max(0, int((now - ts) // 3600))
                         if (now - ts) >= 0 else 23)
            idx = 23 - bucket  # 0 = oldest hour, 23 = current
            if role == "user":
                you[idx] += 1
            elif role == "assistant":
                agent[idx] += 1
                if finish not in NORMAL_FINISH:
                    failed[idx] += 1

        # Recent turns: each of the last user messages, the first assistant
        # reply after it; the average of those gaps is the response time.
        users = [r[0] for r in c.execute(
            "SELECT timestamp FROM messages WHERE role = 'user'"
            " AND timestamp >= ? ORDER BY timestamp DESC LIMIT ?",
            (day_ago, TURN_SAMPLES))]
        assistant_ts = [r[0] for r in c.execute(
            "SELECT timestamp FROM messages WHERE role = 'assistant'"
            " AND timestamp >= ? ORDER BY timestamp", (day_ago,))]
        gaps = []
        for uts in users:
            for ats in assistant_ts:
                if ats > uts:
                    if 0 < ats - uts < 3600:
                        gaps.append(ats - uts)
                    break
        avg = round(sum(gaps) / len(gaps), 1) if gaps else None

        turns_total, = c.execute(
            "SELECT count(*) FROM messages"
            " WHERE role = 'assistant' AND timestamp >= ?", (day_ago,)
        ).fetchone()
        turns_failed, = c.execute(
            "SELECT count(*) FROM messages"
            " WHERE role = 'assistant' AND timestamp >= ?"
            " AND (finish_reason IS NULL OR finish_reason NOT IN ('stop','tool_calls'))"
            " AND finish_reason IS NOT NULL", (day_ago,)
        ).fetchone()

        # Calendar-month totals, in the operator's timezone.
        tz = _tz()
        month_start = _month_start(now, tz)
        mrow = c.execute(
            "SELECT coalesce(sum(max(0, coalesce(ended_at, last_activity_at)"
            " - started_at)), 0),"
            " coalesce(sum(input_tokens + output_tokens"
            " + cache_read_tokens + cache_write_tokens + reasoning_tokens), 0)"
            " FROM sessions WHERE started_at >= ?", (month_start,)
        ).fetchone()
        hours_month = round(mrow[0] / 3600.0, 2)
        tokens_month = int(mrow[1])

        # 7x24 heat: day rows (0 = today) x hour columns, message counts.
        heat = [[0] * 24 for _ in range(7)]
        for role, ts in c.execute(
                "SELECT role, timestamp FROM messages WHERE timestamp >= ?",
                (now - 7 * 24 * 3600,)):
            if role not in ("user", "assistant"):
                continue
            day = min(6, int((now - ts) // (24 * 3600)))
            hour = int(datetime.fromtimestamp(ts, tz).hour)
            heat[day][hour] += 1

        # Recent-session ticker rows.
        recent = c.execute(
            "SELECT coalesce(title, display_name), source, started_at,"
            " coalesce(message_count, 0) FROM sessions"
            " ORDER BY started_at DESC LIMIT 5").fetchall()
        return {
            "sessions_total": int(sessions_total),
            "last_active": last_active,
            "sessions_24h": int(sessions_24h),
            "messages_7d": int(messages_7d),
            "tokens_24h": int(tokens_24h),
            "hourly": {"you": you, "agent": agent, "failed": failed},
            "avg_response_s": avg,
            "turns_24h": {"total": int(turns_total), "failed": int(turns_failed)},
            "hours_month": hours_month,
            "tokens_month": tokens_month,
            "heat": heat,
            "recent": recent,
        }
    finally:
        c.close()


def _working_profiles(now):
    """Profiles with a board card that is running with a heartbeat in the
    last 15 minutes — a mission's worker can sit in one tool call for
    minutes without a message, and the city must not show it idle."""
    working = set()
    boards = [HERMES / "kanban.db"]
    profiles_dir = HERMES / "profiles"
    try:
        boards += [profiles_dir / d / "kanban.db"
                   for d in os.listdir(profiles_dir)]
    except OSError:
        pass
    for board in boards:
        if not board.exists():
            continue
        try:
            c = _read_only(board)
            try:
                rows = c.execute(
                    "SELECT assignee FROM tasks"
                    " WHERE status = 'running' AND last_heartbeat_at >= ?",
                    (now - WORKING_WINDOW_S,)).fetchall()
            finally:
                c.close()
            for (assignee,) in rows:
                if assignee:
                    working.add(assignee.strip().lower())
        except (sqlite3.Error, OSError):
            continue
    return working


def _missions_total():
    n = 0
    boards = [HERMES / "kanban.db"]
    profiles_dir = HERMES / "profiles"
    try:
        boards += [profiles_dir / d / "kanban.db"
                   for d in os.listdir(profiles_dir)]
    except OSError:
        pass
    for board in boards:
        if not board.exists():
            continue
        try:
            c = _read_only(board)
            try:
                n += c.execute("SELECT count(*) FROM tasks").fetchone()[0]
            finally:
                c.close()
        except (sqlite3.Error, OSError):
            continue
    return n


# --- gateway: one per install, reported once on the fleet ------------------

def _gateway():
    """gateway.pid is JSON {"pid": ..., "kind": "hermes-gateway", ...}, not a
    bare number — int()-ing the file would read the gateway as down for
    ever. Liveness is checked against the live process, and the state file
    supplies the rest."""
    out = {"running": False, "pid": None, "state": "down",
           "active_agents": 0, "version": ""}
    try:
        pid = int(json.loads(
            (HERMES / "gateway.pid").read_text(encoding="utf-8"))["pid"])
        out["pid"] = pid
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return out
    out["running"] = _pid_alive(pid)
    try:
        state = json.loads(
            (HERMES / "gateway_state.json").read_text(encoding="utf-8"))
        out["state"] = str(state.get("gateway_state", "unknown"))
        out["active_agents"] = int(state.get("active_agents", 0) or 0)
        out["version"] = str(state.get("code_version", ""))
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return out


def _pid_alive(pid):
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        k32.CloseHandle(h)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not ours to signal


# --- helpers ----------------------------------------------------------------

def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(store.settings().get("timezone") or "UTC")
    except Exception:
        from datetime import timezone
        return timezone.utc


def _month_start(now, tz):
    d = datetime.fromtimestamp(now, tz)
    first = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return first.timestamp()


def _source_label(name, raw_source):
    """A session named nexora-* is dashboard traffic: a plan is not a chat,
    and a dashboard chat is not a terminal."""
    if name and name.startswith("nexora-"):
        return "nexora-mission" if "-mission" in name else "nexora"
    return raw_source or ""


# --- the roster -------------------------------------------------------------

def _build_roster(force=False):
    now = time.time()
    profiles = seats()
    if not profiles:
        return {"agents": [], "generated_at": now,
                "fleet": {"seats": 0}}

    # Names first: SOUL name line wins, else the title-cased folder name —
    # the default seat's folder is the Hermes root itself, not 'default'.
    soul_texts, names, folders = {}, {}, {}
    readable = set()
    for profile in profiles:
        folder = HERMES.name if profile == "default" else profile
        folder = _title_case(folder)
        folders[profile] = folder
        try:
            text = _soul_text(profile)
            soul_texts[profile] = text
            readable.add(profile)
        except OSError:
            soul_texts[profile] = None
        names[profile] = _name_from_soul(text or "") or folder

    counts = {}
    for n in names.values():
        counts[n] = counts.get(n, 0) + 1
    for profile in profiles:
        if counts[names[profile]] > 1:
            names[profile] = folders[profile]
    # A folder-derived name can still collide with a SOUL name elsewhere;
    # such a seat goes by its own folder too, and the SOUL side keeps its
    # own SOUL — folders are unique, so the pass above is enough once.

    codes = _assign_codes((p, names[p]) for p in profiles)
    working = _working_profiles(now)

    agents = []
    fleet_hourly = {"you": [0] * 24, "agent": [0] * 24, "failed": [0] * 24}
    heat = [[0] * 24 for _ in range(7)]
    all_recent = []
    fleet = {
        "seats": len(profiles), "working_now": 0, "active_today": 0,
        "messages_7d": 0, "hours_month": 0.0, "tokens_month": 0,
        "sessions_24h": 0, "sessions_total": 0,
        "turns_24h": {"total": 0, "failed": 0},
        "handoffs_recent": [],
    }
    avgs = []

    for profile in profiles:
        name = names[profile]
        code = codes[profile]
        short = _short(name)
        text = soul_texts.get(profile)
        base = {
            "code": code,
            "short": short,
            "name": name,
            "role": _role_from_soul(text, name) if text else "",
            "profile": profile,
            "model": _model_from_config(profile) if profile in readable else "",
            "status": "unreachable",
            "status_label": LABELS["unreachable"],
            "present": profile in readable,
            "aliases": [code, short],
            "building": short + " HQ",
            # the face is owned by the avatars module; the record is its
            # only path to a page, so the choice comes straight from there
            "avatar": avatars.avatar_for(code),
            "portrait": avatars.portrait_for(code),
            "last_active": None,
            "stats": {
                "last_active": None, "avg_response_s": None,
                "sessions_24h": 0, "sessions_total": 0, "messages_7d": 0,
                "tokens_24h": 0,
                "hourly_24h": {"you": [0] * 24, "agent": [0] * 24},
            },
        }

        if profile not in readable:
            agents.append(base)
            continue

        stats = _state_stats(profile, now)
        last_active = stats["last_active"] if stats else None
        key = (name.lower(), short.lower())
        seat_working = (profile.lower() in working
                        or name.lower() in working
                        or key in working)

        if seat_working:
            status = "working"
        elif last_active and now - last_active < ACTIVE_WINDOW_S:
            status = "active"
        else:
            # No state.db, or quiet for a day: ready, never unreachable —
            # unreachable is for files that are there and cannot be read.
            status = "ready"

        base["status"] = status
        base["status_label"] = LABELS[status]
        base["last_active"] = last_active
        if stats:
            base["stats"] = {
                "last_active": last_active,
                "avg_response_s": stats["avg_response_s"],
                "sessions_24h": stats["sessions_24h"],
                "sessions_total": stats["sessions_total"],
                "messages_7d": stats["messages_7d"],
                "tokens_24h": stats["tokens_24h"],
                "hourly_24h": {k: list(v)
                               for k, v in stats["hourly"].items()
                               if k in ("you", "agent")},
            }
            if stats["avg_response_s"] is not None:
                avgs.append(stats["avg_response_s"])
            fleet["sessions_24h"] += stats["sessions_24h"]
            fleet["sessions_total"] += stats["sessions_total"]
            fleet["messages_7d"] += stats["messages_7d"]
            fleet["hours_month"] = round(
                fleet["hours_month"] + stats["hours_month"], 2)
            fleet["tokens_month"] += stats["tokens_month"]
            fleet["turns_24h"]["total"] += stats["turns_24h"]["total"]
            fleet["turns_24h"]["failed"] += stats["turns_24h"]["failed"]
            for k in ("you", "agent", "failed"):
                for i in range(24):
                    fleet_hourly[k][i] += stats["hourly"][k][i]
            for d in range(7):
                for h in range(24):
                    heat[d][h] += stats["heat"][d][h]
            for row in stats["recent"]:
                all_recent.append((row[2], profile, row))
        if status == "working":
            fleet["working_now"] += 1
        elif status == "active":
            fleet["active_today"] += 1
        agents.append(base)

    fleet["avg_response_s"] = round(sum(avgs) / len(avgs), 1) if avgs else None
    fleet["failed_24h"] = fleet["turns_24h"]["failed"]
    fleet["hourly_24h"] = fleet_hourly
    fleet["heat"] = heat
    fleet["heat_tz"] = store.settings().get("timezone") or "UTC"
    fleet["links"] = []          # no handoff/dependency rows on this install
    fleet["missions_total"] = _missions_total()
    all_recent.sort(key=lambda t: t[0], reverse=True)
    fleet["recent"] = [
        {"code": codes[p], "name": names[p],
         "source": _source_label(r[0], r[1]),
         "started_at": r[2], "messages": r[3]}
        for (_, p, r) in all_recent[:5]
    ]
    fleet["gateway"] = _gateway()

    return {"agents": agents, "generated_at": now, "fleet": fleet}


def roster(force=False):
    """The full record for the dashboard; cached for 2 s so a poller every
    5 s does not re-read fifteen databases each time."""
    now = time.time()
    if not force and _cache["data"] is not None and \
            now - _cache["ts"] < CACHE_TTL_S:
        return _cache["data"]
    data = _build_roster(force)
    _cache["ts"] = time.time()
    _cache["data"] = data
    return data


def register(route, ApiError):
    @route("GET", "/api/roster")
    def get_roster(req, query, body):
        # the router adds "ok": true; a seat's unreadable files already
        # surface as status, so a partial roster is still a 200
        return roster()

    @route("GET", "/api/agents")
    def agents_pulse(req, query, body):
        # the dashboard shim takes the product's whole pulse from this one
        # route: two consecutive failures and every page says "NEXORA is
        # out of reach". Same data as /api/roster, but lightweight and always
        # 200 so a partially-readable seat never takes the board offline.
        d = roster()
        agents = d.get("agents", [])
        return {
            "pulse": "ok",
            "count": len(agents),
            "agents": [{
                "code": a.get("code"),
                "name": a.get("name"),
                "profile": a.get("profile"),
                "status": a.get("status"),
                "present": a.get("present"),
            } for a in agents],
            "generated_at": d.get("generated_at"),
        }
