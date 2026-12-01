#!/usr/bin/env bash
# Keep A Copy (Prompt 45). Thin bash entry around backup.py.
#
# backup.py does the real work. It is standalone on purpose: a Windows
# scheduled task can execute the per-user python.exe but NOT the MSIX bash.exe
# (Access is denied), so the nightly job launches `python.exe backup.py`
# directly. This wrapper exists so `bash backup.sh` still works interactively
# and on Linux, and so `NEXORA_SCHEDULE=1 bash backup.sh` can (re)create the
# nightly schedule.
#
# Usage:
#   bash backup.sh                 # one snapshot now
#   NEXORA_SCHEDULE=1 bash backup.sh
#                                 # snapshot now AND install the nightly schedule
#
# Env:
#   NEXORA_HOME, HERMES_HOME, NEXORA_BACKUP_ROOT, NEXORA_BACKUP_KEEP
#   NEXORA_TS (fixed snapshot name), NEXORA_SCHEDULE (0/1)

set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python || command -v python3)"
export NEXORA_HOME="${NEXORA_HOME:-$HOME/nexora}"
export NEXORA_BACKUP_ROOT="${NEXORA_BACKUP_ROOT:-$HOME/nexora-backups}"
export NEXORA_BACKUP_KEEP="${NEXORA_BACKUP_KEEP:-30}"

# 1) the backup itself (backup.py resolves HERMES itself, per OS).
#    cd + relative filename: a native Windows python does not understand MSYS
#    "/c/Users/..." absolute paths, but resolves a relative name against its cwd.
cd "$DIR"
"$PY" backup.py

# 2) schedule -- opt-in
if [ "${NEXORA_SCHEDULE:-0}" != "1" ]; then
  exit 0
fi

NEXORA="$NEXORA_HOME"
BACKUP_ROOT="$NEXORA_BACKUP_ROOT"

if [ "$(uname -s)" = "Darwin" ] || [ "$(uname -s)" = "Linux" ]; then
  LINE="0 3 * * * \"$PY\" \"$DIR/backup.py\" >> \"$BACKUP_ROOT/backup.cron.log\" 2>&1"
  (crontab -l 2>/dev/null | grep -Fv "backup.py"; echo "$LINE") | crontab -
  echo "Nightly schedule set: $LINE"
else
  # Windows: schedule `python.exe backup.py` via a .bat (a scheduled task can
  # run python.exe but not the MSIX bash.exe).
  PY_W="$(cygpath -w "$PY")"
  case "$PY_W" in *.exe) : ;; *) PY_W="$PY_W.exe" ;; esac
  NEXORA_W="$(cygpath -w "$NEXORA")"
  ROOT_W="$(cygpath -w "$BACKUP_ROOT")"
  BAT="$NEXORA_W/run_backup.nightly.bat"
  printf '@echo off\r\n"%s" "%s\\backup.py" >> "%s\\backup.nightly.log" 2>&1\r\n' \
    "$PY_W" "$NEXORA_W" "$ROOT_W" > "$BAT"
  schtasks /Create /TN "NEXORA-Backup" /SC DAILY /ST 03:00 /F /TR "\"$BAT\"" >/dev/null
  schtasks /Query /TN "NEXORA-Backup" 2>&1 | grep -i "NEXORA" || true
  echo "Nightly Windows scheduled task: NEXORA-Backup (daily 03:00) -> $BAT"
fi
