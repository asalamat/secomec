"""docs.py — the library: what the crew has written, and the write side.

A document is a file, not a row: markdown under our own data dir, one folder
per agent code, with a small front-matter block up top (title, agent, mission,
status, created, updated). The file is the truth; the store only ever holds
the audit rows for what we saved or deleted. The front matter is parsed
leniently on purpose — a file somebody edited by hand is still a document, so
a missing or half-written key is simply absent, never an error.
"""

import os
import re
import time
from pathlib import Path

import roster
import store

DOCS_DIR = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data")) / "docs"
DELETED_DIR = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data")) / "docs-deleted"

# The front-matter order we write, and the keys we recognise when we read.
_FM_ORDER = ["title", "agent", "mission", "status", "created", "updated"]


def _operator_code():
    # "No agent means the owner wrote it: file it as YOU." YOU is the default
    # seat, whatever two letters it has — never a name the build hardcodes.
    try:
        for a in roster.roster().get("agents", []):
            if a.get("profile") == "default":
                return a["code"]
    except Exception:
        pass
    return "HE"


def _slug(title):
    base = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return base[:60] or "untitled"


def _parse_front(text):
    """Split a document into (front-matter dict, body). Tolerates an absent or
    partial block — the body alone still parses, with an empty front."""
    if text.startswith("<!--"):
        end = text.find("-->")
        if end != -1:
            block = text[4:end]
            body = text[end + 3:].lstrip("\r\n")
            fm = {}
            for line in block.splitlines():
                key, sep, val = line.strip().partition(":")
                if sep:
                    fm.setdefault(key.strip().lower(), val.strip())
            return fm, body
    return {}, text


def _render(fm, body):
    lines = ["<!--"]
    for key in _FM_ORDER:
        if fm.get(key) not in (None, ""):
            lines.append("%s: %s" % (key, fm[key]))
    lines.append("-->")
    return "\n".join(lines) + "\n" + body


def _rel(path):
    return Path(path).resolve().relative_to(DOCS_DIR.resolve()).as_posix()


def _safe_id(doc_id, ApiError):
    # The id is the path relative to the docs folder. Resolve and confirm it is
    # inside that folder before anything opens it, so a ".." id cannot escape.
    if not isinstance(doc_id, str) or not doc_id.strip():
        raise ApiError(400, "id is required")
    if ".." in doc_id.replace("\\", "/").split("/"):
        raise ApiError(400, "bad id")
    root = DOCS_DIR.resolve()
    path = (DOCS_DIR / doc_id.strip()).resolve()
    if root not in path.parents:
        raise ApiError(400, "unknown document")
    return path


def _excerpt(body, ApiError=None):
    # First ~1400 bytes of the body, cut on a character boundary.
    raw = body.encode("utf-8")[:1400]
    return raw.decode("utf-8", "replace").strip()


def _list_docs():
    out = []
    if not DOCS_DIR.exists():
        return out
    root = DOCS_DIR.resolve()
    for p in DOCS_DIR.rglob("*.md"):
        try:
            if not p.is_file():
                continue
            st = p.stat()
            text = p.read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        fm, body = _parse_front(text)
        out.append({
            "id": p.resolve().relative_to(root).as_posix(),
            "title": fm.get("title") or p.stem,
            "agent": fm.get("agent"),
            "mission": fm.get("mission"),
            "status": fm.get("status"),
            "created": fm.get("created"),
            "updated": fm.get("updated"),
            "mtime": st.st_mtime,
            "size": st.st_size,
            "words": len(body.split()),
            "excerpt": _excerpt(body),
        })
    # newest first: the mtime is the reliable recency signal, id breaks ties
    out.sort(key=lambda d: (d["mtime"], d["id"]), reverse=True)
    return out


def file_result(mission_id, title, text, status):
    """The write side a mission uses: one document per mission, rewritten on a
    revision, never duplicated. The mission id in the front matter is the key.
    Returns the relative id. Not a route — a route must not be able to fabricate
    a mission's own report under a made-up id."""
    existing = None
    if DOCS_DIR.exists():
        for p in DOCS_DIR.rglob("*.md"):
            try:
                fm, _ = _parse_front(p.read_bytes().decode("utf-8", "replace"))
            except OSError:
                continue
            if fm.get("mission") == mission_id:
                existing = p
                break
    if existing is not None:
        old_fm, _ = _parse_front(existing.read_bytes().decode("utf-8", "replace"))
        created = old_fm.get("created") or time.strftime("%Y-%m-%d")
        target = existing
    else:
        created = time.strftime("%Y-%m-%d")
        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        target = DOCS_DIR / _operator_code() / (time.strftime("%Y-%m-%d") + "_" + _slug(title) + ".md")
    fm = {
        "title": title,
        "agent": _operator_code(),
        "mission": mission_id,
        "status": status,
        "created": created,
        "updated": time.strftime("%Y-%m-%d"),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_render(fm, text), encoding="utf-8")
    store.audit("docs", "mission_result", {"id": _rel(target), "mission": mission_id, "status": status})
    return _rel(target)


def register(route, ApiError):

    @route("GET", "/api/docs")
    def list_(req, query, body):
        return {"docs": _list_docs()}

    @route("GET", "/api/docs/read")
    def read(req, query, body):
        path = _safe_id(query.get("id"), ApiError)
        if not path.is_file():
            raise ApiError(404, "no such document")
        text = path.read_bytes().decode("utf-8", "replace")
        fm, doc_body = _parse_front(text)
        return {
            "id": _rel(path),
            "front": fm,
            "text": doc_body,
            "mtime": path.stat().st_mtime,
        }

    @route("GET", "/api/docs/download")
    def download(req, query, body):
        from server import Raw  # lazy: server is mid-import when we load
        path = _safe_id(query.get("id"), ApiError)
        if not path.is_file():
            raise ApiError(404, "no such document")
        blob = path.read_bytes()
        # the on-disk name already carries the date + slug
        return Raw(blob, "text/markdown; charset=utf-8",
                   {"Content-Disposition": 'attachment; filename="%s"' % path.name})

    @route("POST", "/api/docs/save")
    def save(req, query, body):
        if body is None:
            raise ApiError(400, "body must be a JSON object")
        title = body.get("title")
        text = body.get("text")
        if not isinstance(title, str) or not title.strip():
            raise ApiError(400, "title is required")
        if not isinstance(text, str):
            raise ApiError(400, "text is required")
        title = title.strip()

        existing_fm, target = {}, None
        if body.get("id"):
            target = _safe_id(body["id"], ApiError)
            if target.is_file():
                existing_fm, _ = _parse_front(target.read_bytes().decode("utf-8", "replace"))
            else:
                target = None

        agent = body.get("agent") or existing_fm.get("agent") or _operator_code()
        # a manual save with no status is "Saved"; an edit keeps the one it had
        status = body.get("status") or existing_fm.get("status") or "Saved"
        created = existing_fm.get("created") or time.strftime("%Y-%m-%d")

        if target is None:
            DOCS_DIR.mkdir(parents=True, exist_ok=True)
            target = DOCS_DIR / agent / (time.strftime("%Y-%m-%d") + "_" + _slug(title) + ".md")
        fm = {
            "title": title,
            "agent": agent,
            "mission": existing_fm.get("mission"),
            "status": status,
            "created": created,          # never rewritten, only set once
            "updated": time.strftime("%Y-%m-%d"),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_render(fm, text), encoding="utf-8")
        store.audit("docs", "save",
                    {"id": _rel(target), "agent": agent, "title": title, "status": status})
        return {"id": _rel(target), "agent": agent, "title": title, "status": status}

    @route("POST", "/api/docs/delete")
    def delete(req, query, body):
        if body is None:
            raise ApiError(400, "body must be a JSON object")
        path = _safe_id(body.get("id"), ApiError)
        if not path.is_file():
            raise ApiError(404, "no such document")
        blob = path.read_bytes()
        DELETED_DIR.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        dest = DELETED_DIR / ("%s_%s.%s" % (path.parent.name, path.name, ts))
        n = 0
        while dest.exists():  # two deletes in one second must not clobber
            n += 1
            dest = DELETED_DIR / ("%s_%s.%s-%d" % (path.parent.name, path.name, ts, n))
        dest.write_bytes(blob)
        path.unlink()
        store.audit("docs", "delete", {"id": _rel(path), "copy": str(dest)})
        return {"id": _rel(path), "copy": str(dest)}

    @route("POST", "/api/docs/from-chat")
    def from_chat(req, query, body):
        if body is None:
            raise ApiError(400, "body must be a JSON object")
        agent = body.get("agent")
        text = body.get("text")
        if not isinstance(agent, str) or not agent.strip():
            raise ApiError(400, "agent is required")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "text is required")
        agent = agent.strip()
        first = text.strip().splitlines()[0][:80] if text.strip().splitlines() else "From chat"
        title = (body.get("title") or "").strip() or first
        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        target = DOCS_DIR / agent / (time.strftime("%Y-%m-%d") + "_" + _slug(title) + ".md")
        now = time.strftime("%Y-%m-%d")
        fm = {"title": title, "agent": agent, "status": "From chat",
              "created": now, "updated": now}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_render(fm, text), encoding="utf-8")
        store.audit("docs", "from_chat", {"id": _rel(target), "agent": agent, "title": title})
        return {"id": _rel(target), "agent": agent, "title": title, "status": "From chat"}
