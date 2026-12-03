"""The fleet as the dashboard sees it. Reads the host Hermes install, never writes to it.

No routes here: server.py declares GET /api/agents and calls roster().
"""
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import company
import store

# The current company's Hermes home (the first company keeps ~/.hermes, or HERMES_HOME, a container's /opt/data).
HERMES = company.LazyPath("hermes")

STATUS_LABELS = {"working": "Working", "active": "Active today",
                 "ready": "Ready", "unreachable": "Unreachable"}
DAY = 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_codes(
  profile TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, created_at REAL NOT NULL);
"""

_caches = {}  # company slug -> {"at", "val"}
_cache_lock = threading.Lock()


def _home(profile):
    """The default profile's home is HERMES itself; the rest sit under profiles/."""
    return HERMES if profile in ("default", "", None) else HERMES / "profiles" / profile


def _cache():
    return _caches.setdefault(company.current_slug(), {"at": 0.0, "val": None})


def invalidate():
    with _cache_lock:
        _cache()["at"] = 0.0


# -- discovery ----------------------------------------------------------------
def seats():
    """Profiles that actually exist on disk. Never a hardcoded list: a removed
    agent must disappear."""
    out = ["default"]
    pdir = HERMES / "profiles"
    try:
        names = sorted(p.name for p in pdir.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        names = []
    for n in names:
        h = pdir / n
        # A deleted profile's folder can outlive the delete on Windows; only
        # a folder holding a profile file counts.
        if any((h / f).exists() for f in ("config.yaml", "SOUL.md", "profile.yaml")):
            out.append(n)
    return out


# -- identity -----------------------------------------------------------------
_NAME_RES = (re.compile(r"^\s*Your name is\s+([^.\n]+?)\s*\.?\s*$", re.I),
             re.compile(r"^\s*You are the\s+([^.,\n]+?)\s*[.,]", re.I))


def _read(path, limit=None):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def soul_name(profile):
    """The name a SOUL.md gives itself, or None on a factory SOUL. A heading
    is never a name."""
    for line in _read(_home(profile) / "SOUL.md", 4000).splitlines()[:20]:
        if line.lstrip().startswith("#"):
            continue
        for rx in _NAME_RES:
            m = rx.match(line)
            if m:
                return m.group(1).strip()
    return None


def _title(s):
    return " ".join(w.capitalize() for w in re.split(r"[\s_-]+", s) if w)


def _model(profile):
    """model.default, scanned for rather than parsed: no YAML parser is allowed."""
    in_model = False
    for line in _read(_home(profile) / "config.yaml").splitlines():
        if re.match(r"^model\s*:\s*$", line):
            in_model = True
            continue
        if in_model:
            if line and not line[0].isspace() and not line.startswith("#"):
                break
            m = re.match(r"^\s+(?:default|model)\s*:\s*[\"']?([^\"'#\n]+?)[\"']?\s*(?:#.*)?$", line)
            if m:
                return m.group(1).strip()
    return ""


def _description(profile):
    for line in _read(_home(profile) / "profile.yaml").splitlines():
        m = re.match(r"^description\s*:\s*[\"']?(.*?)[\"']?\s*$", line)
        if m:
            return m.group(1)
    return ""


def team_section(text):
    """Lines under a '## The team' heading, up to the next heading."""
    out, on = [], False
    for line in text.splitlines():
        if re.match(r"^#+\s*The team\b", line, re.I):
            on = True
            continue
        if on and re.match(r"^#+\s", line):
            break
        if on:
            out.append(line)
    return out


def _role(profile, name):
    """The agent's own line from its SOUL's team section. profile.yaml's
    description is cut at 80 characters by Hermes, so it is a last resort."""
    want = re.sub(r"\W+", "", (name or "").lower())
    for line in team_section(_read(_home(profile) / "SOUL.md")):
        m = re.match(r"^\s*[-*]\s*\**([^:()*]+?)\**\s*(?:\([^)]*\))?\s*:\s*(.+)$", line)
        if m and re.sub(r"\W+", "", m.group(1).lower()) == want:
            return m.group(2).strip()
    return _description(profile) or ("A general-purpose Hermes agent" if profile == "default" else "")


# -- codes --------------------------------------------------------------------
def _candidates(name):
    letters = re.sub(r"[^A-Za-z]", "", name).upper() or "XX"
    if len(letters) == 1:
        letters += "X"
    yield letters[:2]
    first = letters[0]
    for ch in letters[1:]:
        if ch not in "AEIOU":
            yield first + ch
    for d in "123456789":
        yield first + d


def code_for(profile, name, freeze=True):
    """Return the profile's two letter code, recording it the first time. A code
    that re-letters reassigns everyone's portrait, so it is written down."""
    store.ensure(_SCHEMA, "roster")
    row = store.one("SELECT code FROM agent_codes WHERE profile=?", (profile,))
    if row:
        return row["code"]
    taken = {r["code"] for r in store.query("SELECT code FROM agent_codes")}
    chosen = next((c for c in _candidates(name) if c not in taken), None)
    if chosen is None:  # 9 digits exhausted: fall back to a numbered code
        chosen = next(c for c in ("%s%d" % (name[:1].upper() or "X", i) for i in range(10, 100)) if c not in taken)
    if freeze:
        store.execute("INSERT OR IGNORE INTO agent_codes(profile,code,created_at) VALUES(?,?,?)",
                      (profile, chosen, time.time()))
        row = store.one("SELECT code FROM agent_codes WHERE profile=?", (profile,))
        return row["code"]
    return chosen


def set_code(profile, name):
    """Record a code from a name the caller knows (hire, rename), so a clone's
    inherited SOUL is never read in the window before it is rewritten."""
    return code_for(profile, name)


def forget_code(profile):
    store.ensure(_SCHEMA, "roster")
    store.execute("DELETE FROM agent_codes WHERE profile=?", (profile,))


# -- per seat facts -----------------------------------------------------------
def _ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def _hours_buckets(now):
    return [0] * 24


def _seat_stats(profile, now):
    db = _home(profile) / "state.db"
    if not db.exists():
        return None  # never spoken to: ready, not unreachable
    c = _ro(db)
    try:
        t24, t7 = now - DAY, now - 7 * DAY
        month0 = datetime.fromtimestamp(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        total = c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        s24 = c.execute("SELECT COUNT(*) FROM sessions WHERE started_at>=?", (t24,)).fetchone()[0]
        tok24 = c.execute("SELECT COALESCE(SUM(input_tokens+output_tokens),0) FROM sessions WHERE started_at>=?",
                          (t24,)).fetchone()[0]
        month = c.execute("SELECT COALESCE(SUM(input_tokens+output_tokens),0), "
                          "COALESCE(SUM(MAX(0, COALESCE(ended_at, last_activity_at, started_at)-started_at)),0) "
                          "FROM sessions WHERE started_at>=?", (month0,)).fetchone()
        last = c.execute("SELECT MAX(COALESCE(last_activity_at, started_at)) FROM sessions").fetchone()[0]
        you, agent = [0] * 24, [0] * 24
        pairs, last_user = [], None
        msgs = 0
        rows = c.execute("SELECT role, timestamp FROM messages WHERE timestamp>=? AND role IN ('user','assistant') "
                         "ORDER BY timestamp", (t7,)).fetchall()
        lastmsg = None
        for role, ts in rows:
            msgs += 1
            lastmsg = ts
            if ts >= t24:
                h = min(23, int((ts - t24) // 3600))
                (you if role == "user" else agent)[h] += 1
            if role == "user":
                last_user = ts
            elif last_user is not None:
                gap = ts - last_user
                if 0 <= gap < 900:
                    pairs.append(gap)
                last_user = None
        recent = c.execute("SELECT title, source, started_at, message_count FROM sessions "
                           "ORDER BY started_at DESC LIMIT 12").fetchall()
        heat_rows = c.execute("SELECT timestamp FROM messages WHERE timestamp>=? AND role IN ('user','assistant')",
                              (now - 28 * DAY,)).fetchall()
        return {
            "last_active": max([x for x in (last, lastmsg) if x] or [None]) if (last or lastmsg) else None,
            "avg_response_s": round(sum(pairs[-50:]) / len(pairs[-50:]), 1) if pairs else None,
            "sessions_24h": s24, "sessions_total": total, "messages_7d": msgs,
            "tokens_24h": int(tok24), "hourly_24h": {"you": you, "agent": agent},
            "_month_tokens": int(month[0]), "_month_hours": (month[1] or 0) / 3600.0,
            "_recent": recent, "_turns24": sum(agent), "_heat": [r[0] for r in heat_rows],
        }
    finally:
        c.close()


def _board(now):
    """Kanban facts: who is working, handoffs, and links between agents."""
    out = {"running": {}, "handoffs": [], "links": {}}
    db = HERMES / "kanban.db"
    if not db.exists():
        return out
    try:
        c = _ro(db)
    except sqlite3.Error:
        return out
    try:
        for assignee, hb, started in c.execute(
                "SELECT assignee, last_heartbeat_at, started_at FROM tasks WHERE status='running' AND assignee IS NOT NULL"):
            if (hb or started or 0) >= now - 900:  # a heartbeat in the last 15 minutes
                out["running"][assignee] = True
        out["handoffs"] = [dict(zip(("created_by", "assignee", "title"), r)) for r in c.execute(
            "SELECT created_by, assignee, title FROM tasks WHERE assignee IS NOT NULL AND created_by IS NOT NULL "
            "ORDER BY created_at DESC LIMIT 8")]
        for cb, a in c.execute("SELECT created_by, assignee FROM tasks WHERE assignee IS NOT NULL AND created_by IS NOT NULL"):
            out["links"][(cb, a)] = out["links"].get((cb, a), 0) + 1
    except sqlite3.Error:
        pass
    finally:
        c.close()
    return out


def gateway():
    """One gateway serves the whole install; report it once on the fleet."""
    st = {}
    try:
        st = json.loads(_read(HERMES / "gateway_state.json") or "{}")
    except ValueError:
        pass
    pid = None
    try:
        # gateway.pid is JSON, not a bare number: int() of it reads as down for ever.
        raw = _read(HERMES / "gateway.pid").strip()
        pid = json.loads(raw).get("pid") if raw.startswith("{") else int(raw)
    except (ValueError, AttributeError):
        pass
    try:
        running = _pid_alive(int(pid))
    except (TypeError, ValueError):
        running = False
    return {"running": running, "pid": pid, "state": st.get("gateway_state"),
            "platforms": {k: v.get("state") for k, v in (st.get("platforms") or {}).items()}}


def _pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _avatar(code):
    try:
        import avatars
        return avatars.for_roster(code)
    except ImportError:
        return {"avatar": None, "portrait": None}


def _missions_total():
    try:
        r = store.one("SELECT COUNT(*) AS n FROM missions")
        return r["n"] if r else 0
    except Exception:
        return 0


def _tz(now):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(store.settings()["timezone"])
    except Exception:
        from datetime import timezone
        return timezone.utc


# -- the roster ---------------------------------------------------------------
def _build():
    now = time.time()
    board = _board(now)
    agents, raw = [], []
    for profile in seats():
        home = _home(profile)
        name_in_soul = soul_name(profile)
        unreadable = not os.access(home, os.R_OK) or not (home / "SOUL.md").exists() and not (home / "config.yaml").exists()
        raw.append((profile, name_in_soul, unreadable))

    # Two agents never share a name: --clone copies profile.yaml, description
    # and all, so a collision falls back to the folder name for the later one.
    seen, display = set(), {}
    for profile, nm, _ in raw:
        title = _title(nm) if nm else _title("default" if profile == "default" else profile)
        if title.lower() in seen:
            title = _title(profile)
        seen.add(title.lower())
        display[profile] = title

    codes = {}
    for profile, nm, _ in raw:
        # The default profile on a factory SOUL is not frozen: it becomes the
        # orchestrator once named, and its code should follow that name.
        freeze = not (profile == "default" and not nm)
        codes[profile] = code_for(profile, display[profile], freeze=freeze)

    handoff_codes = {p: codes[p] for p in codes}
    for profile, nm, unreadable in raw:
        short = display[profile]
        code = codes[profile]
        st = None
        status = "ready"
        try:
            if unreadable:
                raise OSError("profile files cannot be read")
            st = _seat_stats(profile, now)
            la = st["last_active"] if st else None
            if profile in board["running"] or (la and now - la < 90):
                status = "working"
            elif la and now - la < DAY:
                status = "active"
        except (OSError, sqlite3.Error):
            status = "unreachable"
            st = None
        stats = {"last_active": None, "avg_response_s": None, "sessions_24h": 0, "sessions_total": 0,
                 "messages_7d": 0, "tokens_24h": 0, "hourly_24h": {"you": [0] * 24, "agent": [0] * 24}}
        if st:
            stats.update({k: v for k, v in st.items() if not k.startswith("_")})
        av = _avatar(code)
        rec = {
            "code": code, "short": short, "name": short + " Agent", "role": _role(profile, nm or short),
            "profile": profile, "model": _model(profile), "status": status,
            "status_label": STATUS_LABELS[status], "present": status != "unreachable",
            "aliases": [code, short], "building": short + " HQ",
            "avatar": av.get("avatar"), "portrait": av.get("portrait"),
            "last_active": stats["last_active"], "avg_response_s": stats["avg_response_s"],
            "stats": stats,
        }
        agents.append((rec, st))

    recs = [a for a, _ in agents]
    by_profile = {r["profile"]: r["code"] for r in recs}
    # Cards the dashboard creates are signed "nexora" on behalf of the orchestrator.
    by_profile["nexora"] = by_profile.get("default", "nexora")
    tzinfo = _tz(now)

    hourly = {"you": [0] * 24, "agent": [0] * 24, "failed": [0] * 24}
    heat = [[0] * 24 for _ in range(7)]
    recent, turns24, msgs7, month_tok, month_h, s24, stotal = [], 0, 0, 0, 0.0, 0, 0
    for rec, st in agents:
        for k in ("you", "agent"):
            for i, v in enumerate(rec["stats"]["hourly_24h"][k]):
                hourly[k][i] += v
        s24 += rec["stats"]["sessions_24h"]
        stotal += rec["stats"]["sessions_total"]
        msgs7 += rec["stats"]["messages_7d"]
        if st:
            turns24 += st["_turns24"]
            month_tok += st["_month_tokens"]
            month_h += st["_month_hours"]
            for title, source, started, count in st["_recent"]:
                src = source or ""
                if (title or "").startswith("nexora-") or src == "nexora":
                    src = "nexora-mission" if "-mission" in (title or "") else "nexora"
                recent.append({"code": rec["code"], "name": rec["name"], "source": src,
                               "started_at": started, "messages": count})
            for ts in st["_heat"]:
                d = datetime.fromtimestamp(ts, tzinfo)
                heat[d.weekday()][d.hour] += 1
    recent.sort(key=lambda r: r["started_at"] or 0, reverse=True)

    avgs = [r["avg_response_s"] for r in recs if r["avg_response_s"] is not None]
    fleet = {
        "seats": len(recs),
        "working_now": sum(1 for r in recs if r["status"] == "working"),
        "active_today": sum(1 for r in recs if r["status"] in ("working", "active")),
        "avg_response_s": round(sum(avgs) / len(avgs), 1) if avgs else None,
        "turns_24h": {"total": turns24, "failed": 0}, "failed_24h": 0,
        "missions_total": _missions_total(),
        "handoffs_recent": [{"from": by_profile.get(h["created_by"], h["created_by"]),
                             "to": by_profile.get(h["assignee"], h["assignee"]), "title": h["title"]}
                            for h in board["handoffs"]],
        "recent": recent[:12], "messages_7d": msgs7, "hours_month": round(month_h, 1),
        "tokens_month": month_tok, "sessions_24h": s24, "sessions_total": stotal,
        "hourly_24h": hourly, "heat": heat, "heat_tz": str(tzinfo),
        "links": [{"from": by_profile.get(a, a), "to": by_profile.get(b, b), "count": n}
                  for (a, b), n in sorted(board["links"].items(), key=lambda kv: -kv[1])],
        "gateway": gateway(),
    }
    return {"generated_at": now, "agents": recs, "fleet": fleet}


def roster(force=False):
    """Cached for 2 seconds so a dashboard polling every 5 does not re-read
    every database each time."""
    with _cache_lock:
        c = _cache()
        if not force and c["val"] is not None and time.time() - c["at"] < 2:
            return c["val"]
    val = _build()
    with _cache_lock:
        c = _cache()
        c["val"], c["at"] = val, time.time()
    return val


def by_code(code, force=False):
    for a in roster(force)["agents"]:
        if a["code"] == code:
            return a
    return None


if __name__ == "__main__":
    print(json.dumps(roster(), indent=1, default=str))
