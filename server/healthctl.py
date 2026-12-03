#!/usr/bin/env python3
"""What the Health Monitor agent runs from its shell: read the health checks of one company and apply the few fixes that are safe.

  healthctl.py <company> status        failing checks, one per line
  healthctl.py <company> fix <name>    one of FIXES; every file it changes is first copied to <file>.bak-health
  healthctl.py <company> fix all       every fix that has something to do
Anything not in FIXES is for the operator: the agent reports it with log_issue and never edits configs by hand.
"""
import os
import pathlib
import re
import shutil
import sys

# An agent's shell has HERMES_HOME set to its own profile folder and may use another python: undo both, or Main looks broken.
_h = os.environ.get("HERMES_HOME", "")
if "/profiles/" in _h:
    os.environ["HERMES_HOME"] = _h.split("/profiles/")[0]
try:
    import yaml  # noqa: F401
except ImportError:
    system_python = "/usr/bin/python3"
    if __name__ == "__main__" and os.path.isfile(system_python) and os.path.realpath(sys.executable) != system_python:
        os.execv(system_python, [system_python] + sys.argv)
    raise
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
LOCAL = ("    - provider: custom\n      model: qwen3.5-unc-64k\n      base_url: http://localhost:11434/v1\n"
         "      api_key: ollama\n      context_length: 65536\n")
FALLBACK = "\n# Failover: if this agent's provider refuses for credits or is down, continue on the local model (nothing leaves this machine).\nfallback_model:\n" \
           + LOCAL.replace("    - ", "  - ").replace("\n      ", "\n    ")


def _configs():
    import roster
    return [(p, roster._home(p) / "config.yaml") for p in roster.seats()]


def _backup(f):
    shutil.copy2(f, str(f) + ".bak-health")


def fix_local_context():
    """An agent on a local model that Ollama runs at 32k gets its 64k twin (same weights, bigger window), if the twin is installed."""
    import subprocess
    have = set(re.findall(r"^(\S+?)(?::latest)?\s", subprocess.run(["ollama", "list"], capture_output=True, text=True).stdout, re.M))
    done = []
    for p, f in _configs():
        try:
            t = f.read_text()
        except OSError:
            continue
        blk = re.search(r"^model:\s*\n((?:[ \t]+.*\n?|\n)*)", t, re.M)   # only the primary model block: fallback_model also names Ollama
        m = blk and re.search(r'^(\s*(?:default|model):\s*)"?([^"\n#]+?)"?\s*$', blk.group(1), re.M)
        if not m or "11434" not in blk.group(1) or "64k" in m.group(2):
            continue
        off = blk.start(1)
        twin = "qwen3.5-unc-64k" if "unc" in m.group(2) or "uncensored" in m.group(2) else "qwen3.5-9b-64k"
        if twin not in have:
            continue
        _backup(f)
        f.write_text(t[:off + m.start()] + '%s"%s"' % (m.group(1), twin) + t[off + m.end():])
        done.append("%s: %s -> %s" % (p, m.group(2), twin))
    return done


def fix_failover():
    """A cloud agent without a fallback_model gets the local one."""
    import providers
    done = []
    for row in providers.coverage():
        if row["protected"]:
            continue
        p = "default" if row["agent"] == "lead" else row["agent"]
        f = dict(_configs())[p]
        t = f.read_text()
        if re.search(r"^fallback_model\s*:", t, re.M):
            continue
        _backup(f)
        f.write_text(t.rstrip("\n") + "\n" + FALLBACK)
        done.append(row["agent"])
    return done


FIXES = {"local-context": fix_local_context, "failover": fix_failover}


def main(argv):
    if len(argv) < 3 or argv[2] not in ("status", "fix"):
        print(__doc__)
        return 2
    import company
    with company.use(company.resolve(argv[1])):
        if argv[2] == "status":
            import health
            for i in health._diagnostics(health._sample())["items"]:
                if not i["ok"]:
                    print("FAIL | %s | %s" % (i["name"], i["detail"]))
            return 0
        names = list(FIXES) if len(argv) > 3 and argv[3] == "all" else argv[3:4]
        for n in names:
            if n not in FIXES:
                print("unknown fix %r; choose from: %s" % (n, ", ".join(FIXES)))
                return 2
            r = FIXES[n]()
            print("%s: %s" % (n, "; ".join(r) if r else "nothing to do"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
