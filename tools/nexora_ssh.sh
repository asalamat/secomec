#!/usr/bin/env bash
# Password-authenticated SSH for a Vault-authorized session on Git Bash.
# Usage: printf '%s\n' "$vault_password" | bash nexora_ssh.sh HOST USER "COMMAND"
# The password is read from stdin, never from an argument. Host keys must already
# be trusted in the user's OpenSSH known_hosts file.
set -euo pipefail

HOST="${1:?usage: nexora_ssh.sh <host> <user> <command>}"
USER="${2:?}"
CMD="${3:?}"

PASSWORD=""
IFS= read -r PASSWORD || [[ -n "$PASSWORD" ]] || { echo "Vault password was not provided on stdin." >&2; exit 2; }
[[ -n "$PASSWORD" ]] || { echo "Vault password was empty." >&2; exit 2; }

ASKPASS="$(mktemp "${TMPDIR:-/tmp}/nexora-askpass.XXXXXX.bat")"
SECRET_FILE="$(mktemp "${TMPDIR:-/tmp}/nexora-secret.XXXXXX")"
cleanup() {
  unset PASSWORD
  rm -f -- "$ASKPASS" "$SECRET_FILE"
}
trap cleanup EXIT HUP INT TERM
chmod 600 "$ASKPASS" "$SECRET_FILE"
printf '%s\n' "$PASSWORD" > "$SECRET_FILE"
unset PASSWORD

cat > "$ASKPASS" <<'ASKPASS_EOF'
@echo off
type "%SOCOMEC_SSH_SECRET_FILE%"
ASKPASS_EOF

if command -v cygpath >/dev/null 2>&1; then
  ASKPASS_PATH="$(cygpath -w "$ASKPASS")"
  SECRET_PATH="$(cygpath -w "$SECRET_FILE")"
else
  ASKPASS_PATH="$ASKPASS"
  SECRET_PATH="$SECRET_FILE"
fi

SOCOMEC_SSH_SECRET_FILE="$SECRET_PATH" \
SSH_ASKPASS="$ASKPASS_PATH" \
SSH_ASKPASS_REQUIRE=force \
DISPLAY=:0 \
ssh -o StrictHostKeyChecking=yes \
    -o BatchMode=no \
    -o NumberOfPasswordPrompts=1 \
    -o ConnectTimeout=8 \
    "${USER}@${HOST}" "$CMD"
