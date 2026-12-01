#!/usr/bin/env python3
# NEXORA's workforce module: hire a seat, rename it, keep the crew's team
# lists in step, and let a seat go.
#
# The only thing this module creates under the HOST install is one profile
# (through the hermes CLI, never by mkdir) and its SOUL.md. Letting a seat go
# archives first, with the credentials files left out, and deletes through the
# CLI with the -y flag — a raw rmdir could leave a ghost the roster still
# counts while a running gateway holds its files open.
#
# The operator's name for the SOUL comes from our own settings, not a guess:
# the same value the greeting page shows, and never a hardcoded person's name
# that would outlive its owner.

import json
import os
import re
import subprocess
import tarfile
import time
from pathlib import Path

import chat
import models
import roster
import store

HERMES = roster.HERMES
DATA = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data"))
ARCHIVE = DATA / "archive"
LIBRARY = DATA / "role-library.json"

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{1,23}$")
RUNTIMES = ("shell", "python", "node", "hermes")
# files a seat owns but no archive may carry — the factory copies a token it
# was never asked to, and an archive is exactly the leak that proves it
HIDDEN_IN_ARCHIVE = {"auth.json", ".env", "secrets.env"}

TEAM_START = "<!-- nexora-team-start -->"
TEAM_END = "<!-- nexora-team-end -->"

SYNC_DDL = """
CREATE TABLE IF NOT EXISTS workforce_sync (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    synced_at REAL NOT NULL
)
"""
store.ensure(SYNC_DDL, "workforce")

_API = None


# --- helpers ---------------------------------------------------------------

def _hermes(args, timeout=90):
    """Run the host CLI. A non-zero exit is returned, never raised, so the
    caller decides what a refusal means; the binary path is resolved the same
    way chat does, never from PATH alone."""
    bin_ = chat._find_hermes()
    if not bin_:
        return -1, "", "hermes CLI not found on this host"
    try:
        r = subprocess.run([bin_] + args, capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except (OSError, subprocess.SubprocessError) as e:
        return -1, "", str(e)


def _profile_id(name, fallback):
    # profile folders are lowercase alphanumeric; the display name is only the
    # source of the id, so spaces and underscores fold into dashes
    pid = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    if not pid:
        pid = re.sub(r"[^a-z0-9]+", "-", (fallback or "seat").lower()).strip("-")
    return pid or "seat"


def _library():
    """The role file under data/. A missing or broken file is an empty crew,
    never an error — the page still opens."""
    try:
        raw = json.loads(LIBRARY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    roles = raw.get("roles") if isinstance(raw, dict) else raw
    if not isinstance(roles, list):
        return []
    return [r for r in roles if isinstance(r, dict) and r.get("id")]


def _team_block(others):
    lines = [TEAM_START]
    for name, code in others:
        lines.append("- %s (%s)" % (name, code))
    lines.append(TEAM_END)
    return "\n".join(lines)


def _soul_for(role, name, operator, others, extra):
    # name line and role line are written first, exactly what the roster
    # reads, so the card is live the moment the seat exists
    parts = ["You work for %s." % operator, ""]
    parts.append("Your name is %s." % name)
    role_line = (role.get("description") or name).strip().rstrip(".")
    parts.append("%s." % role_line)
    parts.append("")
    # the identity line the spec asks for, placed in the body so the roster
    # still reads the name and role from the two lines above it
    parts.append("You are the %s on %s's agent crew." % (name, operator))
    parts.append("")
    directions = (role.get("directions") or "").strip()
    if directions:
        parts.append(directions)
        parts.append("")
    else:
        parts += ["How you work:",
                  "- You take a task end to end and bring back a finished result, never a half-done handoff.",
                  "- You check your work against what was actually asked before calling it done.",
                  "- You write in the operator's voice: short, no padding, no filler.",
                  "- You never send the operator's name, files, or machine data to an outside service.",
                  ""]
    parts.append("Your team:")
    parts.append(_team_block(others))
    if extra:
        parts.append("")
        parts.append(extra.strip())
    return "\n".join(parts).rstrip() + "\n"


def _backup(path, subdir="archive"):
    """Copy one file into data/archive with a timestamp; returns the copy's
    path, or None when the source is gone."""
    try:
        src = Path(path)
        if not src.exists():
            return None
        dest = DATA / subdir
        dest.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        out = dest / ("%s-%s" % (src.stem, stamp))
        # same stem, keep extension; a collision only happens within a second,
        # so a counter keeps the copy rather than overwriting one
        n = 1
        while out.exists():
            out = dest / ("%s-%s-%d" % (src.stem, stamp, n))
            n += 1
        out.write_bytes(src.read_bytes())
        return out
    except OSError:
        return None


def _archive_seat(profile):
    """tar.gz the profile folder, excluding the credentials files, and chmod
    the result owner-only (best effort on Windows). Returns the archive path."""
    home = roster._home(profile)
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    out = ARCHIVE / ("%s-%s.tar.gz" % (profile, stamp))
    n = 1
    while out.exists():
        out = ARCHIVE / ("%s-%s-%d.tar.gz" % (profile, stamp, n))
        n += 1

    def _filter(tarinfo):
        rel = tarinfo.name.replace("\\", "/").lstrip("./")
        parts = rel.split("/")
        if parts and parts[-1] in HIDDEN_IN_ARCHIVE:
            return None  # never carry a token out with the archive
        return tarinfo

    with tarfile.open(out, "w:gz") as tar:
        tar.add(str(home), arcname=profile, filter=_filter)
    try:
        os.chmod(out, 0o600)
    except OSError:
        pass
    return out


def _card_for(profile):
    """The new seat's roster card, the same shape /api/agents returns for it,
    read straight from the roster so we never invent a second shape."""
    data = roster.roster(force=True)
    for a in data.get("agents", []):
        if a.get("profile") == profile:
            return a
    return None


def _other_seats(profile):
    data = roster.roster(force=True)
    return [(a["name"], a["code"]) for a in data.get("agents", [])
            if a.get("profile") != profile and a.get("name")]


def _set_seat_model(profile, model):
    """Point the seat's config.yaml at the model. `hermes model` is interactive
    on this install, so we use the same backed-up writer the models module
    uses; a seat with no model: block is left as-is, not an error."""
    cfg = roster._home(profile) / "config.yaml"
    if not cfg.exists():
        return
    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError:
        return
    try:
        new = models._set_model_default(text, model)
    except Exception:
        return  # no default key to rewrite — the seat keeps its own model
    if new != text:
        _backup(cfg, subdir="file-backups/%s" % profile)
        cfg.write_text(new, encoding="utf-8")


def _current_team_block(text):
    if TEAM_START in text and TEAM_END in text:
        s = text.index(TEAM_START)
        e = text.index(TEAM_END)
        return text[s:e + len(TEAM_END)]
    return None


def _sync_soul(profile, others):
    """Rewrite one SOUL's team block from the given others list. Returns True
    when the file changed. Archives first, then writes (sanctioned write)."""
    soul = roster._home(profile) / "SOUL.md"
    if not soul.exists():
        return False
    try:
        text = soul.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    desired = _team_block(others)
    if _current_team_block(text) == desired:
        return False
    _backup(soul)
    if TEAM_START in text and TEAM_END in text:
        s = text.index(TEAM_START)
        e = text.index(TEAM_END) + len(TEAM_END)
        new = text[:s] + desired + text[e:]
    else:
        new = text.rstrip() + "\n\nYour team:\n" + desired + "\n"
    soul.write_text(new, encoding="utf-8")
    return True


def _team_state():
    """in_sync per seat: whether the SOUL's team block already matches the
    live roster. The overall flag is AND over the seats that have a SOUL."""
    data = roster.roster(force=True)
    agents = [a for a in data.get("agents", []) if a.get("name")]
    rows, all_sync = [], True
    seen_soul = False
    for a in agents:
        profile = a["profile"]
        soul = roster._home(profile) / "SOUL.md"
        others = [(x["name"], x["code"]) for x in agents if x["profile"] != profile]
        desired = _team_block(others)
        synced = False
        if soul.exists():
            seen_soul = True
            try:
                synced = _current_team_block(
                    soul.read_text(encoding="utf-8", errors="replace")) == desired
            except OSError:
                synced = False
        else:
            synced = False
        if not synced:
            all_sync = False
        rows.append({"code": a["code"], "name": a["name"], "in_sync": synced})
    if not seen_soul:
        all_sync = True
    row = store.one("SELECT synced_at FROM workforce_sync WHERE id = 1")
    synced_at = row["synced_at"] if row else None
    return {"in_sync": all_sync, "synced_at": synced_at, "agents": rows}


# --- routes ----------------------------------------------------------------

def register(route, ApiError):
    global _API
    _API = ApiError
    E = ApiError

    @route("GET", "/api/workforce/library")
    def library(req, query, body):
        roles = _library()
        return {
            "roles": [{"id": r.get("id"), "name": r.get("name"),
                       "category": r.get("category", ""),
                       "description": r.get("description", "")}
                      for r in roles],
            "templates": [{"slug": r.get("id"), "role": r.get("name"),
                           "short": (r.get("name") or "").split()[:1] or [r.get("id", "")],
                           "directions": r.get("directions", "")}
                          for r in roles],
        }

    @route("POST", "/api/workforce/deploy")
    def deploy(req, query, body):
        b = body or {}
        rid = b.get("id")
        roles = {r["id"]: r for r in _library()}
        if rid not in roles:
            raise E(400, "role id is not in the library")
        role = roles[rid]
        name = (b.get("name") or role.get("name") or "").strip()
        if not NAME_RE.match(name):
            raise E(400, "name must be 2-24 letters, digits, spaces, - or _, starting with a letter")
        model = (b.get("model") or "").strip()
        runtime = b.get("runtime") or "hermes"
        if runtime not in RUNTIMES:
            raise E(400, "runtime must be one of: %s" % ", ".join(RUNTIMES))
        description = (b.get("description") or "").strip()
        extra = (b.get("extra") or "").strip()
        if extra and len(extra) > 2000:
            raise E(400, "extra is too long (max 2000 chars)")

        profile = _profile_id(name, rid)
        if profile == "default":
            raise E(409, "the default seat is off-limits")
        existing = set(roster.seats())
        if profile in existing:
            raise E(409, "a profile named '%s' already exists" % profile)

        # create the seat through the CLI — the verb is create, never install,
        # and --no-credentials keeps the factory from copying a token
        rc, out, err = _hermes(["profile", "create", profile, "--no-credentials"])
        if rc != 0:
            raise E(500, "hermes profile create failed: %s" % (err.strip() or out.strip() or "unknown error"))

        home = roster._home(profile)
        home.mkdir(parents=True, exist_ok=True)
        soul = home / "SOUL.md"
        operator = store.settings().get("operator_name") or "your operator"
        soul.write_text(_soul_for(role, name, operator, _other_seats(profile), extra),
                        encoding="utf-8")

        if model:
            _set_seat_model(profile, model)
        if description:
            rc, out, err = _hermes(["profile", "describe", profile, "--text", description])
            if rc != 0:
                # the seat is created; a failed description is noted, not fatal
                pass
        if runtime == "hermes":
            rc, out, err = _hermes(["profile", "alias", profile])

        store.audit("workforce", "deploy",
                    {"profile": profile, "name": name, "role": rid,
                     "model": model or None, "runtime": runtime})
        card = _card_for(profile)
        return {"profile": profile, "name": name, "card": card,
                "deployed": True}

    @route("POST", "/api/workforce/rename")
    def rename(req, query, body):
        b = body or {}
        code = (b.get("code") or "").strip().upper()
        new_name = (b.get("name") or "").strip()
        if not NAME_RE.match(new_name):
            raise E(400, "name must be 2-24 letters, digits, spaces, - or _, starting with a letter")
        data = roster.roster(force=True)
        target = next((a for a in data.get("agents", []) if a.get("code") == code), None)
        if not target:
            raise E(404, "no seat has the code %s" % code)
        profile = target["profile"]
        # uniqueness against every other seat's name and code
        for a in data.get("agents", []):
            if a.get("profile") == profile:
                continue
            if new_name.lower() == (a.get("name") or "").lower() or \
               code == (a.get("code") or "").upper():
                raise E(409, "a name that is already taken")

        # set the profile description first (the kanban orchestrator reads it)
        rc, out, err = _hermes(["profile", "describe", profile, "--text", new_name])
        if rc != 0:
            raise E(500, "hermes profile describe failed: %s" % (err.strip() or "unknown error"))

        # then the SOUL's name line; archive the old SOUL before the rewrite
        old_name = target["name"] or profile
        soul = roster._home(profile) / "SOUL.md"
        if soul.exists():
            _backup(soul)
            text = soul.read_text(encoding="utf-8", errors="replace")
            if re.search(r"Your name is .+", text):
                text2 = re.sub(r"Your name is .+", "Your name is %s." % new_name,
                               text, count=1)
            else:
                text2 = "Your name is %s.\n%s" % (new_name, text)
            soul.write_text(text2, encoding="utf-8")

        # team sync so every seat's list learns the new name
        changed, synced_at = _sync_all_roster(profiles=None, exclude=profile)
        store.audit("workforce", "rename",
                    {"profile": profile, "from": old_name, "to": new_name,
                     "code": code, "team_sync_changed": changed})
        card = _card_for(profile)
        return {"profile": profile, "name": new_name, "card": card,
                "team_sync": {"changed": changed, "synced_at": synced_at}}

    @route("POST", "/api/workforce/remove")
    def remove(req, query, body):
        b = body or {}
        code = (b.get("code") or "").strip().upper()
        confirm = (b.get("confirm") or "").strip()
        if not code or not confirm:
            raise E(400, "code and confirm are both required")
        data = roster.roster(force=True)
        target = next((a for a in data.get("agents", []) if a.get("code") == code), None)
        if not target:
            raise E(404, "no seat has the code %s" % code)
        profile = target["profile"]
        if profile == "default":
            raise E(409, "the default seat cannot be removed")
        # confirm must be the short or the full name, any case; a typo removes
        # nothing — this is the only guard, so it is exact
        short = (target.get("short") or "").strip()
        full = (target.get("name") or "").strip()
        if confirm.lower() not in {short.lower(), full.lower()}:
            raise E(400, "confirm must be the seat's short or full name")

        # archive first (secrets excluded) so nothing is lost, then delete via CLI
        archive = _archive_seat(profile)
        rc, out, err = _hermes(["profile", "delete", profile, "-y"])
        if rc != 0:
            raise E(500, "hermes profile delete failed: %s" % (err.strip() or out.strip() or "unknown error"))

        # a left-over .deleted folder or marker and the recorded code are
        # cleaned up, or the ghost seat lingers on the roster
        dot = HERMES / "profiles" / ".deleted"
        leftover = dot if dot.is_dir() else (HERMES / "profiles" / ".deleted")
        for cand in (HERMES / "profiles" / profile,
                     HERMES / "profiles" / ".deleted" / profile):
            if cand.exists():
                try:
                    import shutil
                    if cand.is_dir():
                        shutil.rmtree(cand, ignore_errors=True)
                    else:
                        cand.unlink()
                except OSError:
                    pass
        store.execute("DELETE FROM roster_codes WHERE profile = ?", (profile,))

        store.audit("workforce", "remove",
                    {"profile": profile, "name": full, "code": code,
                     "archive": str(archive) if archive else None})
        return {"profile": profile, "removed": True,
                "archive": str(archive) if archive else None}

    @route("GET", "/api/workforce/team")
    def team(req, query, body):
        return _team_state()

    @route("POST", "/api/workforce/team/sync")
    def team_sync(req, query, body):
        changed, synced_at = _sync_all_roster(profiles=None, exclude=None)
        store.audit("workforce", "team_sync", {"changed": changed})
        return {"changed": changed, "synced_at": synced_at}


def _sync_all_roster(profiles, exclude):
    """Rewrite the team block of every seat (or a subset) from the live
    roster. Returns (changed_count, synced_at). Reading the roster once, up
    front, keeps a sync from re-reading every SOUL per seat."""
    data = roster.roster(force=True)
    agents = [a for a in data.get("agents", []) if a.get("name")]
    now = time.time()
    changed = 0
    for a in agents:
        profile = a["profile"]
        if profiles is not None and profile not in profiles:
            continue
        if exclude is not None and profile == exclude:
            continue
        others = [(x["name"], x["code"]) for x in agents
                  if x["profile"] != profile]
        if _sync_soul(profile, others):
            changed += 1
    store.execute("INSERT OR REPLACE INTO workforce_sync (id, synced_at) VALUES (1, ?)", (now,))
    return changed, now
