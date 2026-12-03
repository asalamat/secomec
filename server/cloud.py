"""Cloud models: let an agent run on Claude (Anthropic) or OpenAI instead of the local model.
Off by default and per agent; every switch to a paid provider needs an explicit confirmation."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

import company
import files
import roster
import store

LOCAL_BASE = "http://localhost:11434/v1"
LOCAL_KEY = "${HERMES_CUSTOM_LOCALHOST_11434_API_KEY}"
LOCAL_DEFAULT = "qwen3.5:9b"
MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/+@-]{1,120}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_\-.]{20,300}$")
CACHE_S = 600

PROVIDERS = {
    "anthropic": {"label": "Claude (Anthropic)", "env": "ANTHROPIC_API_KEY"},
    "openai": {"label": "OpenAI", "env": "OPENAI_API_KEY", "base": "https://api.openai.com/v1"},
}
_OPENAI_SKIP = re.compile(r"embed|audio|tts|whisper|realtime|transcribe|moderation|image|dall|davinci|babbage|search|instruct", re.I)
_cache = {}  # (company slug, provider) -> (time, model ids)


def _k(pid):
    return (company.current_slug(), pid)
_lock = threading.Lock()


def _homes():
    """Every profile home, the default first: each one reads its own .env."""
    return [roster._home(a["profile"]) for a in roster.roster(force=True)["agents"]]


def _env_get(path, name):
    try:
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith(name + "="):
                return line[len(name) + 1:].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _env_set(path, name, value):
    """Replace or append one KEY=value line (value None removes it). The file stays 0600 and nothing is logged."""
    lines = path.read_text(errors="replace").splitlines() if path.exists() else []
    lines = [l for l in lines if not l.startswith(name + "=")]
    if value is not None:
        lines.append("%s=%s" % (name, value))
    tmp = path.with_name(path.name + ".nexora-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def connected(pid):
    return bool(_env_get(roster._home("default") / ".env", PROVIDERS[pid]["env"]))


def _key(pid):
    return _env_get(roster._home("default") / ".env", PROVIDERS[pid]["env"])


def _fetch_models(pid, key):
    """Ask the provider itself. Returns the list, or raises ValueError with a plain reason."""
    if pid == "anthropic":
        req = urllib.request.Request("https://api.anthropic.com/v1/models?limit=100",
                                     headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
    else:
        req = urllib.request.Request(PROVIDERS["openai"]["base"] + "/models", headers={"Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read(2_000_000))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ValueError("The provider rejected that key")
        raise ValueError("The provider answered HTTP %d" % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ValueError("Could not reach the provider: %s" % getattr(e, "reason", e))
    ids = sorted({m.get("id", "") for m in data.get("data", []) if m.get("id")})
    if pid == "openai":
        ids = [i for i in ids if re.match(r"^(gpt-|o\d|chatgpt-)", i) and not _OPENAI_SKIP.search(i)]
    return ids


def models_for(pid, force=False):
    with _lock:
        hit = _cache.get(_k(pid))
        if hit and not force and time.time() - hit[0] < CACHE_S:
            return hit[1]
    try:
        ids = _fetch_models(pid, _key(pid))
    except ValueError:
        ids = []
    with _lock:
        _cache[_k(pid)] = (time.time(), ids)
    return ids


def kind_of(profile):
    """local, anthropic or openai, read from the agent's config.yaml."""
    in_model, prov, base = False, "", ""
    for line in roster._read(roster._home(profile) / "config.yaml").splitlines():
        if re.match(r"^model\s*:\s*$", line):
            in_model = True
            continue
        if in_model:
            if line.strip() and not line[0].isspace() and not line.startswith("#"):
                break
            m = re.match(r"^\s+(provider|base_url)\s*:\s*[\"']?([^\"'\s#]+)", line)
            if m:
                prov, base = (m.group(2), base) if m.group(1) == "provider" else (prov, m.group(2))
    if prov == "anthropic":
        return "anthropic"
    if "api.openai.com" in base:
        return "openai"
    if prov and prov not in ("custom", "ollama", "vllm", "llamacpp", "lmstudio", "auto"):
        return "other"  # something added with `hermes model` (Nous, OpenRouter, ...): shown, never rewritten here
    return "local"


def _apply(profile, kind, model):
    """Rewrite the model: block of config.yaml (backed up, YAML-validated by files.save); the rest stays byte for byte."""
    if kind == "anthropic":
        new = ['  default: "%s"' % model, '  provider: "anthropic"']
    elif kind == "openai":
        new = ['  default: "%s"' % model, '  provider: "custom"', '  base_url: "%s"' % PROVIDERS["openai"]["base"],
               '  api_key: "${OPENAI_API_KEY}"']
    else:
        new = ['  default: "%s"' % model, '  provider: "custom"', '  base_url: "%s"' % LOCAL_BASE, "  api_key: '%s'" % LOCAL_KEY]
    _, p = files._resolve(profile, "config.yaml")
    lines = roster._read(p).splitlines()
    out, in_model, done = [], False, False
    for line in lines:
        if re.match(r"^model\s*:\s*$", line):
            in_model = True
            out.append(line)
            out.extend(new)
            done = True
            continue
        if in_model:
            if line.strip() and not line[0].isspace() and not line.startswith("#"):
                in_model = False
            elif re.match(r"^\s+(default|model|provider|base_url|api_key)\s*:", line):
                continue
        out.append(line)
    if not done:
        raise files.FileError("No model: block was found in config.yaml")
    files.save(profile, "config.yaml", "\n".join(out) + "\n")


def _local_model(profile):
    row = store.one("SELECT value FROM settings WHERE key=?", ("cloud_prev_" + profile,))
    return (row or {}).get("value") or LOCAL_DEFAULT


def register(route, ApiError):
    def provider(pid):
        if pid not in PROVIDERS:
            raise ApiError(400, "provider must be anthropic or openai")
        return pid

    @route("GET", "/api/cloud")
    def state(req, query, body):
        force = query.get("force") == "1"
        provs = []
        for pid, p in PROVIDERS.items():
            on = connected(pid)
            provs.append({"id": pid, "label": p["label"], "connected": on, "models": models_for(pid, force) if on else []})
        agents = [{"code": a["code"], "name": a["name"], "short": a["short"], "kind": kind_of(a["profile"]), "model": a["model"]}
                  for a in roster.roster()["agents"]]
        return {"providers": provs, "agents": agents,
                "note": "Cloud models are billed by the provider per use, and what the agent reads (chat, customer notes, email) is sent to them."}

    @route("POST", "/api/cloud/key")
    def set_key(req, query, body):
        pid = provider(body.get("provider"))
        key = body.get("key")
        if not isinstance(key, str) or not KEY_RE.match(key.strip()):
            raise ApiError(400, "That does not look like an API key")
        key = key.strip()
        try:
            ids = _fetch_models(pid, key)  # proves the key works before it is stored anywhere
        except ValueError as e:
            raise ApiError(400, str(e))
        for home in _homes():
            _env_set(home / ".env", PROVIDERS[pid]["env"], key)
        with _lock:
            _cache[_k(pid)] = (time.time(), ids)
        store.audit("operator", "cloud.key", {"provider": pid})  # never the key
        return {"provider": pid, "connected": True, "models": ids}

    @route("POST", "/api/cloud/remove")
    def remove_key(req, query, body):
        pid = provider(body.get("provider"))
        moved = []
        for a in roster.roster(force=True)["agents"]:
            if kind_of(a["profile"]) == pid:
                _apply(a["profile"], "local", _local_model(a["profile"]))  # an agent must never be left on a provider with no key
                moved.append(a["code"])
        for home in _homes():
            _env_set(home / ".env", PROVIDERS[pid]["env"], None)
        with _lock:
            _cache.pop(_k(pid), None)
        roster.invalidate()
        store.audit("operator", "cloud.remove", {"provider": pid, "back_to_local": moved})
        return {"provider": pid, "connected": False, "back_to_local": moved}

    @route("POST", "/api/cloud/assign")
    def assign(req, query, body):
        a = roster.by_code(body.get("agent")) if isinstance(body.get("agent"), str) else None
        if not a:
            raise ApiError(404, "No such agent")
        kind = body.get("kind")
        if kind_of(a["profile"]) == "other" and kind == "local" and body.get("confirm") is not True:
            raise ApiError(400, "This agent uses a provider set up with `hermes model`. Confirm to switch it back to local.")
        if kind not in ("local", "anthropic", "openai"):
            raise ApiError(400, "kind must be local, anthropic or openai")
        model = body.get("model")
        before = kind_of(a["profile"])
        if kind == "local":
            model = model if isinstance(model, str) and MODEL_RE.match(model) else _local_model(a["profile"])
        else:
            if body.get("confirm") is not True:
                raise ApiError(400, "Cloud models are billed per use. Confirm to continue.")
            if not connected(kind):
                raise ApiError(400, "%s is not connected: add its API key first" % PROVIDERS[kind]["label"])
            if not isinstance(model, str) or not MODEL_RE.match(model):
                raise ApiError(400, "Pick a model")
            offered = models_for(kind)
            if offered and model not in offered:
                raise ApiError(400, "%s does not offer %r" % (PROVIDERS[kind]["label"], model))
            if before == "local":  # remember the local model so "back to local" restores it
                store.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                              ("cloud_prev_" + a["profile"], a["model"] or LOCAL_DEFAULT, time.time()))
        try:
            _apply(a["profile"], kind, model)
        except files.FileError as e:
            raise ApiError(400, str(e))
        roster.invalidate()
        store.audit("operator", "cloud.assign", {"agent": a["code"], "kind": kind, "model": model})
        return {"agent": a["code"], "kind": kind, "model": model}
