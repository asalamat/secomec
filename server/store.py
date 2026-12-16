"""Our own state: one SQLite database every module writes through.

Hermes' files are never mixed into this; see the contract in prompt 8.
"""
import getpass
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import company

# An env override exists so a fresh clone can be tested without writing into
# the original checkout's data folder (the default is an absolute path).
# LEGACY_DATA is the first company's folder; DATA follows whichever company the request is in.
LEGACY_DATA = Path(os.environ.get("NEXORA_DATA", Path.home() / "nexora" / "data"))
DATA = company.LazyPath("data")
DB_PATH = DATA / "nexora.db"

_local = threading.local()
# RLock, not Lock: ensure() -> con() -> core schema must never wait on itself.
# The obvious non-reentrant version deadlocks on the first request and looks
# like a hang rather than an error.
_lock = threading.RLock()
_applied = set()   # (database path, schema name)
_schemas = {}      # schema name -> sql, so a company opened later gets every table

_CORE = """
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL,
  action TEXT NOT NULL, detail TEXT);
"""


def _legacy_upgrade(c, name):
    """Return the SQL around the new schema for a database from the Windows build."""
    def columns(table):
        return {row["name"] for row in c.execute(f"PRAGMA table_info({table})")}

    if name == "device_reports":
        batch_schema = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='device_report_batches'").fetchone()
        if batch_schema and "AUTOINCREMENT" not in batch_schema["sql"].upper():
            return (
                """
                CREATE TABLE new_device_report_batches(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, report_type TEXT NOT NULL, created_at REAL NOT NULL);
                INSERT INTO new_device_report_batches(id,report_type,created_at)
                    SELECT id,report_type,created_at FROM device_report_batches;
                DROP TABLE device_report_batches;
                ALTER TABLE new_device_report_batches RENAME TO device_report_batches;
                """,
                """
                INSERT INTO sqlite_sequence(name,seq)
                    SELECT 'device_report_batches',0
                    WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='device_report_batches');
                UPDATE sqlite_sequence
                    SET seq=MAX(seq,COALESCE((SELECT MAX(batch_id) FROM device_report_batch_items),0))
                    WHERE name='device_report_batches';
                """,
            )

    if name == "missions" and "num" not in columns("missions") and columns("missions"):
        return (
            """
            ALTER TABLE missions RENAME TO legacy_missions;
            ALTER TABLE mission_steps RENAME TO legacy_mission_steps;
            ALTER TABLE mission_events RENAME TO legacy_mission_events;
            """,
            """
            INSERT INTO missions(id,num,name,objective,status,created_at,planned_at,started_at,
                completed_at,delivered_at,result,error,max_steps,max_turns,time_limit_min,review,
                team,auto_team,cleared_at)
            SELECT id,CAST(substr(id,4) AS INTEGER),name,objective,status,created_at,planned_at,started_at,
                completed_at,delivered_at,result,error,coalesce(max_steps,4),coalesce(max_turns,20),
                coalesce(time_limit_min,60),review,
                CASE WHEN json_valid(agents) THEN agents ELSE '[]' END,
                CASE WHEN json_valid(agents) THEN json_array_length(agents)=0 ELSE 1 END,cleared_at
            FROM legacy_missions;
            INSERT INTO mission_steps(id,mission_id,idx,agent,title,type,status,started_at,
                completed_at,needs,card,summary,doc)
            SELECT id,mission_id,ord-1,coalesce(agent,''),title,coalesce(type,'task'),
                CASE status WHEN 'planned' THEN 'pending' WHEN 'completed' THEN 'done' ELSE status END,
                started_at,completed_at,CASE WHEN json_valid(needs) THEN needs ELSE '[]' END,
                card_id,result,doc FROM legacy_mission_steps;
            INSERT INTO mission_events(id,mission_id,ts,kind,text)
            SELECT id,mission_id,at,kind,text FROM legacy_mission_events;
            """,
        )
    if name == "chat" and "reply" in columns("chat_turns"):
        codes = "legacy_roster_codes" if columns("legacy_roster_codes") else "roster_codes"
        return (
            """
            ALTER TABLE chat_turns RENAME TO legacy_chat_turns;
            ALTER TABLE chat_conv RENAME TO legacy_chat_conv;
            """,
            f"""
            INSERT INTO chat_conv(agent,gen)
            SELECT code,1 FROM {codes} JOIN legacy_chat_conv USING(profile);
            INSERT INTO chat_turns(agent,conv,source,role,text,at,ms,files,channel)
            SELECT t.agent,
                CASE WHEN t.conv_name = v.name OR (v.name IS NOT NULL AND t.at >= v.last_forget)
                    THEN 'nexora-' || lower(t.agent) || '-1' ELSE NULL END,
                coalesce(t.source,'nexora'),roles.role,
                CASE roles.role WHEN 'you' THEN coalesce(t.text,'') ELSE t.reply END,
                t.at,CASE roles.role WHEN 'agent' THEN t.ms END,
                CASE roles.role WHEN 'you' THEN t.files END,t.channel
            FROM legacy_chat_turns t LEFT JOIN legacy_chat_conv v USING(profile)
            CROSS JOIN (SELECT 'you' role UNION ALL SELECT 'agent') roles
            WHERE roles.role='you' OR coalesce(t.reply,'') <> ''
            ORDER BY t.id,roles.role DESC;
            """,
        )
    if name == "roster" and columns("roster_codes"):
        return "", """
            INSERT OR IGNORE INTO agent_codes(profile,code,created_at)
            SELECT profile,code,0 FROM roster_codes;
            ALTER TABLE roster_codes RENAME TO legacy_roster_codes;
        """
    return "", ""


def _apply_schema(c, path, name, sql):
    key = (path, name)
    with _lock:
        if key in _applied:
            return
        before, after = _legacy_upgrade(c, name)
        try:
            c.executescript("BEGIN IMMEDIATE;\n" + before + sql + after + "\nCOMMIT;")
        except sqlite3.Error:
            c.rollback()
            raise
        _applied.add(key)


def con():
    """One connection per thread per company database."""
    path = str(DB_PATH)
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    c = conns.get(path)
    if c is None:
        DATA.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        # Core tables are applied directly on this connection, not via ensure().
        c.executescript(_CORE)
        try:
            with _lock:
                for name, sql in _schemas.items():
                    _apply_schema(c, path, name, sql)
        except sqlite3.Error:
            c.close()
            raise
        conns[path] = c
    return c


def ensure(schema_sql, name):
    """Apply a CREATE TABLE IF NOT EXISTS block once per process, per company database."""
    with _lock:
        _schemas[name] = schema_sql
    _apply_schema(con(), str(DB_PATH), name, schema_sql)


def query(sql, args=()):
    return [dict(r) for r in con().execute(sql, args).fetchall()]


def one(sql, args=()):
    r = con().execute(sql, args).fetchone()
    return dict(r) if r else None


def execute(sql, args=()):
    """Commit and return (lastrowid, rowcount). lastrowid is stale after an
    UPDATE or DELETE, so callers wanting a row id must use it on INSERT only."""
    c = con()
    cur = c.execute(sql, args)
    c.commit()
    return cur.lastrowid, cur.rowcount


# -- settings ---------------------------------------------------------------
def _defaults():
    return {"display_name": "", "operator_name": getpass.getuser(),
            "timezone": "UTC", "voice_engine": "local", "auto_approve_missions": "0"}


def settings():
    out = _defaults()
    for r in query("SELECT key, value FROM settings"):
        if r["key"] in out:
            out[r["key"]] = r["value"]
    return out


def save_settings(changes):
    now = time.time()
    c = con()
    for k, v in changes.items():
        c.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                  (k, str(v), now))
    c.commit()


# -- audit ------------------------------------------------------------------
def audit(actor, action, detail=None):
    execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
            (time.time(), actor, action, json.dumps(detail or {})))


def recent_audit(limit=50):
    rows = query("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (int(limit),))
    for r in rows:
        try:
            r["detail"] = json.loads(r["detail"] or "{}")
        except ValueError:
            pass
    return rows
