"""settings.py — the four settings the page shows under Settings.

The set is closed on purpose: timezone, display_name, voice_engine, and
the read-only operator_name. A POST changes only the keys it names; an
unknown key is a 400, not a silent ignore, because the page would
otherwise believe it saved what it sent.

operator_name is the name the crew calls the operator. It belongs in
the crew's own files, so this module reads it from the HOST install —
memories/USER.md first, then SOUL.md — and falls back to the system
user store.py already seeded. Whatever is found overrides the
fallback, so there is one answer and not two.
"""

import glob
import os
import re
from pathlib import Path

import store

# Same host resolution as roster.py: $HERMES_HOME when set, ~/.hermes
# otherwise — the two modules must never disagree about whose files
# these are.
HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))

# The three keys a POST may change...
WRITABLE = ("timezone", "display_name", "voice_engine")
# ...and the one that is named here so a POST gets "read-only" instead
# of the more confusing "unknown setting".
READ_ONLY = ("operator_name",)
VOICE_ENGINES = ("local", "studio", "both")

# The dashboard header is built for a first name; over this length
# overflows it on every page, so the excess is rejected with the limit
# stated rather than cropped silently.
DISPLAY_NAME_LIMIT = 24

# The line in the crew's files usually runs on past the name
# ("Ali — Sr System Admin; ..."), so each capture stops at the first
# full stop.
_NAME_PATTERNS = (
    re.compile(r"\*\*Name:\*\*\s*(.+)"),
    re.compile(r"User'?s name is\s+(.+)"),
    re.compile(r"Owner:\s*(.+)"),
)

# zoneinfo has no zone database on this platform out of the box: Windows
# wants the tzdata package, which the build rules forbid. Point zoneinfo —
# through its documented PYTHONTZPATH hook, so the check still *is*
# "a zone Python's zoneinfo knows" — at the IANA tree that ships on the
# machine. On a normal host bare ZoneInfo already works and the search
# below only ever confirms what the platform says. The probe file proves
# a candidate directory is a real zone database, not merely present.
_TZ_PROBE = "America/Toronto"


def _tz_root_patterns():
    # the IANA tree that ships with this machine lives under the host
    # install ($HERMES_HOME); ~/.hermes is the portable spelling
    bases = []
    for base in (os.environ.get("HERMES_HOME"), str(Path.home() / ".hermes")):
        if base and base not in bases:
            bases.append(base)
    patterns = [
        str(Path(base) / "tools" / "git-*" / "ucrt64" / "share" / "zoneinfo")
        for base in bases
    ]
    patterns += ["/usr/share/zoneinfo", "/usr/lib/zoneinfo"]
    return patterns


def _install_tz_root():
    # zoneinfo's C implementation fixes its root directory at import time —
    # the moment `from zoneinfo import ZoneInfo` runs — and ignores any env
    # change made after that, so the tree must be on PYTHONTZPATH BEFORE the
    # import below, in this order. setdefault leaves an operator-provided
    # tree intact.
    for pattern in _tz_root_patterns():
        for hit in sorted(glob.glob(pattern), reverse=True):
            if (Path(hit) / _TZ_PROBE).is_file():
                os.environ.setdefault("PYTHONTZPATH", hit)
                return


_install_tz_root()

# import position is deliberate and load-bearing: only after _install_tz_root
from zoneinfo import ZoneInfo


def _knows_zone(zone):
    try:
        ZoneInfo(zone)
        return True
    except Exception:
        return False


def _name_from_file(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        for pattern in _NAME_PATTERNS:
            m = pattern.search(line)
            if m:
                name = m.group(1).split(".", 1)[0].strip()
                if name:
                    return name
    return None


def operator_name():
    # the crew's own files first, in the order the spec gives; the
    # system user is the fallback store.py already seeded, so no other
    # guess may exist
    found = (
        _name_from_file(HERMES / "memories" / "USER.md")
        or _name_from_file(HERMES / "SOUL.md")
    )
    return found or store.settings()["operator_name"]


def full_settings():
    out = store.settings()
    out["operator_name"] = operator_name()
    return out


def register(route, ApiError):

    def _validate(key, value):
        # every key is validated before anything is written, so a 400 on
        # the third key cannot leave the first two half-saved
        if key == "display_name":
            if not isinstance(value, str):
                raise ApiError(400, "display_name must be a string")
            name = value.strip()
            if len(name) > DISPLAY_NAME_LIMIT:
                raise ApiError(
                    400,
                    f"display_name is {len(name)} characters; the limit is {DISPLAY_NAME_LIMIT}",
                )
            return name
        if key == "timezone":
            if not isinstance(value, str) or not _knows_zone(value):
                raise ApiError(
                    400, f"timezone {value!r} is not a zone Python's zoneinfo knows"
                )
            return value
        # voice_engine
        if value not in VOICE_ENGINES:
            raise ApiError(400, "voice_engine must be one of: local, studio, both")
        return value

    @route("GET", "/api/settings")
    def get_settings(req, query, body):
        return {"settings": full_settings()}

    @route("POST", "/api/settings")
    def post_settings(req, query, body):
        payload = body if body is not None else {}
        if not isinstance(payload, dict):
            raise ApiError(400, "body must be a JSON object")
        # the page wraps the partial as {settings: {...}}; a bare object
        # is just as welcome
        if isinstance(payload.get("settings"), dict):
            payload = payload["settings"]
        changes = {}
        for key, value in payload.items():
            if key in READ_ONLY:
                raise ApiError(
                    400,
                    "operator_name is read-only here: it lives in the crew's files, not ours",
                )
            if key not in WRITABLE:
                raise ApiError(400, f"unknown setting: {key}")
            changes[key] = value
        if not changes:
            # nothing given: nothing saved, and no audit row for a no-op
            return {"settings": full_settings()}
        validated = {key: _validate(key, value) for key, value in changes.items()}
        store.save_settings(validated)
        store.audit("operator", "settings.update", {"keys": sorted(validated)})
        return {"settings": full_settings()}
