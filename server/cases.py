"""Case files: one folder per matter in the notes folder (Matters/<matter>/), read and edited from the dashboard.

CASE.md is the summary the crew reads first; the other notes, interviews and drafts sit beside it. Evidence is
not edited here (it has its own page, fingerprinted and read-only) but is listed so the case reads as a whole.
Editing keeps the previous text in Matters/<matter>/.history/ so nothing is lost.
"""
import json
import os
import re
import sqlite3
import time

import company
import roster
import store

MATTERS = company.LazyPath("vault") / "NEXORA" / "Matters"
MATTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")
TEXT_EXT = {".md", ".txt"}
MAX_TEXT = 512 * 1024
MAX_FILES = 200

TEMPLATE = """# Case: {title} (Matter: {matter})

## Client Information
- **Name:** {client}
- **Email:**
- **Phone:**

## Matter Information
- **Case Number:**
- **Court File Number:**
- **Charge / Claim:**
- **Date of Incident:**

## Key Facts
-

## Evidence Status
-

## Current Status
-

## Important Notes
-
"""


def _dir(matter, ApiError, must_exist=True):
    if not isinstance(matter, str) or not MATTER_RE.match(matter.strip()):
        raise ApiError(400, "matter must be 2-40 letters, digits, - or _")
    d = MATTERS / matter.strip()
    if must_exist and not d.is_dir():
        raise ApiError(404, "No case file for " + matter)
    return d


def _file(d, rel, ApiError):
    """A text file inside the matter folder, as a path; never outside it, never in a dot folder."""
    rel = str(rel or "").strip().strip("/")
    parts = rel.split("/")
    if not rel or len(parts) > 4 or any(not p or p.startswith(".") or not re.match(r"^[A-Za-z0-9._ -]+$", p) for p in parts):
        raise ApiError(400, "That file name cannot be used (letters, digits, space . _ - only)")
    if os.path.splitext(parts[-1])[1].lower() not in TEXT_EXT:
        raise ApiError(400, "Only .md and .txt files can be edited here")
    return d.joinpath(*parts)


def _files(d):
    out = []
    for root, dirs, names in os.walk(d):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for n in sorted(names):
            if n.startswith("."):
                continue
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append({"path": os.path.relpath(p, d).replace(os.sep, "/"), "size": st.st_size, "mtime": st.st_mtime,
                        "text": os.path.splitext(n)[1].lower() in TEXT_EXT})
            if len(out) >= MAX_FILES:
                return out
    out.sort(key=lambda f: (f["path"] != "CASE.md", f["path"]))
    return out


def _writes(raw, root):
    """Paths under root that one assistant message's tool calls write to (write_file, patch, shell redirects, cp, mv, tee)."""
    try:
        calls = json.loads(raw)
    except ValueError:
        return []
    out = []
    pat = re.compile(r"""(?:>>?|\btee(?:\s+-a)?|\bcp\s+\S+|\bmv\s+\S+)\s*['"]?(%s/[^\s'";|&<>]+)""" % re.escape(root))
    for c in calls if isinstance(calls, list) else []:
        f = c.get("function") or {}
        try:
            a = json.loads(f.get("arguments") or "{}")
        except ValueError:
            continue
        if not isinstance(a, dict):
            continue
        if f.get("name") in ("write_file", "patch") and isinstance(a.get("path"), str) and a["path"].startswith(root + "/"):
            out.append(a["path"])
        elif f.get("name") == "terminal" and isinstance(a.get("command"), str):
            cmd = a["command"]
            out += pat.findall(cmd)
            cd = re.search(r"\bcd\s+['\"]?(%s(?:/[^\s'\";|&<>]+)?)['\"]?\s*(?:&&|;)" % re.escape(root), cmd)
            if cd:  # a relative target after cd into the case folder
                for t in re.findall(r"(?:>>?|\btee(?:\s+-a)?)\s*['\"]?([^\s'\";|&<>$/][^\s'\";|&<>$]*)", cmd):
                    out.append(cd.group(1) + "/" + t)
    return [p[len(root) + 1:] for p in out]


_AUTH = {"at": 0, "v": {}}


def _authors_all():
    """{"<matter>/<path>": {"created_by", "created_at", "last_by", "last_at", "editors"}} for every case, from what each agent's
    own session record says it wrote into a case folder plus the dashboard's own saves. One pass over the agents, cached briefly."""
    if time.time() - _AUTH["at"] < 15:
        return _AUTH["v"]
    root = str(MATTERS)
    marks = []  # (time, who, "<matter>/<path>")
    try:
        agents = roster.roster()["agents"]
    except Exception:
        agents = []
    for a in agents:
        db = roster._home(a["profile"]) / "state.db"
        if not db.exists():
            continue
        try:
            c = roster._ro(db)
            try:
                rows = c.execute("SELECT tool_calls, timestamp FROM messages WHERE role='assistant' AND tool_calls LIKE '%Matters/%' ORDER BY timestamp").fetchall()
            finally:
                c.close()
        except sqlite3.Error:
            continue
        for raw, ts in rows:
            marks += [(ts, a["short"], p) for p in _writes(raw, root)]
    try:
        for r in store.query("SELECT at, action, detail FROM audit WHERE action IN ('case.save','case.create') ORDER BY at"):
            try:
                d = json.loads(r["detail"] or "{}")
            except ValueError:
                continue
            if d.get("matter"):
                marks.append((r["at"], "You (dashboard)", d["matter"] + "/" + (d.get("path") or "CASE.md")))
    except Exception:
        pass
    out = {}
    for ts, who, path in sorted(marks):
        e = out.setdefault(path, {"created_by": who, "created_at": ts, "editors": []})
        e["last_by"], e["last_at"] = who, ts
        if who not in e["editors"]:
            e["editors"].append(who)
    _AUTH["at"], _AUTH["v"] = time.time(), out
    return out


def _authors(matter):
    pre = matter + "/"
    return {k[len(pre):]: v for k, v in _authors_all().items() if k.startswith(pre)}


NOTES = company.LazyPath("vault") / "NEXORA"
_SKIP_TOP = {"Evidence"}  # read-only with its own page and custody log


def _everything():
    """Every file the firm keeps under NEXORA/ (evidence aside), as dicts: scope is the case reference, 'Missions' or 'Firm'."""
    who = _authors_all()
    out = []
    for root, dirs, names in os.walk(NOTES):
        rel_root = os.path.relpath(root, NOTES)
        dirs[:] = [x for x in dirs if not x.startswith(".") and not (rel_root == "." and x in _SKIP_TOP)]
        for n in names:
            if n.startswith("."):
                continue
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rel = os.path.relpath(p, NOTES).replace(os.sep, "/")
            parts = rel.split("/")
            if parts[0] == "Matters" and len(parts) > 2:
                scope, path = parts[1], "/".join(parts[2:])
            elif parts[0] == "Missions":
                scope, path = "Missions", "/".join(parts[1:])
            else:
                scope, path = "Firm", rel
            e = {"scope": scope, "path": path, "rel": rel, "size": st.st_size, "mtime": st.st_mtime,
                 "text": os.path.splitext(n)[1].lower() in TEXT_EXT, "case": scope not in ("Missions", "Firm")}
            e.update(who.get(scope + "/" + path, {}) if e["case"] else {})
            out.append(e)
            if len(out) >= 20000:
                return out
    return out


def _title(d):
    try:
        for line in (d / "CASE.md").read_text(encoding="utf-8", errors="replace").splitlines()[:12]:
            if line.startswith("# "):
                return line[2:].strip()
    except OSError:
        pass
    return ""


def _evidence(matter):
    try:
        return store.query("SELECT ref,name,description,source,received_at,status FROM evidence_items WHERE matter=? ORDER BY id", (matter,))
    except Exception:
        return []  # evidence not set up for this company yet


def _missions(matter):
    try:
        like = "%" + matter.replace("%", "") + "%"
        return store.query("SELECT id,name,status FROM missions WHERE name LIKE ? OR objective LIKE ? ORDER BY num DESC LIMIT 20", (like, like))
    except Exception:
        return []


def register(route, ApiError):
    @route("GET", "/api/cases")
    def listing(req, query, body):
        names = set()
        try:
            names = {p.name for p in MATTERS.iterdir() if p.is_dir() and not p.name.startswith(".") and MATTER_RE.match(p.name)}
        except OSError:
            pass
        try:
            names |= {r["matter"] for r in store.query("SELECT DISTINCT matter FROM evidence_items")}
        except Exception:
            pass
        out = []
        for m in sorted(names, key=str.lower):
            d = MATTERS / m
            fs = _files(d) if d.is_dir() else []
            out.append({"matter": m, "title": _title(d) if d.is_dir() else "", "files": len(fs), "has_case": (d / "CASE.md").is_file(),
                        "updated": max([f["mtime"] for f in fs], default=0), "evidence": len(_evidence(m))})
        return {"folder": str(MATTERS), "cases": out}

    @route("GET", "/api/cases/get")
    def get(req, query, body):
        matter = (query.get("matter") or "").strip()
        d = _dir(matter, ApiError, must_exist=False)
        files = _files(d) if d.is_dir() else []
        who = _authors(matter) if d.is_dir() else {}
        for f in files:
            f.update(who.get(f["path"], {}))
        return {"matter": matter, "folder": str(d), "files": files, "evidence": _evidence(matter), "missions": _missions(matter)}

    @route("GET", "/api/cases/file")
    def read(req, query, body):
        d = _dir((query.get("matter") or "").strip(), ApiError)
        p = _file(d, query.get("path"), ApiError)
        if not p.is_file():
            raise ApiError(404, "No such file")
        if p.stat().st_size > MAX_TEXT:
            raise ApiError(413, "That file is too large to edit here")
        return {"path": str(query.get("path")).strip("/"), "text": p.read_text(encoding="utf-8", errors="replace"), "mtime": p.stat().st_mtime}

    @route("POST", "/api/cases/create")
    def create(req, query, body):
        matter = str(body.get("matter") or "").strip()
        d = _dir(matter, ApiError, must_exist=False)
        if d.exists():
            raise ApiError(409, matter + " already has a case file")
        title = re.sub(r"\s+", " ", str(body.get("title") or matter))[:120]
        client = re.sub(r"\s+", " ", str(body.get("client") or ""))[:120]
        d.mkdir(parents=True)
        (d / "CASE.md").write_text(TEMPLATE.format(title=title, matter=matter, client=client), encoding="utf-8")
        store.audit("operator", "case.create", {"matter": matter})
        return {"matter": matter}

    @route("POST", "/api/cases/save")
    def save(req, query, body):
        d = _dir(str(body.get("matter") or "").strip(), ApiError, must_exist=False)
        p = _file(d, body.get("path"), ApiError)
        text = body.get("text")
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TEXT:
            raise ApiError(400, "text must be a string under %d KB" % (MAX_TEXT >> 10))
        if p.exists():
            if body.get("new"):
                raise ApiError(409, "A file with that name is already there")
            if body.get("expect_mtime") and abs(p.stat().st_mtime - float(body["expect_mtime"])) > 0.001:
                raise ApiError(409, "This file was changed by someone else since you opened it. Reload it and try again")
            h = d / ".history"
            h.mkdir(exist_ok=True)
            (h / ("%s.%d" % (p.name, int(time.time())))).write_bytes(p.read_bytes())
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(".%s.tmp" % p.name)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, p)
        store.audit("operator", "case.save", {"matter": d.name, "path": str(body.get("path"))})
        return {"path": str(body.get("path")).strip("/"), "mtime": p.stat().st_mtime}

    @route("GET", "/api/cases/files")
    def files(req, query, body):
        """Every file, newest first, filtered and paged on the server so it stays quick as the firm gains clients."""
        try:
            offset = max(0, int(query.get("offset", 0)))
            limit = max(1, min(200, int(query.get("limit", 50))))
        except ValueError:
            raise ApiError(400, "offset and limit must be numbers")
        items = _everything()
        facets = {"scopes": {}, "agents": {}}
        for e in items:
            facets["scopes"][e["scope"]] = facets["scopes"].get(e["scope"], 0) + 1
            facets["agents"][e.get("created_by") or ""] = facets["agents"].get(e.get("created_by") or "", 0) + 1
        scope, agent = query.get("scope") or "", query.get("agent")
        q = (query.get("q") or "").strip().lower()
        if scope:
            items = [e for e in items if e["scope"] == scope]
        if agent is not None and agent != "all":
            items = [e for e in items if (e.get("created_by") or "") == agent]
        if q:
            def hit(e):
                if q in (e["scope"] + " " + e["path"] + " " + (e.get("created_by") or "")).lower():
                    return True
                if query.get("content") == "1" and e["text"] and e["size"] <= MAX_TEXT:
                    try:
                        return q in (NOTES / e["rel"]).read_text(encoding="utf-8", errors="replace").lower()
                    except OSError:
                        return False
                return False
            items = [e for e in items if hit(e)]
        items.sort(key=lambda e: e["mtime"], reverse=True)
        return {"total": len(items), "items": items[offset:offset + limit], "scopes": facets["scopes"], "agents": facets["agents"], "now": time.time()}

    @route("GET", "/api/cases/note")
    def note(req, query, body):
        """Read-only text of any non-evidence file under NEXORA/ (mission reports, the firm's own notes)."""
        rel = str(query.get("rel") or "").strip().strip("/")
        parts = rel.split("/")
        if not rel or any(not p or p.startswith(".") for p in parts) or parts[0] in _SKIP_TOP or os.path.splitext(parts[-1])[1].lower() not in TEXT_EXT:
            raise ApiError(400, "That file cannot be shown here")
        p = NOTES.joinpath(*parts)
        if not p.is_file() or p.stat().st_size > MAX_TEXT:
            raise ApiError(404, "No such file, or too large")
        return {"rel": rel, "text": p.read_text(encoding="utf-8", errors="replace"), "mtime": p.stat().st_mtime}

    @route("GET", "/api/cases/overview")
    def overview(req, query, body):
        """The firm at a glance for the Cockpit: cases, newest files, emails waiting for approval, work on the board."""
        import firmail
        items = _everything()
        items.sort(key=lambda e: e["mtime"], reverse=True)
        matters = {e["scope"] for e in items if e["case"]}
        try:
            matters |= {r["matter"] for r in store.query("SELECT DISTINCT matter FROM evidence_items")}
        except Exception:
            pass
        day_ago = time.time() - 86400
        board, stale = {}, 0
        try:
            k = sqlite3.connect("file:%s?mode=ro" % (roster.HERMES / "kanban.db"), uri=True, timeout=5)
            try:
                # a blocked card older than a day is history (a failed test), not live work: counted apart
                board = dict(k.execute("SELECT status, COUNT(*) FROM tasks WHERE status NOT IN ('archived','done') "
                                       "AND NOT (status='blocked' AND created_at < ?) GROUP BY status", (time.time() - 86400,)).fetchall())
                stale = k.execute("SELECT COUNT(*) FROM tasks WHERE status='blocked' AND created_at < ?", (time.time() - 86400,)).fetchone()[0]
            finally:
                k.close()
        except sqlite3.Error:
            pass
        try:
            running = store.query("SELECT id, name, status FROM missions WHERE status IN ('planning','awaiting_approval','running') ORDER BY num DESC LIMIT 5")
        except Exception:
            running = []
        return {"cases": len(matters), "files": len(items), "files_24h": sum(1 for e in items if e["mtime"] > day_ago),
                "newest": [{k: e.get(k) for k in ("scope", "path", "rel", "mtime", "created_by", "case")} for e in items[:6]],
                "drafts": firmail.pending(), "board": board, "stale_blocked": stale, "missions": running}

    @route("POST", "/api/cases/draft/approve")
    def draft_approve(req, query, body):
        import firmail
        try:
            msg = firmail.approve(body.get("id"), "operator (dashboard)", body.get("subject"), body.get("body"))
        except ValueError as e:
            raise ApiError(400, str(e))
        except Exception as e:
            raise ApiError(502, "The mail server refused it, the draft is kept: %s" % e)
        store.audit("operator", "mail.draft.approve", {"id": str(body.get("id"))})
        return {"message": msg}

    @route("POST", "/api/cases/draft/cancel")
    def draft_cancel(req, query, body):
        import firmail
        try:
            msg = firmail.cancel(body.get("id"))
        except ValueError as e:
            raise ApiError(404, str(e))
        store.audit("operator", "mail.draft.cancel", {"id": str(body.get("id"))})
        return {"message": msg}
