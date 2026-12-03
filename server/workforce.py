"""The workforce: hire, rename and let go of agents, and keep their team lists in sync."""
import json
import os
import re
import shutil
import tarfile
import time
from pathlib import Path

import chat
import files
import hermesctl
import roles_seed
import roster
import settings
import store

ROLES_FILE = store.DATA / "roles.json"
ARCHIVE = store.DATA / "archive"
SYNC_FILE = store.DATA / "team-sync.json"
NAME_RE = re.compile(r"^[A-Za-z0-9 _-]{2,40}$")
RENAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,22}[A-Za-z0-9](?: [A-Za-z0-9_-]{1,23}){0,2}$")
SHORT_RE = re.compile(r"^[A-Za-z]{2,16}$")
# A second profile holding the owner's Telegram token makes the gateway refuse
# "the duplicate" on every start, so platform credentials never travel.
PLATFORM_PREFIXES = ("TELEGRAM_", "DISCORD_", "SLACK_", "WHATSAPP_", "SIGNAL_", "MATRIX_", "MATTERMOST_",
                     "TWILIO_", "BLUEBUBBLES_", "DINGTALK_", "FEISHU_", "WECOM_", "WEIXIN_", "QQ_", "GATEWAY_",
                     "SMS_", "EMAIL_", "HASS_", "HOMEASSISTANT_")
NEVER_ARCHIVED = {"auth.json", ".env", "secrets.env"}

RULES = (
    "## Operating rules\n\n"
    "- On any task with more than one step, send a short status line before each step: [Agent]: Step X of Y - what you are doing now.\n"
    "- Show the owner your plan before you act on it. When you are working a mission card there is no one to ask, so follow the card's brief instead.\n"
    "- Keep replies short and clear. Lead with the decision the owner needs to make. Label options 1, 2, 3. Never open with \"Great question\", \"Certainly\" or \"Absolutely\".\n"
    "- Never fabricate a result. If something failed, say so plainly.\n"
    "- When a command is denied or needs privileges you do not have, do not retry and do not look for a workaround: stop, give the owner the ONE exact command to run, wait for \"done\", then verify the result yourself.\n"
    "- Never bind anything to 0.0.0.0: every service listens on 127.0.0.1 only.\n"
    "- Never spend money, buy anything or commit the owner to anything without their explicit approval.\n"
    "- Never paste the owner's name, files or anything from this machine into an external service or third-party tool.\n"
    "- Your own state lives under ~/.hermes and is yours. The dashboard reads it and never writes to it, except the files a person is meant to edit.\n\n")

# An absolute path and a ready-made command: "~" does not resolve reliably inside an
# agent's shell (a test run wrote to ~/.hermes/data and left $(date) unexpanded).
def habits():
    return (
    "## Habits\n\n"
    "- After finishing any piece of real work, append exactly one line to the activity log by running this shell command, "
    "with your own name and a short description filled in: "
    "echo \"$(date -u +%Y-%m-%dT%H:%M:%SZ) | YOURNAME | what was done | how long it took\" >> " + str(store.DATA / "activity.log") + "\n"
    "- When something is outside your job, do not attempt it. Answer in one line naming the teammate who should do it.\n")

# -- library ---------------------------------------------------------------------
def _load_library():
    owner = settings.operator_name()
    data = {"roles": [], "presets_filled": False}
    try:
        data = json.loads(ROLES_FILE.read_text())
    except (OSError, ValueError):
        try:
            legacy = json.loads((store.DATA / "role-library.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            legacy = {}
        data["roles"] = [
            {**role, "soul": role.get("soul") or role.get("directions", "")}
            for role in legacy.get("roles", [])
        ]
    if not data.get("presets_filled"):
        have = {r["id"] for r in data["roles"]}
        # Roles already in the file are kept; only the missing presets are added.
        data["roles"] += [r for r in roles_seed.seed(owner) if r["id"] not in have]
        data["presets_filled"] = True
        ROLES_FILE.parent.mkdir(parents=True, exist_ok=True)
        ROLES_FILE.write_text(json.dumps(data, indent=1))
    return data["roles"]


def library():
    owner = settings.operator_name()
    roles = []
    for r in _load_library():
        r = dict(r)
        r["soul"] = r.get("soul", "").replace("{owner}", owner)
        roles.append(r)
    templates = [{"slug": r["id"], "role": r["name"], "short": re.split(r"\s+", r["name"])[0][:16],
                  "directions": r["soul"], "description": r.get("description", ""),
                  "category": r.get("category", ""), "model": r.get("model", "")} for r in roles]
    return roles, templates


# -- team section ----------------------------------------------------------------
def team_block(agents, role_overrides=None):
    role_overrides = role_overrides or {}
    lines = ["## The team", ""]
    for a in agents:
        role = role_overrides.get(a["profile"]) or a["role"] or "A Hermes agent on this crew."
        lines.append("- %s (%s): %s" % (a["short"], a["profile"], role.replace("\n", " ")))
    lines += ["", "When a request is not yours, do not attempt it: answer in one line naming the teammate who should do it.", ""]
    return "\n".join(lines)


def _replace_team(text, block):
    lines = text.splitlines()
    out, i, done = [], 0, False
    while i < len(lines):
        if re.match(r"^#+\s*The team\b", lines[i], re.I):
            i += 1
            while i < len(lines) and not re.match(r"^#+\s", lines[i]):
                i += 1
            out += block.rstrip("\n").split("\n") + [""]
            done = True
            continue
        out.append(lines[i])
        i += 1
    text = "\n".join(out).rstrip("\n")
    if not done:
        text += "\n\n" + block.rstrip("\n")
    return text + "\n"


def _norm(lines):
    return [l.strip() for l in lines if l.strip()]


def _team_in_sync(profile, block):
    have = _norm(roster.team_section(roster._read(roster._home(profile) / "SOUL.md")))
    want = _norm(block.split("\n")[1:])
    return have == want


def team_sync(role_overrides=None):
    agents = roster.roster(force=True)["agents"]
    block = team_block(agents, role_overrides)
    changed = 0
    for a in agents:
        p = roster._home(a["profile"]) / "SOUL.md"
        text = roster._read(p)
        if not text:
            continue
        new = _replace_team(text, block)
        if new != text:
            files.save(a["profile"], "SOUL.md", new)
            changed += 1
    SYNC_FILE.parent.mkdir(parents=True, exist_ok=True)
    SYNC_FILE.write_text(json.dumps({"at": time.time()}))
    roster.invalidate()
    return changed


# -- login ------------------------------------------------------------------------
def _env_assignments(text):
    return [l for l in text.splitlines() if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", l)]


def copy_login(profile):
    """A new profile cannot answer a single turn without the login. Decided from
    what is on disk, not from the flag used to create it. copy2/chmod keep 0600:
    copyfile lands 0644 and leaves the credentials readable by anyone on the box."""
    src, dst = roster._home("default"), roster._home(profile)
    copied = []
    for name in ("auth.json", "config.yaml"):
        if (src / name).exists() and not (dst / name).exists():
            shutil.copy2(src / name, dst / name)
            os.chmod(dst / name, 0o600)
            copied.append(name)
    if (src / ".env").exists():
        # --clone copies .env WITH the platform tokens on some versions, so it is
        # always rewritten from the default's, minus those lines.
        keep = [l for l in (src / ".env").read_text(errors="replace").splitlines()
                if not l.strip().upper().startswith(PLATFORM_PREFIXES)]
        want = "\n".join(keep) + "\n"
        cur = (dst / ".env").read_text(errors="replace") if (dst / ".env").exists() else None
        if cur != want:
            fd = os.open(dst / ".env", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(want)
            os.chmod(dst / ".env", 0o600)
            copied.append(".env")
    return copied


def _scrub_deleted(profile):
    """hermes profile delete parks a copy under profiles/.deleted: a folder on
    some versions, a plain marker file on others."""
    d = roster.HERMES / "profiles" / ".deleted"
    if d.exists():
        for p in d.iterdir():
            if p.name == profile or p.name.startswith(profile + "."):
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    left = roster.HERMES / "profiles" / profile
    if left.exists():
        shutil.rmtree(left, ignore_errors=True)
    roster.forget_code(profile)
    roster.invalidate()


def _title(name):
    return " ".join(w.capitalize() for w in re.split(r"\s+", name.strip()) if w)


def register(route, ApiError):
    @route("GET", "/api/workforce/library")
    def get_library(req, query, body):
        roles, templates = library()
        return {"roles": roles, "templates": templates}

    @route("POST", "/api/workforce/deploy")
    def deploy(req, query, body):
        t0 = time.time()
        name = body.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name.strip()):
            raise ApiError(400, "name must be 2 to 40 letters, digits, spaces, - or _")
        name = name.strip()
        title = _title(name)
        short = (body.get("short") or re.split(r"\s+", title)[0]).strip()
        if not SHORT_RE.match(short):
            raise ApiError(400, "short must be 2 to 16 letters")
        profile = body.get("profile") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if not isinstance(profile, str):
            raise ApiError(400, "profile must be text")
        if not hermesctl.PROFILE_RE.match(profile or "-"):
            raise ApiError(400, "that name cannot become a profile name")
        existing = roster.roster(force=True)["agents"]
        if any(a["profile"] == profile or a["name"].lower() == (title + " Agent").lower() or a["short"].lower() == title.lower()
               for a in existing):
            raise ApiError(409, "An agent with that name already exists")
        roles, _ = library()
        role = next((r for r in roles if r["id"] == body.get("template")), None)
        directions = body.get("directions") or (role["soul"].replace("{owner}", settings.operator_name()) if role else "")
        if not isinstance(directions, str) or not directions.strip():
            raise ApiError(400, "Pick a role or write directions")
        description = str(body.get("description") or (role["description"] if role else directions.strip().splitlines()[0]))[:200]
        model = body.get("model") or (role or {}).get("model") or ""

        created = False
        try:
            rc, out, err = hermesctl.run(["profile", "create", profile, "--clone", "--no-alias"], timeout=120)
            if rc != 0:
                raise RuntimeError((err or out).strip()[-300:] or "hermes profile create failed")
            created = True
            # The code is recorded from the name we were GIVEN, in this same call:
            # --clone copies the orchestrator's SOUL, so for a moment the profile is
            # called EXECUTOR on disk, and the roster would freeze that code for ever.
            code = roster.set_code(profile, title)
            hermesctl.run(["profile", "describe", profile, "--text", hermesctl.Text(description)])
            copy_login(profile)
            agents_now = roster.roster(force=True)["agents"]
            me = {"short": title, "profile": profile, "role": description, "name": title + " Agent"}
            core = re.sub(r"(?ms)^#+\s*The team\b.*?(?=^#+\s|\Z)", "", directions).strip()
            core = re.sub(r"(?m)^Your name is .*\n+", "", core, count=1)
            soul = "Your name is %s.\n\n%s\n\n%s\n%s" % (title, core, team_block([a for a in agents_now if a["profile"] != profile] + [me]), (RULES + habits()).replace("~/.hermes", str(roster.HERMES)))
            files.save(profile, "SOUL.md", soul)
            if model:
                files.set_model(profile, model)
            roster.invalidate()
            try:
                reply, _ = chat.ask(code, "Reply with the single word: ready")
            except RuntimeError as e:
                raise RuntimeError("The new agent could not answer a turn: %s" % e)
            team_sync()
        except Exception as e:
            # Never leave half an agent.
            if created:
                try:
                    hermesctl.run(["profile", "delete", profile, "-y"], timeout=120)
                except hermesctl.CtlError:
                    pass
            _scrub_deleted(profile)
            if isinstance(e, ApiError):
                raise
            raise ApiError(500, "Hiring failed and was rolled back: %s" % e)
        store.audit("operator", "workforce.deploy", {"role": (role or {}).get("id") or "custom", "name": title, "model": model})
        agent = roster.by_code(code, force=True)
        return {"agent": agent, "seconds": round(time.time() - t0, 1)}

    @route("POST", "/api/workforce/remove")
    def remove(req, query, body):
        a = roster.by_code(body.get("code")) if isinstance(body.get("code"), str) else None
        if not a:
            raise ApiError(404, "No such agent")
        if a["profile"] == "default":
            raise ApiError(400, "The default agent is the orchestrator and cannot be removed")
        confirm = str(body.get("confirm") or "").strip().lower()
        if confirm not in (a["short"].lower(), a["name"].lower()):  # a typo removes nothing
            raise ApiError(400, "Type the agent's name to confirm: %s" % a["short"])
        profile, home = a["profile"], roster._home(a["profile"])
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        dest = ARCHIVE / ("%s-%s.tar.gz" % (profile, time.strftime("%Y%m%d-%H%M%S")))
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            tar.add(home, arcname=profile, filter=lambda ti: None if os.path.basename(ti.name) in NEVER_ARCHIVED else ti)
        os.chmod(dest, 0o600)
        rc, out, err = hermesctl.run(["profile", "delete", profile, "-y"], timeout=120)
        if rc != 0:
            raise ApiError(500, "hermes could not remove the profile: %s" % ((err or out).strip()[-300:]))
        _scrub_deleted(profile)
        survivors = [p.name for p in home.glob("*")] if home.exists() else []
        if survivors:
            raise ApiError(500, "The profile was archived to %s but some files survived the delete: %s"
                           % (dest, ", ".join(survivors[:5])))
        try:
            team_sync()
        except Exception:
            pass
        store.audit("operator", "workforce.remove", {"code": body["code"], "archive": str(dest)})
        return {"archive": str(dest)}

    @route("POST", "/api/workforce/rename")
    def rename(req, query, body):
        a = roster.by_code(body.get("code")) if isinstance(body.get("code"), str) else None
        if not a:
            raise ApiError(404, "No such agent")
        new = str(body.get("name") or "").strip()
        if not RENAME_RE.match(new) or not 2 <= len(new) <= 24:
            raise ApiError(400, "A name is up to three words, 2 to 24 letters, digits, spaces, - or _, starting with a letter")
        title = _title(new)
        for o in roster.roster()["agents"]:
            if o["code"] != a["code"] and o["short"].lower() == title.lower():
                raise ApiError(409, "Another agent already has that name")
        profile = a["profile"]
        soul_p = roster._home(profile) / "SOUL.md"
        text = roster._read(soul_p)
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        (ARCHIVE / ("%s-SOUL-%s.md" % (profile, time.strftime("%Y%m%d-%H%M%S")))).write_text(text)
        lines = text.splitlines()
        line = "Your name is %s." % title
        for i, l in enumerate(lines[:15]):
            if re.match(r"^\s*Your name is\b", l, re.I):
                lines[i] = line
                break
        else:
            at = 0
            while at < len(lines) and re.match(r"^\s*(<!--|#)", lines[at]):
                at += 1
            lines[at:at] = [line, ""]
        files.save(profile, "SOUL.md", "\n".join(lines).rstrip("\n") + "\n")
        # The describe text keeps the role, so kanban routing still has a sentence to read.
        hermesctl.run(["profile", "describe", profile, "--text", hermesctl.Text(("%s: %s" % (title, a["role"]))[:200])])
        roster.invalidate()
        team_sync({profile: a["role"]})
        store.audit("operator", "workforce.rename", {"code": a["code"], "name": title})
        return {"agent": roster.by_code(a["code"], force=True)}

    @route("GET", "/api/workforce/team")
    def team(req, query, body):
        agents = roster.roster(force=True)["agents"]
        block = team_block(agents)
        rows = [{"code": a["code"], "name": a["name"], "in_sync": _team_in_sync(a["profile"], block)} for a in agents]
        try:
            at = json.loads(SYNC_FILE.read_text()).get("at")
        except (OSError, ValueError):
            at = None
        return {"in_sync": all(r["in_sync"] for r in rows), "synced_at": at, "agents": rows}

    @route("POST", "/api/workforce/team/sync")
    def sync(req, query, body):
        n = team_sync()
        store.audit("operator", "workforce.team_sync", {"changed": n})
        return {"changed": n}
