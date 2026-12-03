"""Who is running this: the operator's display name, timezone and voice engine."""
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import roster
import store

KEYS = ("display_name", "operator_name", "timezone", "voice_engine", "auto_approve_missions")
WRITABLE = ("display_name", "timezone", "voice_engine", "auto_approve_missions")
ENGINES = ("local", "studio", "both")

# What the crew calls you lives in their files, not ours. USER.md lines usually
# run on past the name, so each pattern stops at the first full stop or section
# mark. "User name:" is what a Hermes USER.md actually says on a real install.
_NAME_RES = [re.compile(p, re.I) for p in (
    r"\*\*Name:\*\*\s*([^.\n§]+)",
    r"User's name is\s+([^.\n§]+)",
    r"User name:\s*([^.\n§]+)",
    r"Owner:\s*([^.\n§]+)",
)]


def _find_name(text):
    for rx in _NAME_RES:
        m = rx.search(text)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def operator_name():
    for path in (roster.HERMES / "memories" / "USER.md", roster.HERMES / "SOUL.md"):
        n = _find_name(roster._read(path))
        if n:
            return n
    return store.settings()["operator_name"]  # the system user store.py defaulted to


def current():
    s = store.settings()
    s["operator_name"] = operator_name()
    return s


def register(route, ApiError):
    @route("GET", "/api/settings")
    def get_settings(req, query, body):
        return {"settings": current()}

    @route("POST", "/api/settings")
    def post_settings(req, query, body):
        # The page sends {settings: {...}}; a bare object is accepted too.
        changes = body.get("settings", body) if isinstance(body.get("settings", body), dict) else None
        if changes is None:
            raise ApiError(400, "settings must be an object")
        if "operator_name" in changes:
            raise ApiError(400, "operator_name is read only: it is what the crew calls you "
                                "and it lives in their files")
        unknown = [k for k in changes if k not in WRITABLE]
        if unknown:
            raise ApiError(400, "Unknown setting: " + ", ".join(sorted(unknown)))
        clean = {}
        if "display_name" in changes:
            v = changes["display_name"]
            v = v.strip() if isinstance(v, str) else None
            if v is None:
                raise ApiError(400, "display_name must be text")
            if len(v) > 24:
                # Rejected rather than truncated: the header is built for a first name.
                raise ApiError(400, "display_name is limited to 24 characters (got %d)" % len(v))
            clean["display_name"] = v
        if "timezone" in changes:
            v = changes["timezone"]
            try:
                ZoneInfo(v)
            except (ZoneInfoNotFoundError, ValueError, TypeError, OSError):
                raise ApiError(400, "Unknown timezone: %r" % (v,))
            clean["timezone"] = v
        if "voice_engine" in changes:
            if changes["voice_engine"] not in ENGINES:
                raise ApiError(400, "voice_engine must be one of: " + ", ".join(ENGINES))
            clean["voice_engine"] = changes["voice_engine"]
        if "auto_approve_missions" in changes:
            if changes["auto_approve_missions"] not in ("0", "1", 0, 1, True, False):
                raise ApiError(400, "auto_approve_missions must be on or off")
            clean["auto_approve_missions"] = "1" if changes["auto_approve_missions"] in ("1", 1, True) else "0"
        if clean:
            store.save_settings(clean)
            store.audit("operator", "settings.save", clean)
            roster.invalidate()
        return {"settings": current()}
