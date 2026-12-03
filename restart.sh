#!/bin/bash
# The one way to restart NEXORA. One process serves the page and the API, so there is
# nothing to forget and no half to leave dead while reporting success.
set -u
PORT="${1:-8800}"
UNIT=nexora-api.service

owner_pid() { ss -ltnp "sport = :$PORT" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2; }

OLD="$(owner_pid)"
if [ -n "$OLD" ]; then
  # Decide HOW to stop it from what it is. Killing a unit's pid is out-of-band
  # meddling that fights Restart=always, so a unit's process is stopped as a unit.
  if grep -q "$UNIT" "/proc/$OLD/cgroup" 2>/dev/null; then
    echo "port $PORT is owned by $UNIT (pid $OLD): stopping the unit"
    systemctl --user stop "$UNIT"
  else
    echo "port $PORT is held by a stray process (pid $OLD): killing it"
    kill "$OLD"
    sleep 1
    kill -0 "$OLD" 2>/dev/null && kill -9 "$OLD"
  fi
  for _ in $(seq 1 30); do [ -z "$(owner_pid)" ] && break; sleep 0.5; done
  if [ -n "$(owner_pid)" ]; then
    echo "FAILED: port $PORT is still held by pid $(owner_pid)" >&2
    exit 1
  fi
else
  echo "nothing was listening on $PORT"
fi

systemctl --user start "$UNIT" || { echo "FAILED: systemctl could not start $UNIT" >&2; exit 1; }

NEW=""
for _ in $(seq 1 30); do NEW="$(owner_pid)"; [ -n "$NEW" ] && break; sleep 0.5; done
[ -n "$NEW" ] || { echo "FAILED: nothing is listening on $PORT after the start" >&2; exit 1; }

# Something answering /api/ping proves only that something is listening. What proves
# the process is NEW is that the port's owner changed, so that is what is compared.
if [ -n "$OLD" ] && [ "$NEW" = "$OLD" ]; then
  echo "FAILED: the port owner is still pid $OLD, so this is not a new process" >&2
  exit 1
fi
curl -fsS "localhost:$PORT/api/ping" >/dev/null || { echo "FAILED: pid $NEW does not answer /api/ping" >&2; exit 1; }
echo "restarted: pid ${OLD:-none} -> $NEW, answering on 127.0.0.1:$PORT"
