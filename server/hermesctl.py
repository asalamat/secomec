"""The one guarded way to run the hermes command.

A fixed list of allowed verbs, arguments checked against a strict pattern, a
list passed to subprocess and never a shell string. Anything that creates,
changes or removes an agent, a card or a cron job goes through here.
"""
import os
import re
import subprocess
from pathlib import Path

import chat
import company

ALLOWED = {
    ("kanban", "create"), ("kanban", "reclaim"), ("kanban", "assign"),
    ("kanban", "archive"), ("kanban", "link"),
    ("cron", "pause"), ("cron", "resume"), ("cron", "run"), ("cron", "remove"),
    ("profile", "create"), ("profile", "delete"), ("profile", "describe"), ("profile", "list"),
}
FLAGS = {"--assignee", "--parent", "--max-runtime", "--max-retries", "--created-by", "--json", "--body-file",
         "--text", "--clone", "--description", "--priority", "--triage", "-y", "--reason",
         "--no-alias", "--workspace"}
ARG_RE = re.compile(r"^[A-Za-z0-9_.,:@/+=\- ]{1,200}$")
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class Text(str):
    """Free text for a flag's value: sanitised and length capped rather than
    pattern matched, and never allowed to look like a flag."""


class CtlError(RuntimeError):
    pass


def _check(args):
    if len(args) < 2 or (args[0], args[1]) not in ALLOWED:
        raise CtlError("hermes verb not allowed: %s" % " ".join(map(str, args[:2])))
    out = []
    for a in args:
        if isinstance(a, Text):
            v = re.sub(r"[\x00-\x1f\x7f]+", " ", str(a)).strip()[:400]
            if v.startswith("-"):
                v = "_" + v
            out.append(v)
            continue
        if a == "-":  # stdin marker for --body-file
            out.append(a)
            continue
        if a.startswith("-"):
            if a not in FLAGS:
                raise CtlError("flag not allowed: %s" % a)
        elif not ARG_RE.match(a):
            raise CtlError("argument rejected: %r" % a[:40])
        out.append(a)
    return out


def run(args, profile=None, input=None, timeout=60):
    """Returns (returncode, stdout, stderr)."""
    argv = _check(list(args))
    exe = chat.hermes_bin()
    if not exe:
        raise CtlError("hermes was not found in /usr/local/bin, ~/.local/bin or /usr/bin")
    cmd = [exe]
    if profile and profile != "default":
        if not PROFILE_RE.match(profile):
            raise CtlError("invalid profile name")
        cmd += ["-p", profile]
    cmd += argv
    try:
        p = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout,
                           cwd=str(Path.home()), env=company.env())
    except subprocess.TimeoutExpired:
        raise CtlError("hermes %s timed out after %ds" % (" ".join(argv[:2]), timeout))
    return p.returncode, chat._ANSI.sub("", p.stdout), chat._ANSI.sub("", p.stderr)
