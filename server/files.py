"""Their files: the handful of files a person is meant to edit, behind a gate.

Hermes' home is read only to us except for exactly these (prompt 8, exception two),
and every save takes a backup first.
"""
import os
import re
import time
from pathlib import Path

import roster
import store

BACKUPS = store.DATA / "file-backups"
EDITABLE = ("SOUL.md", "config.yaml", "memories/USER.md", "memories/MEMORY.md")
CODE_RE = re.compile(r"^[A-Za-z0-9]{2,4}$")
SKILL_RE = re.compile(r"^skills/([^/]+)/([^/]+)/SKILL\.md$")

GROUPS = (
    ("soul", "Who it is", "The identity and standing rules this agent starts every session with."),
    ("memory", "What it knows", "What it remembers about you and its work."),
    ("config", "How it runs", "Model, provider and behaviour settings."),
    ("skills", "Skills you added", "Skills not in the shipped manifest. Stock skills are left out."),
)
KIND = {"SOUL.md": "soul", "config.yaml": "config", "memories/USER.md": "memory", "memories/MEMORY.md": "memory"}
NOTES = {"SOUL.md": "Its identity. A change starts a new session on the next turn.",
         "config.yaml": "Settings. A broken file stops the agent loading, so it is checked before saving.",
         "memories/USER.md": "What it knows about you.", "memories/MEMORY.md": "Its own working notes."}


class FileError(ValueError):
    """A refused read or write; the message says why."""


class Conflict(FileError):
    pass


def _manifest(home):
    names = set()
    for line in roster._read(home / "skills" / ".bundled_manifest").splitlines():
        if ":" in line:
            names.add(line.split(":", 1)[0].strip())
    return names


def custom_skills(home):
    """Compare directory names at depth two against the manifest. What does not
    match is PROBABLY the operator's, not certainly: a skill can ship with no
    manifest line, so the UI says 'not in the manifest'. Returns (custom, stock_count)."""
    man = _manifest(home)
    custom, stock = [], 0
    root = home / "skills"
    try:
        cats = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return [], 0
    for cat in cats:
        try:
            for sk in sorted(p for p in cat.iterdir() if p.is_dir() and not p.name.startswith(".")):
                if sk.name in man:
                    stock += 1
                elif (sk / "SKILL.md").is_file():
                    custom.append("skills/%s/%s/SKILL.md" % (cat.name, sk.name))
        except OSError:
            continue
    return custom, stock


def _allowed(home, rel):
    if rel in EDITABLE:
        return True
    return bool(SKILL_RE.match(rel)) and rel in custom_skills(home)[0]


def _resolve(profile, rel):
    """Reject '..' before resolving, then confirm the result is inside the
    profile's folder and on the allowed list."""
    if not isinstance(rel, str) or ".." in rel.split("/") or rel.startswith("/") or "\x00" in rel:
        raise FileError("That path is not allowed")
    home = roster._home(profile)
    if not _allowed(home, rel):
        raise FileError("That file is not on the editable list")
    p = (home / rel).resolve()
    if home.resolve() not in p.parents:
        raise FileError("That path is outside the agent's folder")
    return home, p


def _sensitive(rel):
    return rel in ("config.yaml", "memories/USER.md", "memories/MEMORY.md")


def _info(profile, rel):
    home = roster._home(profile)
    p = home / rel
    try:
        st = p.stat()
    except OSError:
        return None
    return {"name": rel.rsplit("/", 1)[-1] if not SKILL_RE.match(rel) else rel.split("/")[2], "path": rel,
            "size": st.st_size, "mtime": st.st_mtime, "kind": KIND.get(rel, "skill"),
            "note": NOTES.get(rel, "A skill not in the shipped manifest."), "sensitive": _sensitive(rel)}


def validate_yaml(text):
    """Hermes would not load a file that is empty, tab indented, key-less or has an
    unclosed quote, so those are refused here instead of discovered on the next turn."""
    if not text.strip():
        raise FileError("config.yaml cannot be empty")
    if re.search(r"^\t", text, re.M) or re.search(r"^ *\t", text, re.M):
        raise FileError("config.yaml cannot be indented with tabs")
    if not re.search(r"^\s*[A-Za-z_][\w.-]*\s*:", text, re.M):
        raise FileError("config.yaml has no key: line")
    for n, line in enumerate(text.splitlines(), 1):
        m = re.match(r"^\s*(?:-\s+)?[\w.-]+\s*:\s+([\"'])(.*)$", line)
        if m:
            q, rest = m.group(1), m.group(2)
            body = re.sub(r"\\.", "", rest) if q == '"' else rest.replace("''", "")
            if q not in body:
                raise FileError("config.yaml line %d has an unclosed quote" % n)


def backup(profile, rel, p):
    if not p.exists():
        return None
    base = "%s.%s" % (rel, time.strftime("%Y%m%d-%H%M%S"))
    dest, n = BACKUPS / profile / base, 2
    while dest.exists():  # two saves in one second must not overwrite the first copy
        dest = BACKUPS / profile / ("%s-%d" % (base, n))
        n += 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(p.read_bytes())
    return dest


def save(profile, rel, text, expect_mtime=None):
    """The backed up write every module uses for the editable files."""
    home, p = _resolve(profile, rel)
    if not isinstance(text, str):
        raise FileError("text is required")
    if rel.endswith(".yaml"):
        validate_yaml(text)
    if expect_mtime is not None and p.exists() and abs(p.stat().st_mtime - float(expect_mtime)) > 0.01:
        # Losing someone else's edit silently is unforgivable.
        raise Conflict("This file changed on disk since you opened it. Reload it and apply your edit again.")
    backup(profile, rel, p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".nexora-tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, p.stat().st_mode & 0o777 if p.exists() else 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    soul = home / "SOUL.md"
    if rel != "SOUL.md" and soul.exists():
        os.utime(soul)  # touching SOUL.md makes the next turn start a new session
    return p


def set_model(profile, model):
    """Rewrite model.default in place, keeping everything else byte for byte."""
    rel = "config.yaml"
    _, p = _resolve(profile, rel)
    lines = roster._read(p).splitlines(keepends=True)
    in_model = False
    for i, line in enumerate(lines):
        if re.match(r"^model\s*:\s*$", line):
            in_model = True
            continue
        if in_model:
            if line.strip() and not line[0].isspace() and not line.startswith("#"):
                break
            m = re.match(r"^(\s+)(default|model)(\s*:\s*).*$", line.rstrip("\n"))
            if m:
                lines[i] = '%s%s%s"%s"\n' % (m.group(1), m.group(2), m.group(3), model.replace('"', ""))
                save(profile, rel, "".join(lines))
                return
    raise FileError("No model.default line was found in config.yaml")


def tree():
    agents = []
    for a in roster.roster()["agents"]:
        home = roster._home(a["profile"])
        custom, stock = custom_skills(home)
        groups = []
        for gid, label, note in GROUPS:
            if gid == "skills":
                rels = custom
                gnote = note + (" %d shipped skills are left out." % stock if stock else "")
            else:
                rels = [r for r, k in KIND.items() if k == gid]
                gnote = note
            files = [i for i in (_info(a["profile"], r) for r in rels) if i]
            if files or gid != "skills":
                groups.append({"id": gid, "label": label, "note": gnote, "files": files})
        count = sum(len(g["files"]) for g in groups)
        agents.append({"code": a["code"], "short": a["short"], "name": a["name"], "role": a["role"],
                       "profile": a["profile"], "home": str(home), "count": count,
                       "custom": len(custom), "groups": groups})
    n = 0
    if BACKUPS.exists():
        n = sum(1 for p in BACKUPS.rglob("*") if p.is_file())
    return {"agents": agents, "backups_total": n, "backups_dir": str(BACKUPS)}


def register(route, ApiError):
    def profile_of(code):
        if not isinstance(code, str) or not CODE_RE.match(code):
            raise ApiError(400, "agent must be an agent code")
        a = roster.by_code(code)
        if not a:
            raise ApiError(404, "No such agent")
        return a["profile"]

    @route("GET", "/api/files/tree")
    def files_tree(req, query, body):
        return tree()

    @route("GET", "/api/files/read")
    def files_read(req, query, body):
        profile = profile_of(query.get("agent"))
        rel = query.get("path", "")
        try:
            _, p = _resolve(profile, rel)
        except FileError as e:
            raise ApiError(400, str(e))
        if not p.is_file():
            raise ApiError(404, "That file does not exist yet")
        info = _info(profile, rel)
        return {"text": p.read_text(encoding="utf-8", errors="replace"), "mtime": info["mtime"],
                "kind": info["kind"], "sensitive": info["sensitive"], "path": rel, "size": info["size"]}

    @route("POST", "/api/files/write")
    def files_write(req, query, body):
        profile = profile_of(body.get("agent"))
        try:
            p = save(profile, body.get("path", ""), body.get("text"), body.get("mtime"))
        except Conflict as e:
            raise ApiError(409, str(e))
        except FileError as e:
            raise ApiError(400, str(e))
        store.audit("operator", "files.write", {"agent": body["agent"], "path": body["path"]})
        roster.invalidate()
        return {"mtime": p.stat().st_mtime, "path": body["path"]}

    @route("GET", "/api/files/backups")
    def files_backups(req, query, body):
        profile = profile_of(query.get("agent"))
        rel = query.get("path", "")
        try:
            _resolve(profile, rel)
        except FileError as e:
            raise ApiError(400, str(e))
        d = (BACKUPS / profile / rel).parent
        out = []
        if d.exists():
            base = rel.rsplit("/", 1)[-1] + "."
            for p in sorted(d.iterdir(), reverse=True):
                if p.name.startswith(base) and p.is_file():
                    out.append({"name": p.name, "path": str(p), "size": p.stat().st_size, "mtime": p.stat().st_mtime})
        return {"backups": out}
