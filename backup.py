#!/usr/bin/env python3
# Keep A Copy -- NEXORA backup core (Prompt 45). Stdlib only, cross-platform.
#
# Standalone on purpose: a scheduled task on Windows cannot execute the MSIX
# bash.exe (Access is denied), but it can run the per-user python.exe. So this
# is the thing the nightly job actually launches, and backup.sh is just a thin
# bash wrapper around it for interactive / Linux use.
#
# Paths resolve from the environment when set, else per-OS defaults:
#   NEXORA_HOME          -> ~/nexora                     (default)
#   HERMES_HOME          -> %LOCALAPPDATA%\\hermes on Windows, else ~/.hermes
#   NEXORA_BACKUP_ROOT   -> ~/nexora-backups             (default)
#   NEXORA_BACKUP_KEEP   -> 30
#   NEXORA_TS            -> snapshot timestamp (default: now)

import os
import re
import json
import hashlib
import shutil
import sqlite3
import datetime


def native(p):
    # MSYS bash passes "/c/Users/..."; native Windows Python wants "C:\\Users\\...".
    if os.name == "nt" and re.match(r"^/([a-zA-Z])/[^\s]", p):
        return p[1].upper() + ":" + p[2:].replace("/", "\\")
    return p


def home_dir():
    if os.name == "nt":
        return os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.environ.get("HOME") or os.path.expanduser("~")


def hermes_home():
    # The live Hermes home, however this OS stores it.
    if os.environ.get("HERMES_HOME"):
        return native(os.environ["HERMES_HOME"])
    if os.name == "nt":
        lad = os.environ.get("LOCALAPPDATA") or os.path.join(home_dir(), "AppData", "Local")
        return native(os.path.join(lad, "hermes"))
    return native(os.path.join(home_dir(), ".hermes"))


NEXORA = native(os.environ.get("NEXORA_HOME") or os.path.join(home_dir(), "nexora"))
HERMES = hermes_home()
ROOT = native(os.environ.get("NEXORA_BACKUP_ROOT") or os.path.join(home_dir(), "nexora-backups"))
KEEP = int(os.environ.get("NEXORA_BACKUP_KEEP") or 30)
TS = os.environ.get("NEXORA_TS") or datetime.datetime.now().strftime("%Y%m%d-%H%M%S")

DEST = os.path.join(ROOT, TS)


def norm(p):
    return os.path.normpath(p)


# ---- collect the exact file set: {snapshot_rel_path: live_source_path} ----
files = {}

dash = os.path.join(NEXORA, "dashboard.html")
if os.path.isfile(dash):
    files["nexora/dashboard.html"] = dash

# data/ -- everything except caches, secrets, and the WAL/SHM tails (the .db is
# handled by sqlite's own backup below, which already folds them in consistently)
DATA_SKIP_DIRS = {"__pycache__", "cache", "caches", ".git", "node_modules"}
DATA_SKIP_NAMES = {"secrets.env", ".nexora-secrets", "secrets.json"}
data = os.path.join(NEXORA, "data")
if os.path.isdir(data):
    for r, dirs, fnames in os.walk(data):
        dirs[:] = [d for d in dirs if d not in DATA_SKIP_DIRS and d != ".git"]
        for f in fnames:
            low = f.lower()
            if low in DATA_SKIP_NAMES:
                continue
            if low.endswith(".db-wal") or low.endswith(".db-shm"):
                continue
            p = os.path.join(r, f)
            files["nexora/data/" + os.path.relpath(p, data).replace(os.sep, "/")] = p

# Hermes profiles (default + named). Only the editable things per profile:
# SOUL.md, USER.md, MEMORY.md, config.yaml, and the skills tree. Nothing else
# under HERMES_HOME (state.db, sessions, caches, the hermes-agent package) is a
# profile edit and stays out.
def add_profile(profile_dir):
    for sub, name in [("", "SOUL.md"), ("", "USER.md"), ("", "MEMORY.md"), ("", "config.yaml"),
                      ("memories", "SOUL.md"), ("memories", "USER.md"), ("memories", "MEMORY.md")]:
        p = os.path.join(profile_dir, sub, name) if sub else os.path.join(profile_dir, name)
        if os.path.isfile(p):
            files["hermes/" + os.path.relpath(p, HERMES).replace(os.sep, "/")] = p
    sk = os.path.join(profile_dir, "skills")
    if os.path.isdir(sk):
        for r, dirs, fnames in os.walk(sk):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
            for f in fnames:
                p = os.path.join(r, f)
                files["hermes/" + os.path.relpath(p, HERMES).replace(os.sep, "/")] = p


add_profile(HERMES)
profiles = os.path.join(HERMES, "profiles")
if os.path.isdir(profiles):
    for name in sorted(os.listdir(profiles)):
        pd = os.path.join(profiles, name)
        if name.startswith(".") or not os.path.isdir(pd):
            continue
        add_profile(pd)

# ---- previous snapshot (the base for hard-link dedup) ----
prev_root = None
if os.path.isdir(ROOT):
    snaps = sorted(d for d in os.listdir(ROOT)
                   if os.path.isdir(os.path.join(ROOT, d)) and d != TS)
    if snaps:
        prev_root = os.path.join(ROOT, snaps[-1])


def md5(p):
    h = hashlib.md5()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def same_file(a, b):
    try:
        sa, sb = os.stat(a), os.stat(b)
        if sa.st_size != sb.st_size:
            return False
        if int(sa.st_mtime) != int(sb.st_mtime):
            return False
        return md5(a) == md5(b)
    except OSError:
        return False


def is_db(p):
    n = os.path.basename(p).lower()
    return n.endswith(".db") or n.endswith(".sqlite") or n.endswith(".sqlite3")


linked = copied = db_backed = 0
new_space = 0
for rel, live in files.items():
    target = os.path.join(DEST, *rel.split("/"))
    os.makedirs(os.path.dirname(target), exist_ok=True)

    if is_db(live):
        # Live WAL-mode DB: sqlite's own backup gives a consistent standalone copy
        # (hard-linking the live .db would just point at a file that keeps changing).
        try:
            src = sqlite3.connect("file:%s?mode=ro" % live.replace("\\", "/"), uri=True)
            dst = sqlite3.connect(target)
            with dst:
                src.backup(dst)
            dst.close(); src.close()
            db_backed += 1
            new_space += os.path.getsize(target)
            continue
        except Exception:
            for ext in ("", "-wal", "-shm"):
                s = live + ext
                if os.path.exists(s):
                    shutil.copy2(s, target + ext)
            db_backed += 1
            new_space += os.path.getsize(target)
            continue

    # unchanged since last snapshot -> hard-link it (zero new space)
    if prev_root:
        prev_file = os.path.join(prev_root, *rel.split("/"))
        if os.path.isfile(prev_file) and same_file(live, prev_file):
            if os.path.lexists(target):
                os.remove(target)
            os.link(prev_file, target)
            linked += 1
            continue

    shutil.copy2(live, target)
    copied += 1
    new_space += os.path.getsize(live)

# ---- self-contained restore.sh inside the snapshot ----
restore = os.path.join(DEST, "restore.sh")
RESTORE = '''#!/usr/bin/env bash
# Restore this NEXORA snapshot. Pure bash + coreutils; needs nothing installed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

NEXORA="${NEXORA_HOME:-$HOME/nexora}"

if [ -n "${HERMES_HOME:-}" ]; then
  HERMES="$HERMES_HOME"
elif [ -d "$HOME/AppData/Local/hermes" ]; then
  HERMES="$HOME/AppData/Local/hermes"
elif [ -n "${LOCALAPPDATA:-}" ] && [ -d "$LOCALAPPDATA/hermes" ]; then
  HERMES="$LOCALAPPDATA/hermes"
else
  HERMES="$HOME/.hermes"
fi

echo "Restoring NEXORA snapshot from $HERE"
echo "  nexora -> $NEXORA"
echo "  hermes -> $HERMES"
echo "NOTE: stop the NEXORA server and running agents first (restores a WAL-mode DB)."

if [ -d "$HERE/nexora" ]; then mkdir -p "$NEXORA"; cp -rf "$HERE/nexora/." "$NEXORA/"; fi
if [ -d "$HERE/hermes" ]; then mkdir -p "$HERMES"; cp -rf "$HERE/hermes/." "$HERMES/"; fi
echo "Restore complete."
'''
with open(restore, "w", encoding="utf-8") as fh:
    fh.write(RESTORE)
try:
    os.chmod(restore, 0o755)
except OSError:
    pass  # Windows chmod is advisory-only; the file is still runnable

# ---- retention: keep the newest `keep`, delete older ----
deleted = 0
if os.path.isdir(ROOT):
    snaps = sorted((os.path.join(ROOT, d) for d in os.listdir(ROOT)
                    if os.path.isdir(os.path.join(ROOT, d))),
                   key=lambda p: os.path.basename(p))
    for old in snaps[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
        deleted += 1

manifest = {
    "snapshot": TS,
    "created": datetime.datetime.now().isoformat(),
    "nexora": NEXORA,
    "hermes": HERMES,
    "files": len(files),
    "hard_linked": linked, "copied": copied, "db_backed_up": db_backed,
    "new_space_bytes": new_space,
    "previous_snapshot": os.path.basename(prev_root) if prev_root else None,
    "older_snapshots_deleted": deleted,
    "excluded": "data/secrets.env, *.db-wal, *.db-shm, caches, session DBs, hermes-agent package",
}
with open(os.path.join(DEST, "MANIFEST.json"), "w", encoding="utf-8") as fh:
    json.dump(manifest, fh, indent=2)

print("Wrote snapshot:", DEST)
print("  files: %d  (hard-linked %d, copied %d, db-backed %d)" % (len(files), linked, copied, db_backed))
print("  previous snapshot (dedup base):", os.path.basename(prev_root) if prev_root else "(none - first snapshot)")
print("  new space used: ~%.1f KB" % (new_space / 1024.0))
print("  older snapshots deleted (keep=%d): %d" % (KEEP, deleted))
