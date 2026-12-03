"""Are the cloud models usable right now? One tiny live call per provider, and a plain verdict: ok, out of credit, bad key, rate limited, down.

The key is read from the company's Hermes .env (one shared key per provider). A probe costs a fraction of a cent, is cached for
PROBE_TTL seconds, and never logs the key. 'Test now' on the dashboard forces a fresh probe.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.request

import company
import roster

PROBE_TTL = 600
PROVIDERS = {
    "anthropic": {"label": "Claude (Anthropic)", "env": "ANTHROPIC_API_KEY", "model": "claude-haiku-5-5", "url": "https://api.anthropic.com/v1/messages"},
    "openai": {"label": "OpenAI", "env": "OPENAI_API_KEY", "model": "gpt-5-mini", "url": "https://api.openai.com/v1/chat/completions"},
}
_lock = threading.Lock()
_cache = {}   # (company slug, provider) -> (when, verdict)


def classify(provider, status, body):
    """(state, plain message) from an HTTP status and response body (text)."""
    text = (body or "").lower()
    if status == 200:
        return "ok", "working"
    if status == 402 or "credit balance is too low" in text or "insufficient_quota" in text or "exceeded your current quota" in text \
            or "billing" in text and ("hard limit" in text or "inactive" in text) or "out of credit" in text:
        return "no_credit", "out of credit: add funds or raise the spending limit in the %s account" % PROVIDERS[provider]["label"]
    if status in (401, 403):
        return "bad_key", "the key was refused (%d): it may be revoked, mistyped or lack access" % status
    if status == 429:
        return "rate_limited", "rate limited right now: it will recover on its own"
    if status in (500, 502, 503, 504, 529):
        return "down", "the provider is having an outage (%d)" % status
    return "error", "unexpected answer (%s): %s" % (status, (body or "")[:120].replace("\n", " "))


def _key(provider):
    f = roster.HERMES / ".env"
    try:
        for line in f.read_text().splitlines():
            m = re.match(r"%s=(.*)$" % PROVIDERS[provider]["env"], line.strip())
            if m:
                return m.group(1).strip().strip("\"'")
    except OSError:
        pass
    return ""


def _request(provider, key):
    p = PROVIDERS[provider]
    if provider == "anthropic" and key.startswith("sk-ant-") and not key.startswith("sk-ant-api"):
        # Not a Console API key: Hermes sends it as a Claude Code login token (Bearer + Claude Code identity), and it is billed on
        # that route. Probe the same way, or "working" here could hide an out-of-credit agent.
        body = {"model": p["model"], "max_tokens": 1, "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
                "messages": [{"role": "user", "content": "hi"}]}
        headers = {"Authorization": "Bearer " + key, "anthropic-version": "2023-06-01", "anthropic-beta": "claude-code-20250219,oauth-2025-04-20",
                   "user-agent": "claude-cli/2.1.74 (external, cli)", "x-app": "cli", "content-type": "application/json"}
    elif provider == "anthropic":
        body = {"model": p["model"], "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    else:
        body = {"model": p["model"], "max_completion_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
        headers = {"Authorization": "Bearer " + key, "content-type": "application/json"}
    return urllib.request.Request(p["url"], data=json.dumps(body).encode(), headers=headers)


def probe(provider, opener=urllib.request.urlopen):
    key = _key(provider)
    if not key:
        return {"provider": provider, "label": PROVIDERS[provider]["label"], "state": "no_key", "message": "no key is set for this company", "at": time.time()}
    t0 = time.time()
    try:
        with opener(_request(provider, key), timeout=30) as r:
            status, body = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return {"provider": provider, "label": PROVIDERS[provider]["label"], "state": "unreachable", "message": "could not reach the provider: %s" % str(e)[:100], "at": time.time()}
    state, message = classify(provider, status, body)
    return {"provider": provider, "label": PROVIDERS[provider]["label"], "state": state, "message": message, "ms": int((time.time() - t0) * 1000), "at": time.time()}


def status(force=False):
    slug = company.current_slug()
    out = []
    for prov in PROVIDERS:
        with _lock:
            hit = _cache.get((slug, prov))
        if force or not hit or time.time() - hit[0] > PROBE_TTL:
            hit = (time.time(), probe(prov))
            with _lock:
                _cache[(slug, prov)] = hit
        out.append(hit[1])
    return out


def _provider_of(block):
    """'anthropic' or 'openai' or 'local' for a model: / fallback_model: entry."""
    prov, url = str(block.get("provider") or "").lower(), str(block.get("base_url") or "")
    if prov == "anthropic":
        return "anthropic"
    if "api.openai.com" in url or prov in ("openai", "openai-codex"):
        return "openai"
    return "local" if ("11434" in url or "localhost" in url) else prov or "unknown"


def _chain(cfg):
    fb = cfg.get("fallback_model") or cfg.get("fallback_providers") or []
    return [fb] if isinstance(fb, dict) else [e for e in fb if isinstance(e, dict)]


def coverage():
    """For every agent: its model, its provider, and the fallback chain it would use. Read from each profile's config.yaml."""
    import yaml
    rows = []
    for p in roster.seats():
        try:
            cfg = yaml.safe_load((roster._home(p) / "config.yaml").read_text()) or {}
        except Exception:
            continue
        m = cfg.get("model") or {}
        main = _provider_of(m)
        chain = [{"model": e.get("model"), "provider": _provider_of(e)} for e in _chain(cfg)]
        rows.append({"agent": "lead" if p == "default" else p, "model": m.get("default") or m.get("model"), "provider": main, "fallback": chain,
                     "protected": main == "local" or any(c["provider"] != main for c in chain), "falls_back_local": any(c["provider"] == "local" for c in chain)})
    return rows


def register(route, ApiError):
    @route("GET", "/api/providers")
    def get_status(req, query, body):
        return {"providers": status(), "failover": coverage()}

    @route("POST", "/api/providers/test")
    def test_now(req, query, body):
        return {"providers": status(force=True), "failover": coverage()}
