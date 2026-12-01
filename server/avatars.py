"""avatars.py — faces: the portrait the operator wears, and the one each
seat wears.

The fifty-two portraits the product ships with live inside the dashboard
file itself; the page reads its own catalogue, so this module stores the
*choice* and never the catalogue — a fabricated id here would be a broken
picture on every page that draws it.

A saved choice reaches a page exactly one way: as the roster record's
avatar and portrait fields (roster.py is the only reader), or through
/api/avatars/operator for the header. The name comes from settings —
Settings owns it, and a portrait without a name is a face the page
cannot label.
"""

import base64
import os
import re
import secrets
import time
from pathlib import Path

import settings
import store

AVATARS_DIR = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data")) / "avatars"
MAX_UPLOAD = 4 * 1024 * 1024

_CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_DATA_URL = re.compile(r"^data:[^,]*?;base64,(.+)$", re.DOTALL)
# the only names this module ever writes: 32 hex chars + our extensions
_ID = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS avatar_choices (
    owner TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    value TEXT,
    updated_at REAL NOT NULL
);
"""
store.ensure(SCHEMA, "avatars")

def _avatar_object(kind, value):
    if kind == "library":
        # the page resolves the name against its own catalogue
        return {"id": value, "url": None, "thumb": None, "kind": "library"}
    # upload: value is the stored file name; the id is the 32-hex part
    file_id = value.rsplit(".", 1)[0]
    url = f"/api/avatars/file?name={value}"
    return {"id": file_id, "url": url, "thumb": url, "kind": "upload"}


def choice_for(owner):
    # returns (avatar object or None, stored value or None) — both fields of
    # the roster record's shape come from here, so the record and the
    # operator route can never disagree; null is "no face" everywhere
    row = store.one(
        "SELECT kind, value FROM avatar_choices WHERE owner = ?", (owner,)
    )
    if row is None or row["kind"] == "none" or row["value"] is None:
        return None, None
    return _avatar_object(row["kind"], row["value"]), row["value"]


def avatar_for(owner):
    return choice_for(owner)[0]


def portrait_for(owner):
    return choice_for(owner)[1]


def register(route, ApiError):

    def _save_choice(owner, kind, value):
        store.execute(
            "INSERT INTO avatar_choices (owner, kind, value, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(owner) DO UPDATE SET "
            "kind = excluded.kind, value = excluded.value, "
            "updated_at = excluded.updated_at",
            (owner, kind, value, time.time()),
        )

    @route("GET", "/api/avatars/library")
    def library(req, query, body):
        # the catalogue is inside the dashboard file and the page reads
        # its own when this lists nothing — so nothing is listed here,
        # ever
        return {"sections": [], "portraits": []}

    @route("GET", "/api/avatars/operator")
    def operator(req, query, body):
        avatar, _ = choice_for("operator")
        return {"avatar": avatar, "name": settings.operator_name()}

    @route("POST", "/api/avatars/set")
    def set_avatar(req, query, body):
        if body is None:
            raise ApiError(400, "body must be a JSON object")
        owner = body.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            raise ApiError(400, "owner is required: an agent code or 'operator'")
        owner = owner.strip()
        modes = [m for m in ("library", "upload", "reset") if m in body]
        if len(modes) != 1:
            raise ApiError(400, "set takes exactly one of: library, upload, reset")
        mode = modes[0]

        if mode == "reset":
            if body["reset"] is not True:
                raise ApiError(400, "reset must be true")
            _save_choice(owner, "none", None)
        elif mode == "library":
            name = body["library"]
            if not isinstance(name, str) or not name.strip():
                raise ApiError(400, "library must be the portrait name the page offered")
            # the catalogue is inside the dashboard file, so the name is
            # stored as given and the page resolves it against its own list
            _save_choice(owner, "library", name.strip())
        else:  # upload
            data_url = body["upload"]
            if not isinstance(data_url, str):
                raise ApiError(400, "upload must be a base64 data: URL")
            m = _DATA_URL.match(data_url)
            if not m:
                raise ApiError(400, "upload must be a base64 data: URL")
            try:
                blob = base64.b64decode(m.group(1), validate=True)
            except ValueError:
                raise ApiError(400, "upload is not valid base64")
            if not blob:
                raise ApiError(400, "upload is empty")
            if len(blob) > MAX_UPLOAD:
                raise ApiError(
                    400, f"upload is {len(blob)} bytes; the limit is {MAX_UPLOAD}"
                )
            # the type is proven by the bytes, never by the name or mime
            if blob.startswith(b"\x89PNG\r\n\x1a\n"):
                ext = "png"
            elif blob.startswith(b"\xff\xd8\xff"):
                ext = "jpg"
            elif blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
                ext = "webp"
            else:
                raise ApiError(400, "only png, jpg and webp are accepted")
            AVATARS_DIR.mkdir(parents=True, exist_ok=True)
            while True:
                filename = secrets.token_hex(16) + "." + ext
                if not (AVATARS_DIR / filename).exists():
                    break
            (AVATARS_DIR / filename).write_bytes(blob)
            _save_choice(owner, "upload", filename)
        avatar, _ = choice_for(owner)
        return {"owner": owner, "avatar": avatar}

    @route("GET", "/api/avatars/file")
    def file(req, query, body):
        from server import Raw  # lazy: server.py is mid-import when we are

        name = query.get("name") or ""
        # a name we did not write is refused before anything touches disk
        if not _ID.match(name):
            raise ApiError(400, f"unknown file: {name}")
        root = AVATARS_DIR.resolve()
        path = (AVATARS_DIR / name).resolve()
        if root not in path.parents or not path.is_file():
            raise ApiError(400, f"unknown file: {name}")
        return Raw(path.read_bytes(), _CONTENT_TYPES[name.rsplit(".", 1)[1]])
