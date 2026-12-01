"""GET /api/models, POST /api/models/assign

For each provider the crew's config.yaml files name, run Hermes' own Python
on hermes_cli.models.provider_model_ids(provider) and cache the result ten
minutes. Assign writes model.default into that agent's config.yaml through
the same backed-up, yaml-validated write the files module uses, refusing any
model the provider does not offer.
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time

import files
import roster

_CACHE_TTL = 600  # ten minutes, per the spec
_cache: dict = {}


# ---- locating Hermes' own Python ------------------------------------------

def _hermes_python():
    """Return (python_exe, pythonpath, cwd) for the bundled interpreter."""
    pf = os.environ.get("PROGRAMFILES") or "C:/Program Files"
    cands = sorted(glob.glob(os.path.join(pf, "WindowsApps", "NousResearchInc.HermesAgent_*")))
    for c in cands:
        if "x64" not in c:
            continue
        payload = os.path.join(c, "app", "resources", "agent-payload")
        tools = os.path.join(payload, "tools")
        if not os.path.isdir(tools):
            continue
        for d in sorted(os.listdir(tools)):
            if d.startswith("python-"):
                base = os.path.join(tools, d, "python.exe")
                if os.path.exists(base):
                    venv_sp = os.path.join(payload, "venv", "Lib", "site-packages")
                    ha = os.path.join(payload, "hermes-agent")
                    pp = os.pathsep.join(p for p in (ha, venv_sp) if os.path.isdir(p))
                    return base, pp, payload
    # no bundled interpreter found; fall back to the running interpreter
    return sys.executable, "", os.getcwd()


def _run_provider_model_ids(provider):
    basepy, pp, cwd = _hermes_python()
    code = (
        "import json; from hermes_cli.models import provider_model_ids; "
        "print(json.dumps(provider_model_ids(%r)))"
    ) % provider
    env = dict(os.environ)
    if pp:
        env["PYTHONPATH"] = pp
    r = subprocess.run(
        [basepy, "-c", code],
        capture_output=True, text=True, cwd=cwd or None, env=env, timeout=90,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "").strip()[-300:] or "provider_model_ids failed")
    return json.loads((r.stdout or "[]").strip())


def _config_models(profile, provider):
    """Fallback list straight from the config's own providers.<p>.models."""
    cfg = files._home(profile) / "config.yaml"
    if not cfg.is_file():
        return []
    txt = cfg.read_text(encoding="utf-8", errors="replace")
    m = re.search(
        r"^(\s*)%s:\s*\n((?:\s+.+\n?|\s*\n?)*?)\s*\n" % re.escape(provider), txt, re.M
    )
    out = []
    if m:
        for line in m.group(2).splitlines():
            mm = re.match(r"^\s*-\s*(\S+)", line)
            if mm:
                out.append(mm.group(1))
    return out


def _models_for(profile, provider):
    now = time.time()
    hit = _cache.get(provider)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    try:
        models = _run_provider_model_ids(provider)
    except Exception:
        models = _config_models(profile, provider)
    _cache[provider] = (now, models)
    return models


# ---- read the agent's config ----------------------------------------------

def _cfg_field(profile, key):
    cfg = files._home(profile) / "config.yaml"
    if not cfg.is_file():
        return None
    txt = cfg.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^\s*%s:\s*(\S+)" % re.escape(key), txt, re.M)
    if m:
        return m.group(1).strip().strip("'\"")
    return None


# Bound in register(); _set_model_default raises it from module scope.
_ApiError = None


def _set_model_default(text, new_default):
    """Rewrite the top-level model: block's default: key, preserving everything else."""
    lines = text.splitlines()
    in_model = False
    for i, line in enumerate(lines):
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            key = line.split(":", 1)[0].strip()
            in_model = (key == "model")
            continue
        if in_model and line.lstrip().startswith("default:"):
            pad = line[:len(line) - len(line.lstrip())]
            lines[i] = "%sdefault: %s" % (pad, new_default)
            out = "\n".join(lines)
            return out + ("\n" if text.endswith("\n") else "")
    # no default key under model: — insert one right after the model: line
    for i, line in enumerate(lines):
        if line.strip() == "model:":
            lines.insert(i + 1, "  default: %s" % new_default)
            out = "\n".join(lines)
            return out + ("\n" if text.endswith("\n") else "")
    raise _ApiError(400, "config.yaml has no model: block to assign into")


def register(route, ApiError):
    global _ApiError
    _ApiError = ApiError

    @route("GET", "/api/models")
    def models(req, query, body):
        agents = roster.roster().get("agents", [])
        provider_order = []
        agent_rows = []
        for a in agents:
            profile = a.get("profile", "default")
            provider = _cfg_field(profile, "provider")
            if provider and provider not in provider_order:
                provider_order.append(provider)
            agent_rows.append({
                "code": a.get("code"),
                "name": a.get("name"),
                "model": _cfg_field(profile, "default"),
                "provider": provider,
            })

        providers = []
        for p in provider_order:
            profile = next(
                (a.get("profile", "default") for a in agents
                 if _cfg_field(a.get("profile", "default"), "provider") == p),
                "default",
            )
            providers.append({"provider": p, "models": _models_for(profile, p)})

        return {"ok": True, "providers": providers, "agents": agent_rows}

    @route("POST", "/api/models/assign")
    def assign(req, query, body):
        b = body or {}
        code = b.get("agent")
        model = b.get("model")
        if not code or not model:
            raise ApiError(400, "agent and model are required")

        profile, cfg = files._guard(code, "config.yaml")
        if not cfg.is_file():
            raise ApiError(404, "no config.yaml for agent %s" % code)

        provider = _cfg_field(profile, "provider")
        offered = _models_for(profile, provider) if provider else []
        if model not in offered:
            raise ApiError(
                400,
                "model %s is not offered by provider %s" % (model, provider),
            )

        newtext = _set_model_default(cfg.read_text(encoding="utf-8", errors="replace"), model)
        err = files._yaml_ok(newtext)
        if err:
            raise ApiError(400, err)

        backup = files._backup(profile, "config.yaml", cfg)
        cfg.write_text(newtext, encoding="utf-8")

        # touch SOUL.md so the agent's next turn starts a new session
        soul = files._home(profile) / "SOUL.md"
        if soul.is_file():
            os.utime(soul)

        return {
            "ok": True,
            "agent": code,
            "provider": provider,
            "model": model,
            "config": str(cfg),
            "backup": str(backup),
        }
