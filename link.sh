#!/usr/bin/env bash
# NEXORA one-tap sign-in link (P43). Prints a URL that, opened in any browser,
# authenticates and plants the HttpOnly cookie that keeps the device signed in —
# one tap, not single-use. The token comes from NEXORA_TOKEN or ~/nexora/.nexora-secrets
# (owner-only, 0600). It is never read from the database and never written to a log:
# only to stdout, which is the point — this is the string a person opens on a phone.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST="${NEXORA_HOST:-127.0.0.1}"
PORT="${NEXORA_PORT:-8800}"

token="${NEXORA_TOKEN:-}"
if [ -z "$token" ] && [ -f "$HERE/.nexora-secrets" ]; then
  token="$(head -n1 "$HERE/.nexora-secrets" | tr -d '[:space:]')"
fi

if [ -z "$token" ]; then
  echo "no token found: set NEXORA_TOKEN or create $HERE/.nexora-secrets (chmod 600)" >&2
  exit 1
fi

echo "http://$HOST:$PORT/?k=$token"
