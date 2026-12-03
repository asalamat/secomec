"""The library: markdown documents with a small front matter block."""
import ipaddress
import re
import shutil
import socket
import time
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime
from pathlib import Path

import store

DOCS = store.DATA / "docs"
DELETED = store.DATA / "docs-deleted"
STATUSES = ("Saved", "From chat", "In review", "Delivered")
HEAD = 1400
CODE_RE = re.compile(r"^[A-Za-z0-9]{2,4}$")
FM_KEYS = ("title", "agent", "mission", "status", "created", "updated")


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _epoch(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (ValueError, TypeError):
        return None


def parse(text):
    """Lenient: a file somebody edited by hand is still a document."""
    fm, body = {}, text
    if text.startswith("---"):
        lines = text.split("\n")
        for i in range(1, min(len(lines), 40)):
            if lines[i].strip() == "---":
                for ln in lines[1:i]:
                    m = re.match(r"^\s*([A-Za-z_]+)\s*:\s*(.*?)\s*$", ln)
                    if m:
                        fm[m.group(1).lower()] = m.group(2).strip("\"'")
                body = "\n".join(lines[i + 1:])
                break
    return fm, body


def _render(fm, body):
    head = "\n".join("%s: %s" % (k, str(fm.get(k, "")).replace("\n", " ")) for k in FM_KEYS if fm.get(k) not in (None, ""))
    return "---\n%s\n---\n\n%s\n" % (head, body.strip("\n"))


def _slug(title):
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:50]
    return s or "untitled"


def _resolve(doc_id, ApiError):
    """The id is the path relative to the docs folder; it must stay inside it."""
    if not isinstance(doc_id, str) or ".." in doc_id or not doc_id.endswith(".md"):
        raise ApiError(400, "Invalid document id")
    base = DOCS.resolve()
    p = (base / doc_id).resolve()
    if base not in p.parents:
        raise ApiError(400, "Invalid document id")
    if not p.is_file():
        raise ApiError(404, "Document not found")
    return p


def _entry(p, full=False):
    base = DOCS.resolve()
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        head = f.read(HEAD)
        size = p.stat().st_size
        rest = f.read() if size > HEAD else ""
    fm, body = parse(head + rest if full else head)
    words_text = body if (full or not rest) else parse(head + rest)[1]
    st = p.stat()
    # The excerpt is built from the head only; the rest is read purely to count
    # words, because estimating from byte size was out by a factor of two.
    exc = re.sub(r"\s+", " ", re.sub(r"[#*_`>]+", "", body)).strip()[:240]
    e = {"id": str(p.resolve().relative_to(base)), "title": fm.get("title") or p.stem,
         "agent": fm.get("agent") or p.parent.name, "mission": fm.get("mission") or None,
         "status": fm.get("status") or "Saved",
         "created": _epoch(fm.get("created")) or st.st_ctime, "updated": _epoch(fm.get("updated")) or st.st_mtime,
         "excerpt": exc, "words": len(words_text.split()), "size": size}
    if full:
        e["text"] = body.lstrip("\n")
        e["front"] = fm
    return e


def _write_new(agent, title, text, status, mission=None):
    d = DOCS / agent
    d.mkdir(parents=True, exist_ok=True)
    stem = "%s_%s" % (datetime.now().strftime("%Y-%m-%d"), _slug(title))
    p, n = d / (stem + ".md"), 2
    while p.exists():
        p = d / ("%s-%d.md" % (stem, n))
        n += 1
    now = _now_iso()
    p.write_text(_render({"title": title, "agent": agent, "mission": mission, "status": status,
                          "created": now, "updated": now}, text), encoding="utf-8")
    return p


def file_mission(mission_id, agent, title, text, status):
    """One document per mission, rewritten on a revision, never duplicated.
    Used by missions.py; not a route."""
    existing = None
    if DOCS.exists():
        for p in DOCS.glob("*/*.md"):
            try:
                if parse(p.read_text(encoding="utf-8", errors="replace")[:600])[0].get("mission") == mission_id:
                    existing = p
                    break
            except OSError:
                pass
    if existing is None:
        return _write_new(agent, title, text, status, mission_id)
    fm, _ = parse(existing.read_text(encoding="utf-8", errors="replace"))
    fm.update({"title": title, "status": status, "updated": _now_iso()})
    existing.write_text(_render(fm, text), encoding="utf-8")
    return existing


IMG_EXT = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
IMG_HOSTS = (".canva.com",)      # where a design export may be downloaded from
MAX_IMG = 15 * 1024 * 1024


def _sniff(data):
    """The image type comes from the first bytes, never from a file name or a header."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _fetch_image(url, ApiError):
    """Download an image the crew produced. https only, an allow-listed host, never a private address:
    this route fetches a URL on a caller's behalf, so it must not be a way to reach the local network."""
    u = urlsplit(url or "")
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or not any(host == h[1:] or host.endswith(h) for h in IMG_HOSTS):
        raise ApiError(400, "Only https links on canva.com can be downloaded into Docs")
    try:
        for fam, _, _, _, addr in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(addr[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ApiError(400, "That address is not allowed")
    except socket.gaierror:
        raise ApiError(502, "Could not look up %s" % host)
    req = urllib.request.Request(url, headers={"User-Agent": "NEXORA"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(MAX_IMG + 1)
    except Exception as e:
        raise ApiError(502, "The download failed: %s" % getattr(e, "reason", e))
    if len(data) > MAX_IMG:
        raise ApiError(400, "The image is over the 15 MB limit")
    ext = _sniff(data)
    if not ext:
        raise ApiError(400, "That link is not a png, jpg or webp image")
    return data, ext


def register(route, ApiError):
    from server import Raw

    @route("GET", "/api/docs")
    def list_docs(req, query, body):
        out = []
        if DOCS.exists():
            for p in DOCS.glob("*/*.md"):
                try:
                    out.append(_entry(p))
                except OSError:
                    continue
        out.sort(key=lambda d: d["updated"], reverse=True)
        return {"docs": out}

    @route("GET", "/api/docs/read")
    def read_doc(req, query, body):
        return {"doc": _entry(_resolve(query.get("id"), ApiError), full=True)}

    @route("GET", "/api/docs/download")
    def download(req, query, body):
        p = _resolve(query.get("id"), ApiError)
        return Raw(p.read_bytes(), "text/markdown; charset=utf-8",
                   {"Content-Disposition": 'attachment; filename="%s"' % re.sub(r'[^A-Za-z0-9._-]', "_", p.name)})

    def save_new_or_update(doc_id, agent, title, text, status):
        if status is not None and status not in STATUSES:
            raise ApiError(400, "status must be one of: " + ", ".join(STATUSES))
        if doc_id:
            p = _resolve(doc_id, ApiError)
            fm, _ = parse(p.read_text(encoding="utf-8", errors="replace"))
            fm["title"] = title or fm.get("title") or p.stem
            if status:
                fm["status"] = status  # no status keeps the one it had
            fm["updated"] = _now_iso()  # created is never touched
            p.write_text(_render(fm, text), encoding="utf-8")
        else:
            if not title:
                raise ApiError(400, "title is required")
            p = _write_new(agent, title, text, status or "Saved")
        return p

    @route("POST", "/api/docs/save")
    def save(req, query, body):
        text = body.get("text")
        if not isinstance(text, str):
            raise ApiError(400, "text is required")
        title = (body.get("title") or "").strip()[:200]
        agent = body.get("agent") or "YOU"  # no agent means the owner wrote it
        if not isinstance(agent, str) or not CODE_RE.match(agent):
            raise ApiError(400, "agent must be an agent code")
        p = save_new_or_update(body.get("id"), agent, title, text, body.get("status"))
        store.audit("operator", "docs.save", {"id": str(p.relative_to(DOCS))})
        return {"doc": _entry(p, full=True)}

    @route("POST", "/api/docs/delete")
    def delete(req, query, body):
        p = _resolve(body.get("id"), ApiError)
        DELETED.mkdir(parents=True, exist_ok=True)
        copy = DELETED / ("%s_%s_%s" % (time.strftime("%Y%m%d-%H%M%S"), p.parent.name, p.name))
        shutil.copy2(p, copy)  # a copy first, so a delete is never the end of a document
        p.unlink()
        store.audit("operator", "docs.delete", {"id": body["id"], "copy": str(copy)})
        return {"copy": str(copy)}

    @route("POST", "/api/docs/from-chat")
    def from_chat(req, query, body):
        agent, text = body.get("agent"), body.get("text")
        if body.get("turn_id") and not text:
            row = store.one("SELECT text, agent FROM chat_turns WHERE id=?", (body["turn_id"],))
            if row:
                text, agent = row["text"], agent or row["agent"]
        if not isinstance(agent, str) or not CODE_RE.match(agent):
            raise ApiError(400, "agent must be an agent code")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "text is required")
        title = (body.get("title") or "").strip() or re.sub(r"[#*_`>]+", "", text.strip().splitlines()[0])[:60] or "Chat reply"
        p = _write_new(agent, title, text, "From chat")
        store.audit(agent, "docs.from_chat", {"id": str(p.relative_to(DOCS))})
        return {"doc": _entry(p, full=True)}

    @route("POST", "/api/docs/import-image")
    def import_image(req, query, body):
        agent = body.get("agent") or "YOU"
        if not isinstance(agent, str) or not CODE_RE.match(agent):
            raise ApiError(400, "agent must be an agent code")
        title = (body.get("title") or "").strip()[:200]
        if not title:
            raise ApiError(400, "title is required")
        data, ext = _fetch_image(body.get("url"), ApiError)
        d = DOCS / agent / "images"
        d.mkdir(parents=True, exist_ok=True)
        stem = "%s_%s" % (datetime.now().strftime("%Y-%m-%d"), _slug(title))
        img, n = d / (stem + "." + ext), 2
        while img.exists():
            img = d / ("%s-%d.%s" % (stem, n, ext))
            n += 1
        img.write_bytes(data)
        rel = str(img.relative_to(DOCS))
        text = "![%s](/api/docs/image?id=%s)\n" % (re.sub(r"[\[\]()]", "", title), rel)
        if body.get("link"):
            text += "\nDesign: %s\n" % str(body["link"])[:300]
        if body.get("note"):
            text += "\n%s\n" % str(body["note"])[:2000]
        p = _write_new(agent, title, text, body.get("status") if body.get("status") in STATUSES else "Saved")
        store.audit(agent, "docs.import_image", {"doc": str(p.relative_to(DOCS)), "image": rel, "bytes": len(data)})
        return {"doc": _entry(p, full=True), "image": rel, "bytes": len(data)}

    @route("GET", "/api/docs/image")
    def doc_image(req, query, body):
        rel = query.get("id", "")
        ext = rel.rsplit(".", 1)[-1].lower() if "." in rel else ""
        if ".." in rel.split("/") or ext not in IMG_EXT:
            raise ApiError(400, "Invalid image id")
        base = DOCS.resolve()
        p = (base / rel).resolve()
        if base not in p.parents or not p.is_file():
            raise ApiError(404, "Image not found")
        hdr = {"X-Content-Type-Options": "nosniff", "Cache-Control": "max-age=86400"}
        if query.get("download") == "1":
            hdr["Content-Disposition"] = 'attachment; filename="%s"' % re.sub(r"[^A-Za-z0-9._-]", "_", p.name)
        return Raw(p.read_bytes(), IMG_EXT[ext], hdr)
