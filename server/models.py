"""Models: what each provider the crew uses actually offers, asked of Hermes itself."""
import glob
import json
import re
import subprocess
import threading
import time
from pathlib import Path

import company
import files
import roster
import store

CACHE_S = 600
_caches = {}  # company slug -> {"at", "val", "key"}
_lock = threading.Lock()
_py = {}  # company slug -> interpreter path

_SCRIPT = r"""
import sys, json
sys.path.insert(0, %r)
from hermes_cli.models import provider_model_ids
out = {}
for p in json.loads(sys.stdin.read()):
    try:
        out[p] = {"models": list(provider_model_ids(p))}
    except Exception as e:
        out[p] = {"models": [], "error": repr(e)[:200]}
print("@@" + json.dumps(out))
"""


def provider_of(profile):
    """model.provider, scanned out of config.yaml rather than parsed."""
    in_model = False
    for line in roster._read(roster._home(profile) / "config.yaml").splitlines():
        if re.match(r"^model\s*:\s*$", line):
            in_model = True
            continue
        if in_model:
            if line.strip() and not line[0].isspace() and not line.startswith("#"):
                break
            m = re.match(r"^\s+provider\s*:\s*[\"']?([A-Za-z0-9_.-]+)", line)
            if m:
                return m.group(1)
    return ""


def _interpreters():
    if _py.get(company.current_slug()):
        return [_py[company.current_slug()]]
    # Hermes keeps its dependencies in a venv under installs/; there can be
    # several generations, so try each until one can import hermes_cli.
    return sorted(glob.glob(str(roster.HERMES / "installs" / "*" / "environments" / "*" / "venv" / "bin" / "python3")))


def _ask_hermes(providers):
    last = "no Hermes interpreter was found under %s/installs" % roster.HERMES
    for py in _interpreters():
        try:
            p = subprocess.run([py, "-I", "-c", _SCRIPT % str(roster.HERMES / "hermes-agent")],
                               input=json.dumps(providers), capture_output=True, text=True, timeout=90,
                               env={"HERMES_HOME": str(roster.HERMES), "PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
        except subprocess.TimeoutExpired:
            last = "listing models timed out"
            continue
        line = next((l for l in p.stdout.splitlines() if l.startswith("@@")), None)
        if line:
            _py[company.current_slug()] = py
            return json.loads(line[2:])
        last = (p.stderr or p.stdout).strip()[-200:]
    return {pr: {"models": [], "error": last} for pr in providers}


def catalogue(force=False):
    agents = roster.roster()["agents"]
    per_agent = [(a, provider_of(a["profile"])) for a in agents]
    providers = sorted({p for _, p in per_agent if p})
    with _lock:
        _cache = _caches.setdefault(company.current_slug(), {"at": 0.0, "val": {}, "key": None})
        if (not force and _cache["key"] == providers and time.time() - _cache["at"] < CACHE_S):
            data = _cache["val"]
        else:
            data = _ask_hermes(providers) if providers else {}
            _cache.update(at=time.time(), val=data, key=providers)
    return {"providers": [{"provider": p, "models": data.get(p, {}).get("models", []),
                           **({"error": data[p]["error"]} if data.get(p, {}).get("error") else {})}
                          for p in providers],
            "agents": [{"code": a["code"], "name": a["name"], "model": a["model"], "provider": p} for a, p in per_agent]}


def register(route, ApiError):
    @route("GET", "/api/models")
    def get_models(req, query, body):
        return catalogue(force=query.get("force") == "1")

    @route("POST", "/api/models/assign")
    def assign(req, query, body):
        code, model = body.get("agent"), body.get("model")
        if not isinstance(model, str) or not re.match(r"^[A-Za-z0-9_.:/+@-]{1,120}$", model):
            raise ApiError(400, "model must be a model name")
        a = roster.by_code(code) if isinstance(code, str) else None
        if not a:
            raise ApiError(404, "No such agent")
        prov = provider_of(a["profile"])
        offered = next((p["models"] for p in catalogue()["providers"] if p["provider"] == prov), [])
        if model not in offered:
            raise ApiError(400, "%s does not offer %r" % (prov or "that agent's provider", model))
        try:
            files.set_model(a["profile"], model)
        except files.FileError as e:
            raise ApiError(400, str(e))
        store.audit("operator", "models.assign", {"agent": code, "model": model})
        roster.invalidate()
        return {"agent": code, "model": model}
