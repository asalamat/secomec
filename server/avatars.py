"""Faces. Choices are ours, so they live in our own table, never in an agent's files."""
import base64
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote

import store

AVATAR_DIR = store.DATA / "avatars"
MAX_BYTES = 4 * 1024 * 1024
OWNER_RE = re.compile(r"^(operator|[A-Za-z0-9]{2,4})$")
LIB_RE = re.compile(r"^[A-Za-z0-9._ -]{1,80}$")
FILE_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)$")

# A separate table, not the settings key/value store: settings is a closed set
# of four keys, and avatar.XX rows there would come back from GET but be
# refused by POST.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS avatar_choices(
  owner TEXT PRIMARY KEY, kind TEXT NOT NULL, value TEXT NOT NULL, updated_at REAL NOT NULL);
"""


def _sniff(data):
    """The type comes from the first bytes, never from the file name."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _describe(row):
    if not row or row["kind"] == "none" or not row["value"]:
        return None
    if row["kind"] == "library":
        return {"id": row["value"], "url": None, "thumb": None, "kind": "library"}
    url = "/api/avatars/file?name=" + quote(row["value"])
    return {"id": row["value"].split(".")[0], "url": url, "thumb": url, "kind": "upload"}


def choice(owner):
    store.ensure(_SCHEMA, "avatars")
    return _describe(store.one("SELECT * FROM avatar_choices WHERE owner=?", (owner,)))


def for_roster(code):
    """The only path by which a portrait reaches any page: roster() calls this."""
    a = choice(code)
    return {"avatar": a, "portrait": a["id"] if a and a["kind"] == "library" else None}


def register(route, ApiError):
    from server import Raw
    store.ensure(_SCHEMA, "avatars")

    @route("GET", "/api/avatars/library")
    def library(req, query, body):
        # The 52 shipped portraits live inside the dashboard file; our server
        # cannot see them and a made-up id is a broken picture everywhere.
        return {"sections": [], "portraits": []}

    @route("GET", "/api/avatars/operator")
    def operator(req, query, body):
        import settings
        return {"avatar": choice("operator"), "name": settings.operator_name()}

    @route("POST", "/api/avatars/set")
    def set_avatar(req, query, body):
        owner = body.get("owner")
        if not isinstance(owner, str) or not OWNER_RE.match(owner):
            raise ApiError(400, "owner must be an agent code or 'operator'")
        if body.get("reset"):
            store.execute("DELETE FROM avatar_choices WHERE owner=?", (owner,))
        elif body.get("upload"):
            m = re.match(r"^data:[^;,]*;base64,(.*)$", body["upload"], re.S)
            if not m:
                raise ApiError(400, "upload must be a base64 data: URL")
            try:
                data = base64.b64decode(m.group(1), validate=False)
            except ValueError:
                raise ApiError(400, "upload is not valid base64")
            if len(data) > MAX_BYTES:
                raise ApiError(400, "Image is over the 4 MB limit")
            ext = _sniff(data)
            if not ext:
                raise ApiError(400, "Only png, jpg and webp images are accepted")
            AVATAR_DIR.mkdir(parents=True, exist_ok=True)
            name = secrets.token_hex(16) + "." + ext
            (AVATAR_DIR / name).write_bytes(data)
            store.execute("INSERT INTO avatar_choices(owner,kind,value,updated_at) VALUES(?,?,?,?) "
                          "ON CONFLICT(owner) DO UPDATE SET kind=excluded.kind, value=excluded.value, "
                          "updated_at=excluded.updated_at", (owner, "upload", name, time.time()))
        elif body.get("library"):
            lib = body["library"]
            # Stored as given: the catalogue is inside the page, so there is
            # no list to check against. The pattern only keeps the value tame.
            if not isinstance(lib, str) or not LIB_RE.match(lib):
                raise ApiError(400, "Invalid portrait name")
            store.execute("INSERT INTO avatar_choices(owner,kind,value,updated_at) VALUES(?,?,?,?) "
                          "ON CONFLICT(owner) DO UPDATE SET kind=excluded.kind, value=excluded.value, "
                          "updated_at=excluded.updated_at", (owner, "library", lib, time.time()))
        else:
            raise ApiError(400, "Send library, upload or reset")
        store.audit("operator", "avatar.set", {"owner": owner})
        try:
            import roster
            roster.invalidate()
        except ImportError:
            pass
        return {"owner": owner, "avatar": choice(owner)}

    @route("GET", "/api/avatars/file")
    def avatar_file(req, query, body):
        name = query.get("name", "")
        if not FILE_RE.match(name):  # not one we wrote: refused before the disk is touched
            raise ApiError(400, "Invalid file name")
        path = (AVATAR_DIR / name).resolve()
        if AVATAR_DIR.resolve() not in path.parents or not path.is_file():
            raise ApiError(404, "Not found")
        ctype = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[name.rsplit(".", 1)[1]]
        return Raw(path.read_bytes(), ctype, {"Cache-Control": "max-age=86400"})
