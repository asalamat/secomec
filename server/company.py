"""Companies: each one is a separate Hermes home, NEXORA database and vault folder.

Nothing is shared between companies, so an agent's memory (SOUL, memories/, memory_store.db, skills,
sessions, kanban) cannot leak into another company. The first company, "main", is the setup that
existed before companies did: its paths are the old ones and nothing moves. A new company lives in
<root>/<slug>/{hermes,data,vault}.

Which company a request belongs to is decided once, in server.py, and held in a context variable.
Modules keep their old module level names (store.DATA, roster.HERMES, vault.VAULT) as LazyPath
objects that resolve against the current company each time they are used.
"""
import contextvars
import json
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(os.environ.get("NEXORA_COMPANIES") or Path.home() / "nexora-companies")
REGISTRY = ROOT / "companies.json"
MAIN = "main"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
RESERVED = {"main", "companies", "default", "profiles", "data", "hermes", "vault"}
COOKIE = "nexora_company"
MESSAGING = re.compile(rb"^\s*(?:export\s+)?(?:TELEGRAM|DISCORD|SLACK|WHATSAPP|WEIXIN|WECOM|FEISHU|DINGTALK|YUANBAO|SIGNAL|MATRIX|MATTERMOST|EMAIL|SMTP|IMAP|SMS|TWILIO)_", re.I)

_cur = contextvars.ContextVar("nexora_company", default=MAIN)
_lock = threading.RLock()
_cache = {"mtime": None, "val": None}


class CompanyError(ValueError):
    pass


# -- registry -----------------------------------------------------------------
def _legacy():
    """The pre-company setup, as the first company. The env names are the ones the code has always read."""
    from store import LEGACY_DATA  # late: store imports this module for LazyPath
    default_hermes = Path.home() / ".hermes"
    if os.name == "nt":
        windows_home = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "hermes"
        if windows_home.is_dir():
            default_hermes = windows_home
    return {"slug": MAIN, "name": "Main", "created_at": 0, "archived": False,
            "hermes": str(Path(os.environ.get("HERMES_HOME") or default_hermes)),
            "data": str(LEGACY_DATA),
            "vault": str(os.environ.get("NEXORA_VAULT") or Path.home() / "ObsidianVault" / "Hermes")}


def _read():
    try:
        st = REGISTRY.stat()
    except OSError:
        return {}
    if _cache["mtime"] == st.st_mtime_ns and _cache["val"] is not None:
        return _cache["val"]
    try:
        val = json.loads(REGISTRY.read_text())
        if not isinstance(val, dict):
            val = {}
    except (OSError, ValueError):
        val = {}
    _cache.update(mtime=st.st_mtime_ns, val=val)
    return val


def _write(reg):
    ROOT.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY.with_name(REGISTRY.name + ".tmp")
    tmp.write_text(json.dumps(reg, indent=1))
    os.replace(tmp, REGISTRY)
    _cache["mtime"] = None


def companies(include_archived=False):
    """Main first, then the rest by creation time. Main is never stored: it always follows the env."""
    reg = _read()
    out = [_legacy()]
    if isinstance(reg.get(MAIN), dict):
        out[0]["name"] = str(reg[MAIN].get("name") or "Main")[:60]
    for slug, rec in sorted(((s, r) for s, r in reg.items() if s != MAIN and isinstance(r, dict)),
                            key=lambda kv: kv[1].get("created_at", 0)):
        base = ROOT / slug
        out.append({"slug": slug, "name": str(rec.get("name") or slug)[:60], "created_at": rec.get("created_at", 0),
                    "archived": bool(rec.get("archived")), "kind": str(rec.get("kind") or "general"), "hermes": str(base / "hermes"),
                    "data": str(base / "data"), "vault": str(base / "vault")})
    return [c for c in out if include_archived or not c["archived"]]


def get(slug):
    for c in companies(include_archived=True):
        if c["slug"] == slug:
            return c
    return None


# -- the current company --------------------------------------------------------
def current_slug():
    return _cur.get()


def current():
    return get(_cur.get()) or get(MAIN)


def resolve(slug):
    """A slug from the page, or main when it is empty. Unknown or archived is an error, never a quiet fallback:
    a write that lands in the wrong company is the one failure this module exists to prevent."""
    if not slug:
        return MAIN
    c = get(slug)
    if not c or c["archived"]:
        raise CompanyError("Unknown company: %s" % str(slug)[:40])
    return c["slug"]


@contextmanager
def use(slug):
    tok = _cur.set(slug)
    try:
        yield
    finally:
        _cur.reset(tok)


def spawn(target, *args, **kw):
    """threading.Thread that starts inside the caller's company. A plain Thread starts with main."""
    ctx = contextvars.copy_context()
    return threading.Thread(target=lambda: ctx.run(target, *args), **kw)


def each(fn):
    """Run fn once per company, inside it. For loops that are not tied to a request."""
    for c in companies():
        with use(c["slug"]):
            try:
                fn()
            except Exception:
                import traceback
                traceback.print_exc()


def env():
    """The environment a Hermes subprocess needs to stay inside the current company."""
    c = current()
    e = dict(os.environ)
    if c["slug"] == MAIN:
        return e  # main IS what the environment already says; setting it again would change nothing but risk a different runtime
    e["HERMES_HOME"] = c["hermes"]
    e["NEXORA_DATA"] = c["data"]
    e["NEXORA_VAULT"] = c["vault"]
    return e


# -- lazy paths -----------------------------------------------------------------
class LazyPath(os.PathLike):
    """Stands in for a Path whose root depends on the current company. `LazyPath("data") / "x"` is
    evaluated again on every use, so a module level constant stays correct after a switch."""

    def __init__(self, kind, parts=()):
        self._kind, self._parts = kind, tuple(parts)

    def _real(self):
        p = Path(current()[self._kind])
        return p.joinpath(*self._parts) if self._parts else p

    def __truediv__(self, other):
        return LazyPath(self._kind, self._parts + (str(other),))

    def __fspath__(self):
        return str(self._real())

    __str__ = __fspath__

    def __repr__(self):
        return "LazyPath(%s)" % self._real()

    def __eq__(self, other):
        return self._real() == (other._real() if isinstance(other, LazyPath) else other)

    def __hash__(self):
        return hash(self._real())

    def __getattr__(self, name):  # exists(), mkdir(), glob(), parent, name ... on the real path
        return getattr(self._real(), name)


# -- creating a company ---------------------------------------------------------
def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32]
    return s


def create(name, slug=None, copy_login_from=None, soul=None):
    """Make the folders and register the company. Hermes builds its own runtime inside the new home the
    first time it runs, so nothing is installed here. copy_login_from is a company slug whose model
    settings and keys (config.yaml, .env, auth.json) are copied: credentials are the one thing a new
    company cannot start without, and copying them is the operator's explicit choice."""
    name = (name or "").strip()
    if not name or len(name) > 60:
        raise CompanyError("Give the company a name of up to 60 characters")
    slug = slug or slugify(name)
    if not SLUG_RE.match(slug) or slug in RESERVED:
        raise CompanyError("The id must be 2-32 characters: lower case letters, digits and hyphens (got %r)" % slug)
    with _lock:
        reg = dict(_read())
        if slug in reg or get(slug):
            raise CompanyError("A company with the id %s already exists" % slug)
        src = None
        if copy_login_from:
            src = get(copy_login_from)
            if not src:
                raise CompanyError("Unknown company to copy login from: %s" % copy_login_from)
        base = ROOT / slug
        hermes, data, vault = base / "hermes", base / "data", base / "vault"
        for d in (hermes / "memories", data, vault / "NEXORA" / "Customers", vault / "NEXORA" / "Missions"):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        if src:
            for f in ("config.yaml", ".env", "auth.json"):
                sp = Path(src["hermes"]) / f
                if sp.is_file():
                    dp = hermes / f
                    txt = sp.read_bytes()
                    if f == ".env":
                        # Model keys only. A messaging identity (the Telegram bot token, an email login) belongs to
                        # one company: copied, two gateways fight over one bot and the new company would speak as the old.
                        txt = b"\n".join(l for l in txt.split(b"\n") if not MESSAGING.match(l)) + b"\n"
                    if f == "config.yaml":
                        # The obsidian tool is a path in the config: left alone, the new company's agents
                        # would read and write the source company's notes.
                        txt = txt.replace(src["vault"].encode(), str(vault).encode())
                    dp.write_bytes(txt)
                    os.chmod(dp, 0o600)
        (hermes / "SOUL.md").write_text(soul or (
            "Your name is Lead.\n\n# %s\n\nYou are the lead agent of %s. This company is separate from every other company on this "
            "machine: you know only what is in your own memory, your own notes and the files you are given. "
            "Never assume facts about, or act for, any other company.\n" % (name, name)), encoding="utf-8")
        reg[slug] = {"name": name, "created_at": time.time(), "archived": False}
        _write(reg)
    return get(slug)


def rename(slug, name):
    name = (name or "").strip()
    if not name or len(name) > 60:
        raise CompanyError("Give the company a name of up to 60 characters")
    with _lock:
        reg = dict(_read())
        if not get(slug):
            raise CompanyError("Unknown company: %s" % slug)
        reg.setdefault(slug, {"created_at": 0})["name"] = name
        _write(reg)
    return get(slug)


def archive(slug, on=True):
    """Hides a company from the switcher. Its folders are never deleted from here."""
    if slug == MAIN:
        raise CompanyError("The main company cannot be archived")
    with _lock:
        reg = dict(_read())
        if slug not in reg:
            raise CompanyError("Unknown company: %s" % slug)
        reg[slug]["archived"] = bool(on)
        _write(reg)
    return get(slug)


def public(c):
    return {k: c[k] for k in ("slug", "name", "created_at", "archived")} | {"kind": c.get("kind") or "general", "hermes": c["hermes"], "vault": c["vault"]}


# -- routes ---------------------------------------------------------------------
def register(route, ApiError):
    import server
    import store

    def listing():
        return {"companies": [public(c) for c in companies(include_archived=True)], "current": current_slug()}

    @route("GET", "/api/companies")
    def get_companies(req, query, body):
        return listing()

    @route("POST", "/api/companies")
    def post_company(req, query, body):
        try:
            c = create(body.get("name"), body.get("slug") or None, body.get("copy_login_from") or None)
        except CompanyError as e:
            raise ApiError(400, str(e))
        with use(c["slug"]):
            store.audit("operator", "company.create", {"slug": c["slug"], "copied_login_from": body.get("copy_login_from") or None})
        return dict(listing(), created=c["slug"])

    @route("POST", "/api/companies/switch")
    def switch(req, query, body):
        try:
            slug = resolve(body.get("slug"))
        except CompanyError as e:
            raise ApiError(400, str(e))
        # Set by the server, so the page, its audio and its event streams all follow without a header each.
        return server.Raw(json.dumps(dict(listing(), current=slug, ok=True)).encode(), "application/json",
                          {"Set-Cookie": "%s=%s; Path=/; SameSite=Strict; Max-Age=31536000" % (COOKIE, slug)})

    @route("POST", "/api/companies/rename")
    def post_rename(req, query, body):
        try:
            rename(body.get("slug"), body.get("name"))
        except CompanyError as e:
            raise ApiError(400, str(e))
        return listing()

    @route("POST", "/api/companies/archive")
    def post_archive(req, query, body):
        try:
            archive(body.get("slug"), body.get("archived", True) is not False)
        except CompanyError as e:
            raise ApiError(400, str(e))
        return listing()
