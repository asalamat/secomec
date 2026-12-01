"""GET /api/files/tree, GET /api/files/read, POST /api/files/write, GET /api/files/backups

A fixed, small set of editable files per profile: SOUL.md, config.yaml,
USER.md, and MEMORY.md (under memories/). Never .env, never state.db, never
caches. Skills are listed separately and compared against the bundled
manifest so the operator's own skills are distinguishable from stock.

Writes are optimistic (the mtime the reader saw must match) and always
back up the previous version to ~/nexora/data/file-backups/<profile>/ first.
After every save, SOUL.md is touched so the agent's next turn starts a new
session.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
BACKUPS_ROOT = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data")) / "file-backups"

import roster

# ---- path safety -----------------------------------------------------------

_ALLOWED = {
    "SOUL.md": "soul",
    "config.yaml": "config",
    "USER.md": "user",
    "memories/MEMORY.md": "memory",
}

_GROUP_META = {
    "soul": ("soul", "Who it is", "The agent's identity and hard rules."),
    "config": ("config", "How it runs", "Provider, model, and runtime knobs."),
    "user": ("user", "The owner", "Who the agent serves and how."),
    "memory": ("memory", "What it remembers", "Persistent notes across sessions."),
}

_KIND = {
    "SOUL.md": "md",
    "USER.md": "md",
    "memories/MEMORY.md": "md",
    "config.yaml": "yaml",
}

_SENSITIVE = {
    "config.yaml": True,
    "USER.md": True,
    "memories/MEMORY.md": True,
    "SOUL.md": False,
}

# Bound in register(); module-level helpers raise it without a closure in scope.
_ApiError = None


def _home(profile):
    return HERMES if profile == "default" else HERMES / "profiles" / profile


def _guard(agent_code, rel_path):
    """Return (profile, resolved_path) or raise ApiError. Rejects .. before resolving."""
    if ".." in rel_path:
        raise _ApiError(400, "path must not contain ..")
    if rel_path not in _ALLOWED:
        raise _ApiError(400, "path %s is not in the allowed list" % rel_path)

    seat = None
    for a in roster.roster().get("agents", []):
        if a.get("code") == agent_code:
            seat = a
            break
    if seat is None:
        raise _ApiError(404, "no such agent: %s" % agent_code)

    profile = seat.get("profile", "default")
    home = _home(profile)
    resolved = (home / rel_path).resolve()
    # confirm inside the profile's folder
    try:
        resolved.relative_to(home.resolve())
    except ValueError:
        raise _ApiError(400, "path escapes the profile folder")
    return profile, resolved


# ---- yaml sanity -----------------------------------------------------------

def _yaml_ok(text):
    if not text or not text.strip():
        return "config.yaml is empty"
    if "\t" in text:
        return "config.yaml uses tabs for indentation"
    if not re.search(r"^\s*\w[\w.-]*\s*:", text, re.MULTILINE):
        return "config.yaml has no key: line"
    for line in text.splitlines():
        if line.count("'") % 2 != 0 or line.count('"') % 2 != 0:
            return "config.yaml has an unclosed quote"
    return None


# ---- skills ----------------------------------------------------------------

def _skills(profile):
    home = _home(profile)
    skills_dir = home / "skills"
    if not skills_dir.is_dir():
        return [], 0
    manifest = set()
    mf = skills_dir / ".bundled_manifest"
    if mf.is_file():
        for line in mf.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if ":" in line:
                manifest.add(line.split(":", 1)[0].strip())
    # depth-2 dirs: skills/<category>/<skill>
    names = set()
    for cat in skills_dir.iterdir():
        if not cat.is_dir() or cat.name.startswith("."):
            continue
        for skill in cat.iterdir():
            if skill.is_dir():
                names.add(skill.name)
    custom = sorted(n for n in names if n not in manifest)
    stock_left_out = len(names) - len(custom)
    return custom, stock_left_out


# ---- backups ---------------------------------------------------------------

def _backup_dir(profile):
    d = BACKUPS_ROOT / profile
    d.mkdir(parents=True, exist_ok=True)
    return d


def _backup(profile, rel_path, resolved):
    ts = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    dest_dir = _backup_dir(profile) / os.path.dirname(rel_path)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (os.path.basename(rel_path) + "." + ts)
    shutil.copy2(str(resolved), str(dest))
    # confirm the copy is on disk before the original is touched
    if not dest.is_file():
        raise _ApiError(500, "backup copy failed to land on disk")
    return dest


def _list_backups(profile, rel_path):
    base = _backup_dir(profile) / os.path.dirname(rel_path)
    if not base.is_dir():
        return []
    prefix = os.path.basename(rel_path) + "."
    out = []
    for f in sorted(base.iterdir(), key=lambda p: p.name):
        if f.is_file() and f.name.startswith(prefix):
            out.append({
                "name": f.name,
                "size": f.stat().st_size,
                "mtime": f.stat().st_mtime,
            })
    return out


def _backups_total():
    n = 0
    if BACKUPS_ROOT.is_dir():
        for root, _dirs, files in os.walk(BACKUPS_ROOT):
            n += len(files)
    return n


# ---- tree ------------------------------------------------------------------

def _agent_tree(agent):
    code = agent.get("code")
    profile = agent.get("profile", "default")
    home = _home(profile)
    home_s = str(home)

    groups = []
    total = 0

    for rel in ("SOUL.md", "config.yaml", "USER.md", "memories/MEMORY.md"):
        kind = _KIND[rel]
        group_id = _ALLOWED[rel]
        gid, label, note = _GROUP_META[group_id]
        resolved = home / rel
        if not resolved.is_file():
            continue
        st = resolved.stat()
        total += 1
        groups.append({
            "id": gid,
            "label": label,
            "note": note,
            "files": [{
                "name": rel,
                "path": rel,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "kind": kind,
                "note": note,
                "sensitive": _SENSITIVE.get(rel, False),
            }],
        })

    # skills
    custom, stock_out = _skills(profile)
    if custom:
        total += len(custom)
        groups.append({
            "id": "skills",
            "label": "Skills",
            "note": "%d not in the bundled manifest (probably the operator's); %d stock left out." % (len(custom), stock_out),
            "files": [
                {"name": s, "path": "skills/" + s, "size": None, "mtime": None,
                 "kind": "dir", "note": "not in the manifest", "sensitive": False}
                for s in custom
            ],
        })

    return {
        "code": code,
        "short": agent.get("name", "")[:16],
        "name": agent.get("name"),
        "role": agent.get("role"),
        "profile": profile,
        "home": home_s,
        "count": total,
        "custom": len(custom),
        "groups": groups,
    }


def register(route, ApiError):
    global _ApiError
    _ApiError = ApiError

    @route("GET", "/api/files/tree")
    def tree(req, query, body):
        agents = [
            _agent_tree(a)
            for a in roster.roster().get("agents", [])
        ]
        return {
            "ok": True,
            "backups_total": _backups_total(),
            "backups_dir": str(BACKUPS_ROOT),
            "agents": agents,
        }

    @route("GET", "/api/files/read")
    def read(req, query, body):
        code = (query.get("agent") or [None])[0]
        rel = (query.get("path") or [None])[0]
        if not code or not rel:
            raise ApiError(400, "agent and path are required")
        profile, resolved = _guard(code, rel)
        if not resolved.is_file():
            raise ApiError(404, "file not found: %s" % rel)
        st = resolved.stat()
        return {
            "ok": True,
            "agent": code,
            "path": rel,
            "text": resolved.read_text(encoding="utf-8", errors="replace"),
            "mtime": st.st_mtime,
            "kind": _KIND.get(rel, ""),
            "sensitive": _SENSITIVE.get(rel, False),
        }

    @route("POST", "/api/files/write")
    def write(req, query, body):
        b = body or {}
        code = b.get("agent")
        rel = b.get("path")
        text = b.get("text")
        mtime = b.get("mtime")
        if not code or not rel or text is None:
            raise ApiError(400, "agent, path, and text are required")
        profile, resolved = _guard(code, rel)

        if not resolved.is_file():
            raise ApiError(404, "file not found: %s" % rel)

        # yaml sanity for config.yaml
        if rel == "config.yaml":
            err = _yaml_ok(text)
            if err:
                raise ApiError(400, err)

        # optimistic lock: the mtime the reader saw must match
        cur_mtime = resolved.stat().st_mtime
        if mtime is not None and abs(cur_mtime - float(mtime)) > 0.01:
            raise ApiError(409, "file changed on disk since it was read; reload and retry")

        # backup before overwriting
        backup_path = _backup(profile, rel, resolved)

        # write
        resolved.write_text(text, encoding="utf-8")

        # touch SOUL.md so the agent's next turn starts a new session
        soul = _home(profile) / "SOUL.md"
        if soul.is_file():
            os.utime(soul)

        return {
            "ok": True,
            "agent": code,
            "path": rel,
            "original": str(resolved),
            "backup": str(backup_path),
            "size": len(text.encode("utf-8")),
        }

    @route("GET", "/api/files/backups")
    def backups(req, query, body):
        code = (query.get("agent") or [None])[0]
        rel = (query.get("path") or [None])[0]
        if not code or not rel:
            raise ApiError(400, "agent and path are required")
        profile, _ = _guard(code, rel)
        items = _list_backups(profile, rel)
        return {
            "ok": True,
            "agent": code,
            "path": rel,
            "backups": items,
            "count": len(items),
        }
