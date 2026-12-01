#!/usr/bin/env python3
# NEXORA's shared state layer. One SQLite file, one connection per thread, and
# the two tables every later module reads the same shape from: settings and
# audit. No routes here — it is the layer the routes write through.

import getpass
import json
import os
import sqlite3
import threading
import time

# Our own state lives next to the server, never inside Hermes' home. The dir is
# overridable via NEXORA_DATA so a repo clone writes into ITS OWN data folder,
# not the original's; unset, it stays the in-place folder this box uses.
DB_DIR = os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data")
DB_PATH = os.path.join(DB_DIR, "nexora.db")

_local = threading.local()
_applied = set()              # schema blocks already applied in this process
_applied_lock = threading.Lock()

# ensure() holds _applied_lock while calling con(), so con() must never call
# ensure(): that cycle is the deadlock the obvious version falls into (lock
# taken, con() wants ensure(), ensure() wants the lock — first request hangs).
# con() is therefore pure connection setup, and the core schema is applied
# once at import, where no request is in flight.
CORE = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT
);
"""

# Times are epoch seconds as REAL everywhere in this build; detail is JSON.
DEFAULT_SETTINGS = {
    "display_name": "",
    # until prompt 14 brings the name the crew actually uses, the system user
    # stands in — a hardcoded person's name would outlive its owner
    "operator_name": getpass.getuser(),
    "timezone": "UTC",
    "voice_engine": "local",
}


def con():
    c = getattr(_local, "con", None)
    if c is None:
        os.makedirs(DB_DIR, exist_ok=True)  # connect creates the file; the dir must already exist
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _local.con = c
    return c


def ensure(schema_sql, name):
    # once per process, idempotent, and safe under concurrent first use
    if name in _applied:
        return
    with _applied_lock:
        if name in _applied:
            return
        con().executescript(schema_sql)
        _applied.add(name)


ensure(CORE, "core")


def query(sql, args=()):
    return [dict(r) for r in con().execute(sql, args).fetchall()]


def one(sql, args=()):
    row = con().execute(sql, args).fetchone()
    return dict(row) if row is not None else None


def execute(sql, args=()):
    cur = con().execute(sql, args)
    con().commit()
    # lastrowid only means anything for the INSERT just executed: on an UPDATE
    # or DELETE it is stale (the last INSERT this connection saw), so callers
    # may treat it as "the new row id" for an INSERT and nothing else
    return cur.lastrowid, cur.rowcount


def settings():
    out = dict(DEFAULT_SETTINGS)
    for row in con().execute("SELECT key, value FROM settings"):
        out[row["key"]] = row["value"]
    return out


def save_settings(changes):
    # writes only the keys given; the column is TEXT, so a dict gets JSON
    # rather than fighting the schema
    now = time.time()
    for key, value in changes.items():
        if not isinstance(value, str):
            value = json.dumps(value)
        con().execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, now),
        )
    con().commit()


def audit(actor, action, detail=None):
    execute(
        "INSERT INTO audit (at, actor, action, detail) VALUES (?, ?, ?, ?)",
        (time.time(), actor, action, json.dumps(detail) if detail is not None else None),
    )


def recent_audit(limit=100):
    rows = query(
        "SELECT at, actor, action, detail FROM audit ORDER BY at DESC, id DESC LIMIT ?",
        (limit,),
    )
    for row in rows:
        if row["detail"] is not None:
            try:
                row["detail"] = json.loads(row["detail"])
            except ValueError:
                pass  # keep the raw text; a bad row is still a row
    return rows
