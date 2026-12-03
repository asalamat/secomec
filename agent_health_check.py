"""Check each SOCOMEC profile and its configured local model."""
import argparse
import json
import logging
import os
import re
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
BASELINE = DATA / "runs" / "agent-health-profiles.json"
REPORT = DATA / "runs" / "agent-health-latest.json"
READY = {"ready", "active", "working"}
PROFILE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
MODEL_SETTING = re.compile(r"""^ +(?P<key>provider|base_url):\s*["']?(?P<value>[^#"'\s]+)""")


def fetch(path):
    headers = {"X-Company": "main"}
    if token := os.environ.get("NEXORA_TOKEN"):
        headers["Authorization"] = "Bearer " + token
    request = Request(f"http://127.0.0.1:8800{path}", headers=headers)
    with urlopen(request, timeout=20) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        raise ValueError(f"NEXORA did not return success for {path}")
    return result


def local_model_config(path):
    settings = {}
    model_block = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith((" ", "#")):
            if model_block:
                break
            model_block = line.split("#", 1)[0].strip() == "model:"
        if model_block and (match := MODEL_SETTING.match(line)):
            settings[match["key"]] = match["value"]
    provider = settings.get("provider")
    base = urlsplit(settings.get("base_url", ""))
    if not base.hostname:
        return provider in ("ollama", "ollama-launch")
    return (provider in ("ollama", "ollama-launch", "custom") and base.scheme == "http"
            and base.hostname in ("localhost", "127.0.0.1", "::1") and base.port == 11434)


def ping_model(model, profile):
    payload = {"model": model, "stream": False, "think": False,
               "messages": [{"role": "user", "content": f"Health check for {profile}. Reply with exactly OK."}],
               "options": {"num_predict": 8, "temperature": 0}}
    request = Request("http://127.0.0.1:11434/api/chat", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=45) as response:
        reply = json.load(response)["message"]["content"]
    return isinstance(reply, str) and reply.strip().strip(".!`").casefold() == "ok"


def probe(agent, home):
    profile, name, model = (agent[key] for key in ("profile", "name", "model"))
    result = {"profile": profile, "name": name, "model": model, "status": "failed"}
    if agent["status"] not in READY or not agent["present"] or not PROFILE.fullmatch(profile):
        return result | {"detail": "Profile is not ready in Fleet"}
    start = time.monotonic()
    try:
        config = (home if profile == "default" else home / "profiles" / profile) / "config.yaml"
        if not model or not local_model_config(config):
            return result | {"status": "unchecked", "detail": "No supported local model endpoint is configured"}
        if not ping_model(model, profile):
            return result | {"detail": "Unexpected reply to model health check"}
    except TimeoutError:
        return result | {"detail": "Model did not reply within 45 seconds"}
    except HTTPError as exc:
        return result | {"detail": f"Local model returned HTTP {exc.code}"}
    except (OSError, ValueError, KeyError, TypeError):
        return result | {"detail": "Profile configuration or model endpoint is unavailable"}
    return result | {"status": "ready", "detail": "Local model replied", "latency_ms": round((time.monotonic() - start) * 1000)}


def check(enroll):
    result = fetch("/api/agents?force=1")
    agents = result["agents"]
    profiles = {a["profile"] for a in agents}
    if not agents:
        raise ValueError("NEXORA returned an empty agent roster")
    if enroll:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        with BASELINE.open("x", encoding="utf-8") as file:
            json.dump(sorted(profiles), file, indent=2)
    expected = set(json.loads(BASELINE.read_text(encoding="utf-8")))
    company = next((c for c in fetch("/api/companies")["companies"] if c["slug"] == "main"), None)
    if not company:
        raise ValueError("SOCOMEC could not locate the main company's Hermes profiles")
    home = Path(company["hermes"])
    # Keep the same model warm across adjacent probes.
    checked = {agent["profile"]: probe(agent, home) for agent in sorted(agents, key=lambda row: row["model"] or "")}
    checks = [checked[agent["profile"]] for agent in agents]
    checks.extend({"profile": p, "name": p, "status": "failed", "detail": "Expected profile missing from Fleet"}
                  for p in sorted(expected - profiles))
    gateway = result["fleet"]["gateway"]["running"]
    issues = [f'{item["name"]}: {item["detail"]}' for item in checks if item["status"] != "ready"]
    if not gateway:
        issues.append("Hermes gateway is down")
    return {"checked_at": time.time(), "gateway_running": gateway, "agents": checks, "issues": issues}


def save_report(report):
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=REPORT.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(report, file)
            file.close()
            temporary.replace(REPORT)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enroll", action="store_true", help="Save the current roster as the expected fleet")
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(DATA / "agent-health.log", maxBytes=256 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("nexora.agent_health")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.info("Starting hourly agent check.")
    try:
        report = check(args.enroll)
    except (OSError, ValueError, KeyError, TypeError):
        report = {"checked_at": time.time(), "gateway_running": None, "agents": [],
                  "issues": ["Health check could not read the SOCOMEC roster or profile baseline"]}
    save_report(report)
    issues = report["issues"]
    if issues:
        message = " | ".join(issues)
        logger.error(message)
        print(message)
        return 1
    message = f"{len(report['agents'])} profiles checked. All configured models responded. Hermes gateway running."
    logger.info(message)
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
