#!/bin/bash
# Puts THIS snapshot back. Lives inside every snapshot so restoring never depends on remembering how.
set -eu
SNAP="$(cd "$(dirname "$0")" && pwd)"
NX="${NEXORA_HOME:-$HOME/nexora}"
HERMES="${HERMES_HOME:-$HOME/.hermes}"
echo "Restoring $SNAP into $NX and $HERMES"
read -r -p "This overwrites current files with the snapshot's. Type yes to go on: " A
[ "$A" = "yes" ] || { echo "Nothing changed."; exit 1; }
WAS=0
systemctl --user is-active --quiet nexora-api.service && { WAS=1; systemctl --user stop nexora-api.service; }
rsync -a --exclude secrets.env "$SNAP/data/" "$NX/data/"
rm -f "$NX/data/nexora.db-wal" "$NX/data/nexora.db-shm"
[ -f "$SNAP/dashboard.html" ] && cp -p "$SNAP/dashboard.html" "$NX/dashboard.html"
for D in "$SNAP"/hermes/*/; do
  N="$(basename "$D")"; T="$HERMES"; [ "$N" != default ] && T="$HERMES/profiles/$N"
  [ -d "$T" ] || { echo "skipping $N: that profile no longer exists"; continue; }
  rsync -a --exclude skills "$D" "$T/"
  [ -d "$D/skills" ] && rsync -a "$D/skills/" "$T/skills/"
  # The fact memory is Hermes' own live database: it is restored NEXT to the real one, never over it.
  [ -f "$D/memory_store.db" ] && { cp "$D/memory_store.db" "$T/memory_store.db.restored"; echo "$N: fact memory saved as $T/memory_store.db.restored (stop the gateway and swap it in by hand if you want it live)"; }
done
VAULT="${NEXORA_VAULT:-$HOME/ObsidianVault/Hermes}"
[ -d "$SNAP/vault" ] && { mkdir -p "$VAULT"; rsync -a "$SNAP/vault/" "$VAULT/"; }
# The other companies: each one goes back into its own folder under the companies root, never into another's.
COMPANIES="${NEXORA_COMPANIES:-$HOME/nexora-companies}"
[ -f "$SNAP/companies.json" ] && [ ! -f "$COMPANIES/companies.json" ] && { mkdir -p "$COMPANIES"; cp -p "$SNAP/companies.json" "$COMPANIES/companies.json"; }
for C in "$SNAP"/companies/*/; do
  [ -d "$C" ] || continue
  SLUG="$(basename "$C")"; T="$COMPANIES/$SLUG"
  case "$SLUG" in *[!a-z0-9-]*|"") continue;; esac
  [ -d "$T" ] || { echo "skipping company $SLUG: it is not in $COMPANIES any more"; continue; }
  mkdir -p "$T/data" "$T/vault"
  rsync -a --exclude secrets.env "$C/data/" "$T/data/"; rm -f "$T/data/nexora.db-wal" "$T/data/nexora.db-shm"
  for D in "$C"/hermes/*/; do
    N="$(basename "$D")"; H="$T/hermes"; [ "$N" != default ] && H="$T/hermes/profiles/$N"
    [ -d "$H" ] || { echo "skipping $SLUG/$N: that profile no longer exists"; continue; }
    rsync -a --exclude skills "$D" "$H/"
    [ -d "$D/skills" ] && rsync -a "$D/skills/" "$H/skills/"
    [ -f "$D/memory_store.db" ] && { cp "$D/memory_store.db" "$H/memory_store.db.restored"; echo "$SLUG/$N: fact memory saved as $H/memory_store.db.restored"; }
  done
  [ -d "$C/vault" ] && rsync -a "$C/vault/" "$T/vault/"
  echo "company $SLUG restored"
done
[ "$WAS" = 1 ] && systemctl --user start nexora-api.service
echo "Restored."
