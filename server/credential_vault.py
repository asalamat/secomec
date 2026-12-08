"""Temporary, company-scoped Windows credential requests."""
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import company
import ops
import store


_entries = {}
_lock = threading.RLock()
_prompting = None
MISSION_ID = re.compile(r"NX-[0-9]{4,6}")
LIFETIMES = (5, 15, 30, 60)
DEFAULT_LIFETIME = 60


def _discard(entry_id):
    entry = _entries.pop(entry_id, None)
    if entry and "encrypted" in entry:
        encrypted = entry["encrypted"]
        encrypted[:] = bytes(len(encrypted))


def _prune():
    now = time.monotonic()
    for entry_id, entry in list(_entries.items()):
        if entry["deadline"] <= now:
            _discard(entry_id)


def reference(entry_id):
    """Return the label of a ready entry for the current company."""
    if not isinstance(entry_id, str) or not 1 <= len(entry_id) <= 64:
        return None
    with _lock:
        _prune()
        entry = _entries.get(entry_id)
        if entry and entry["slug"] == company.current_slug() and entry["status"] == "ready":
            return entry["target"]


class CredentialUnavailable(RuntimeError):
    pass


def seal_inline_credentials(username, password, ApiError):
    if os.name != "nt":
        raise ApiError(501, "Vault needs an interactive Windows session.")
    import ctypes
    from credential_prompt_windows import seal_credentials

    fields = ((username, 513), (password, 256))
    try:
        valid = all(isinstance(value, str) and value and "\x00" not in value
                    and len(value.encode("utf-16-le")) // 2 <= limit for value, limit in fields)
    except UnicodeEncodeError:
        valid = False
    if not valid:
        raise ApiError(400, "Enter a username and password within the field limits.")
    user_buffer = ctypes.create_unicode_buffer(username, 514)
    password_buffer = ctypes.create_unicode_buffer(password, 257)
    try:
        return bytearray(seal_credentials(user_buffer, password_buffer))
    except OSError as exc:
        raise ApiError(500, "Windows could not encrypt these credentials.") from exc
    finally:
        ctypes.memset(user_buffer, 0, ctypes.sizeof(user_buffer))
        ctypes.memset(password_buffer, 0, ctypes.sizeof(password_buffer))


@contextmanager
def linked_login(entry_id, target):
    """Open a matching Vault credential inside the approved server-side operation."""
    from credential_prompt_windows import open_credentials

    encrypted = scoped_ciphertext(entry_id, target)
    try:
        with open_credentials(encrypted) as login:
            yield login
    finally:
        encrypted[:] = bytes(len(encrypted))


def scoped_ciphertext(entry_id, target):
    """Copy an existing, current DPAPI blob for an exact company and device scope."""
    if os.name != "nt":
        raise CredentialUnavailable("Vault SSH sign-in is available on Windows.")
    with _lock:
        _prune()
        entry = _entries.get(entry_id)
        if (not entry or entry["slug"] != company.current_slug() or entry["status"] != "ready"
                or entry["target"].casefold() != target.casefold()):
            raise CredentialUnavailable("Attach an unexpired Vault credential for this switch to the mission.")
        return bytearray(entry["encrypted"])
    return None


def _expiry_loop():
    while True:
        time.sleep(5)
        with _lock:
            _prune()


def _collect(entry_id, target, purpose):
    global _prompting
    helper = Path(__file__).with_name("credential_prompt_windows.py")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(helper)],
            input=json.dumps({"id": entry_id, "target": target, "purpose": purpose}).encode("ascii"),
            capture_output=True, timeout=120, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        protected = bytearray(result.stdout) if result.returncode == 0 and 32 <= len(result.stdout) <= 16384 else None
        status = "ready" if protected else "cancelled" if result.returncode == 2 else "failed"
    except (OSError, subprocess.TimeoutExpired):
        protected, status = None, "failed"
    with _lock:
        _prompting = None
        entry = _entries.get(entry_id)
        if entry is None:
            if protected:
                protected[:] = bytes(len(protected))
            return
        entry["status"] = status
        if protected:
            entry["encrypted"] = protected
            entry["deadline"] = time.monotonic() + entry["minutes"] * 60


def register(route, ApiError):
    threading.Thread(target=_expiry_loop, daemon=True, name="credential-vault-expiry").start()

    def local(req, browser=False):
        host = req.headers.get("Host", "")
        origin = req.headers.get("Origin", "")
        allowed = {f"{name}:{req.server.server_port}" for name in ("127.0.0.1", "localhost")}
        if host.lower() not in allowed or (origin and origin.lower() != "http://" + host.lower()):
            raise ApiError(403, "Open Vault on this Windows PC.")
        if browser and not origin:
            raise ApiError(403, "Open the credential dialog from the Vault page.")

    def scoped(entry_id):
        entry = _entries.get(entry_id) if isinstance(entry_id, str) else None
        if not entry or entry["slug"] != company.current_slug():
            raise ApiError(404, "Credential request not found")
        return entry

    def summary(entry):
        return {name: entry[name] for name in ("id", "target", "purpose", "status", "minutes")} | {
            "expires_in": max(0, int(entry["deadline"] - time.monotonic())),
        }

    def mission_record(db, mission_id):
        if not isinstance(mission_id, str) or not MISSION_ID.fullmatch(mission_id):
            raise ApiError(400, "Choose a valid mission.")
        row = db.execute(
            "SELECT c.id AS change_id,c.target,r.entry_id,r.target AS saved_target FROM missions m "
            "LEFT JOIN mission_changes mc ON mc.mission_id=m.id LEFT JOIN change_requests c ON c.id=mc.change_id "
            "LEFT JOIN mission_vault_references r ON r.mission_id=m.id WHERE m.id=?", (mission_id,),
        ).fetchone()
        if not row:
            raise ApiError(404, "Mission not found in this company.")
        return row

    def matches(row, target):
        return row["change_id"] is None or bool(row["target"] and row["target"].casefold() == target.casefold())

    def link_mission(mission_id, entry):
        db = store.con()
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = mission_record(db, mission_id)
            if not matches(row, entry["target"]):
                raise ApiError(409, "Choose a Vault entry with the same service label as the change target.")
            db.execute(
                "INSERT INTO mission_vault_references(mission_id,entry_id,target) VALUES(?,?,?) "
                "ON CONFLICT(mission_id) DO UPDATE SET entry_id=excluded.entry_id,target=excluded.target",
                (mission_id, entry["id"], entry["target"]),
            )
            db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                       (time.time(), "operator", "mission.vault_link", json.dumps({"id": mission_id})))

    @route("GET", "/api/credentials/mission")
    def mission_entries(req, query, body):
        local(req)
        mid = query.get("id")
        row = mission_record(store.con(), mid)
        with _lock:
            _prune()
            ready = [e for e in _entries.values() if e["slug"] == company.current_slug()
                     and e["status"] == "ready" and matches(row, e["target"])]
            return {"mission": mid, "change_id": row["change_id"], "target": row["target"],
                    "linked_target": row["saved_target"], "linked": any(e["id"] == row["entry_id"] for e in ready),
                    "approval": ops.mission_vault_approval(mid),
                    "entries": [summary(e) for e in ready]}

    @route("POST", "/api/credentials/mission")
    def attach(req, query, body):
        local(req, browser=True)
        with _lock:
            _prune()
            entry = scoped(body.get("entry_id"))
            if entry["status"] != "ready":
                raise ApiError(409, "Select a ready Vault entry.")
            link_mission(body.get("mission"), entry)
        return {"target": entry["target"]}

    @route("GET", "/api/credentials")
    def listing(req, query, body):
        local(req)
        with _lock:
            _prune()
            return {"supported": os.name == "nt", "inline_entry": os.name == "nt",
                    "lifetimes": LIFETIMES, "default_lifetime": DEFAULT_LIFETIME,
                    "requests": [summary(e) for e in _entries.values() if e["slug"] == company.current_slug()]}

    def new_entry(body):
        if os.name != "nt":
            raise ApiError(501, "Vault needs an interactive Windows session.")
        target, purpose, minutes = body.get("target"), body.get("purpose"), body.get("minutes", DEFAULT_LIFETIME)
        if (not isinstance(target, str) or not 1 <= len(target.strip()) <= 100 or
                not isinstance(purpose, str) or not 1 <= len(purpose.strip()) <= 200 or
                type(minutes) is not int or minutes not in LIFETIMES):
            raise ApiError(400, "Give Vault a service, activity, and a 5, 15, 30, or 60 minute lifetime.")
        if any(ord(ch) < 32 for ch in target + purpose):
            raise ApiError(400, "Use one line each for the service and activity.")
        slug = company.current_slug()
        _prune()
        if sum(e["slug"] == slug for e in _entries.values()) >= 20:
            raise ApiError(409, "Discard an old credential request first.")
        entry_id = secrets.token_urlsafe(18)
        entry = _entries[entry_id] = {
            "id": entry_id, "slug": slug, "target": target.strip(), "purpose": purpose.strip(),
            "minutes": minutes, "status": "pending", "deadline": time.monotonic() + 1800,
        }
        return entry

    @route("POST", "/api/credentials/request")
    def request(req, query, body):
        local(req)
        with _lock:
            return {"request": summary(new_entry(body))}

    @route("POST", "/api/credentials/save")
    def save(req, query, body):
        local(req, browser=True)
        username = body.pop("username", None)
        password = body.pop("password", None)
        with _lock:
            mission_id = body.get("mission")
            if mission_id is not None:
                row = mission_record(store.con(), mission_id)
                target = body.get("target")
                if not isinstance(target, str) or not matches(row, target.strip()):
                    raise ApiError(409, "Use the exact change target as the Vault service label.")
            entry = new_entry(body)
            try:
                entry["encrypted"] = seal_inline_credentials(username, password, ApiError)
            except ApiError:
                _discard(entry["id"])
                raise
            entry["status"] = "ready"
            entry["deadline"] = time.monotonic() + entry["minutes"] * 60
            if mission_id is not None:
                try:
                    link_mission(mission_id, entry)
                except Exception:
                    _discard(entry["id"])
                    raise
            return {"request": summary(entry)}

    @route("POST", "/api/credentials/prompt")
    def show(req, query, body):
        global _prompting
        local(req, browser=True)
        with _lock:
            _prune()
            entry = scoped(body.get("id"))
            if entry["status"] not in ("pending", "failed", "cancelled"):
                raise ApiError(409, "This request cannot open another credential dialog.")
            if _prompting:
                raise ApiError(409, "Close the current Windows credential dialog first.")
            _prompting = entry["id"]
            entry["status"] = "prompting"
            worker = threading.Thread(target=_collect, args=(_prompting, entry["target"], entry["purpose"]),
                                      daemon=True, name="credential-vault-prompt")
            worker.start()
            return {"request": summary(entry)}

    @route("POST", "/api/credentials/discard")
    def discard(req, query, body):
        local(req, browser=True)
        with _lock:
            entry = scoped(body.get("id"))
            _discard(entry["id"])
        return {}
