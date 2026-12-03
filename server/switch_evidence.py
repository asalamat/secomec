"""Read approved evidence from the registered switch using a dedicated SSH identity."""

import os
import re
import subprocess
from pathlib import Path

import company


SWITCH = "10.17.102.192"
CHECKS = (
    ("show vlan", ({"vlan"}, {"name"})),
    ("show interface brief", ({"port", "interface"}, {"status", "link"})),
)
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class CollectionError(RuntimeError):
    pass


def applies(target):
    return company.current_slug() == company.MAIN and target.strip() == SWITCH


def setting(name):
    value = os.environ.get(name)
    if value or os.name != "nt":
        return value
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    return value if isinstance(value, str) else None


def collect(target):
    if not applies(target):
        return None
    args = evidence_ssh_args()
    return "\n\n".join(f"{command}\n{read_table(args, command, headings)}" for command, headings in CHECKS)


def evidence_ssh_args():
    key = setting("SOCOMEC_SWITCH_READONLY_KEY")
    username = setting("SOCOMEC_SWITCH_READONLY_USER")
    if not key or not username or not ACCOUNT.fullmatch(username):
        raise CollectionError("The SOCOMEC server needs a dedicated read-only SSH account and key for this switch.")
    return ssh_args(username, key)


def ssh_args(username, key, *, tty=False):
    identity = Path(key).expanduser()
    known_hosts = Path.home() / ".ssh" / "known_hosts"
    ssh = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
    if not identity.is_absolute() or not identity.is_file() or not known_hosts.is_file() or not ssh.is_file():
        raise CollectionError("The SSH client, identity, or verified host-key file is missing.")
    return [
        str(ssh), "-F", "none", "-tt" if tty else "-T", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=none",
        "-o", f'UserKnownHostsFile="{known_hosts.as_posix()}"', "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=8", "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
        "-o", "PermitLocalCommand=no", "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no", "-i", str(identity), "-l", username, SWITCH,
    ]


def read_table(args, command, headings):
    try:
        result = subprocess.run([*args, command], stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=20, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CollectionError("The switch did not reply to the read-only SSH check in time.") from exc
    except OSError as exc:
        raise CollectionError("The read-only SSH client could not start.") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace").lower()
        if "host key" in error or "identification has changed" in error:
            raise CollectionError("The switch SSH host key could not be verified.")
        if "permission denied" in error or "authentication" in error:
            raise CollectionError("The switch rejected the configured read-only SSH identity.")
        raise CollectionError("The read-only SSH command failed.")
    output = result.stdout.decode("utf-8", "replace")
    lines = output.splitlines()
    header = next((index for index, line in enumerate(lines)
                   if all(group.intersection(line.lower().split()) for group in headings)), None)
    if len(output) > 100_000 or header is None:
        raise CollectionError("The switch did not return the expected status table.")
    return "\n".join(lines[header:]).strip()
