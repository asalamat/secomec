"""What the box is doing. Read straight from /proc and os.statvfs; nothing here writes anywhere."""
import json
import os
import platform
import re
import shutil
import socket
import threading
import time
from collections import deque
from pathlib import Path

import company
import roster
import store

INTERVAL = 3
KEEP = 24
LINUX = platform.system() == "Linux"
if LINUX:
    CLK = os.sysconf("SC_CLK_TCK")
    PAGE = os.sysconf("SC_PAGE_SIZE")
    UID = os.getuid()
PSEUDO_FS = {"tmpfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2", "overlay", "squashfs", "devpts", "efivarfs",
             "autofs", "mqueue", "debugfs", "tracefs", "securityfs", "pstore", "bpf", "fusectl", "configfs", "ramfs"}

_lock = threading.Lock()
_samples = deque(maxlen=KEEP)
_state = {"cpu": None, "net": None, "diag": None, "diag_at": 0.0, "disk_kind": {}}
_started = time.time()
_co_diag = {}  # company slug -> (when, diagnostics)


# -- /proc helpers -----------------------------------------------------------------
def _read(p):
    try:
        with open(p, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _cpu_times():
    out = {}
    for line in _read("/proc/stat").splitlines():
        if line.startswith("cpu"):
            k, *v = line.split()
            v = list(map(int, v))
            out[k] = (sum(v[:8]), v[3] + v[4])  # total, idle+iowait
    return out


def _cpu_pct():
    """Percent from /proc/stat deltas. The very first reading has no delta, so it
    answers null rather than a made-up zero."""
    now = _cpu_times()
    prev = _state["cpu"]
    _state["cpu"] = now
    if not prev:
        return None, []

    def pct(k):
        dt = now[k][0] - prev[k][0]
        di = now[k][1] - prev[k][1]
        return round(100.0 * (dt - di) / dt, 1) if dt > 0 else 0.0
    cores = [pct(k) for k in sorted((k for k in now if k != "cpu"), key=lambda s: int(s[3:]))]
    return pct("cpu"), cores


def _meminfo():
    m = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        m[k] = int(v.split()[0]) * 1024 if v.split() else 0
    return m


def _virtual_ifaces():
    try:
        return {p.name for p in Path("/sys/devices/virtual/net").iterdir()}
    except OSError:
        return set()


def _net_bytes():
    virt = _virtual_ifaces()
    rx = tx = 0
    for line in _read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        # Docker bridges and veth pairs double count real traffic.
        if name in virt or name == "lo" or re.match(r"^(docker|veth|br-|virbr)", name):
            continue
        f = rest.split()
        rx += int(f[0])
        tx += int(f[8])
    return rx + tx


def _net_mb_s(now):
    cur = _net_bytes()
    prev = _state["net"]
    _state["net"] = (now, cur)
    if not prev or now <= prev[0]:
        return None
    return round(max(0, cur - prev[1]) / (now - prev[0]) / 1e6, 3)


def _established():
    n = 0
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in _read(f).splitlines()[1:]:
            p = line.split()
            if len(p) > 3 and p[3] == "01":
                n += 1
    return n


def _disk_kind(dev):
    """Strip the trailing partition digits to find the parent disk, walk the
    slaves on LVM, and answer unknown rather than guess."""
    if dev in _state["disk_kind"]:
        return _state["disk_kind"][dev]
    kind = "unknown"
    try:
        name = os.path.basename(os.path.realpath(dev))
        if name.startswith("dm-"):
            sl = os.listdir("/sys/block/%s/slaves" % name)
            name = sl[0] if sl else name
        parent = re.sub(r"p?\d+$", "", name) if not name.startswith("dm-") else name
        if re.match(r"^nvme\d+n\d+$", name):
            parent = name
        if parent.startswith("nvme"):
            kind = "NVMe"
        else:
            rot = _read("/sys/block/%s/queue/rotational" % parent).strip()
            kind = {"0": "SSD", "1": "HDD"}.get(rot, "unknown")
    except OSError:
        pass
    _state["disk_kind"][dev] = kind
    return kind


def _volumes():
    if os.name == "nt":
        import store

        mount = Path(store.DATA).resolve().anchor
        try:
            total, used, free = shutil.disk_usage(mount)
        except OSError:
            return []
        if not total:
            return []
        return [{"mount": mount, "name": mount, "what": "Windows volume", "kind": mount,
                 "total_gb": round(total / 1e9, 1), "used_gb": round(used / 1e9, 1),
                 "free_gb": round(free / 1e9, 1), "pct": round(100 * used / total, 1)}]
    seen, out = set(), []
    for line in _read("/proc/mounts").splitlines():
        dev, mnt, fs, opts = (line.split() + ["", "", "", ""])[:4]
        mnt = mnt.replace("\\040", " ")
        # One line per DEVICE: a unit with PrivateTmp mounts the root disk again.
        if not dev.startswith("/dev/") or fs in PSEUDO_FS or dev in seen or dev.startswith("/dev/loop"):
            continue
        # The whole option "ro", never a substring: errors=remount-ro is on every root disk.
        if "ro" in opts.split(","):
            continue
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        if not total:
            continue
        used = total - st.f_bfree * st.f_frsize
        seen.add(dev)
        out.append({"mount": mnt, "name": dev, "what": fs, "kind": _disk_kind(dev),
                    "total_gb": round(total / 1e9, 1), "used_gb": round(used / 1e9, 1),
                    "free_gb": round(st.f_bavail * st.f_frsize / 1e9, 1), "pct": round(100.0 * used / total, 1)})
    out.sort(key=lambda v: (v["mount"] != "/", v["mount"]))
    return out


# -- processes -----------------------------------------------------------------------
def _proc_ticks():
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        raw = _read("/proc/%s/stat" % d)
        i = raw.rfind(")")
        if i < 0:
            continue
        f = raw[i + 2:].split()
        try:
            out[int(d)] = (raw[raw.find("(") + 1:i], f[0], int(f[11]) + int(f[12]), int(f[17]), int(f[21]) * PAGE)
        except (IndexError, ValueError):
            continue
    return out


def _in_company(pid):
    """False for an agent process that belongs to another company: its HERMES_HOME names a different
    Hermes home. A process with no HERMES_HOME runs in the first company's home."""
    root = Path(company.get(company.MAIN)["hermes"])
    try:
        for e in open("/proc/%d/environ" % pid, "rb").read().split(b"\0"):
            if e.startswith(b"HERMES_HOME="):
                home = Path(e[12:].decode())
                root = home.parent.parent if home.parent.name == "profiles" else home
    except OSError:
        pass
    return root == Path(company.current()["hermes"])


def _agent_of(pid, owned):
    """Which agent a process belongs to. The profile is the command line's own -p;
    no -p means default; a gateway carries no -p, so its HERMES_HOME says. Matching on
    the word 'hermes' catches other people's containers, so the owner must be us."""
    if not owned:
        return None
    try:
        argv = open("/proc/%d/cmdline" % pid, "rb").read().split(b"\0")
    except OSError:
        return None
    argv = [a.decode("utf-8", "replace") for a in argv if a]
    # The launcher is `python -I -c <long script naming ~/.hermes/hermes-agent> args...`, so the
    # script text is what identifies it; the MCP death supervisor shares that path but is not an agent.
    if not any(("hermes-agent" in a and "mcp_death_supervisor" not in a) or os.path.basename(a) == "hermes" for a in argv[:5]):
        return None
    profile = "default"
    if not _in_company(pid):
        return None
    if "-p" in argv:
        i = argv.index("-p")
        if i + 1 < len(argv):
            profile = argv[i + 1]
    elif "gateway" in argv:
        try:
            env = open("/proc/%d/environ" % pid, "rb").read().split(b"\0")
            for e in env:
                if e.startswith(b"HERMES_HOME="):
                    home = Path(e[12:].decode())
                    profile = home.name if home.parent.name == "profiles" else "default"
        except OSError:
            pass
    return profile


def _processes(profile_codes):
    a = _proc_ticks()
    time.sleep(0.33)  # lifetime ticks over uptime rank nothing from today; sample a real window
    b = _proc_ticks()
    rows = []
    for pid, (name, state, ticks, thr, rss) in b.items():
        if pid not in a:
            continue
        cpu = round(100.0 * (ticks - a[pid][2]) / (0.33 * CLK), 1)
        try:
            owned = os.stat("/proc/%d" % pid).st_uid == UID
        except OSError:
            owned = False
        prof = _agent_of(pid, owned)
        what = ""
        if prof is not None or cpu > 0.5:
            what = " ".join(_read("/proc/%d/cmdline" % pid).split("\0"))[:90].strip()
        rows.append({"pid": pid, "name": name, "what": what, "cpu": max(0.0, cpu), "mem_gb": round(rss / 1e9, 3),
                     "threads": thr, "state": state, "agent": profile_codes.get(prof) if prof is not None else None,
                     "_agent_profile": prof})
    rows.sort(key=lambda r: -r["cpu"])
    top = rows[:12]
    # Every process that is an agent, even when it is not among the busiest.
    top += [r for r in rows[12:] if r["_agent_profile"] is not None]
    agent_gb = sum(r["mem_gb"] for r in rows if r["_agent_profile"] is not None)
    for r in top:
        r.pop("_agent_profile", None)
    return len(b), top, agent_gb


# -- firm checks: the things that made an agent stop in the middle of a job ---------------
def _ollama_models():
    import json
    import urllib.request
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as r:
        return {m["name"] for m in json.load(r)["models"]}


def _model_block(profile):
    """(model, base_url) from the model: section of the profile's config.yaml, without parsing the whole file."""
    out, inside = {}, False
    for line in _read(str(roster._home(profile) / "config.yaml")).splitlines():
        if re.match(r"^model\s*:\s*$", line):
            inside = True
            continue
        if inside:
            if line.strip() and not line[0].isspace() and not line.startswith("#"):
                break
            m = re.match(r"^\s+(default|base_url|provider)\s*:\s*[\"']?([^\"'\s#]+)", line)
            if m:
                out.setdefault(m.group(1), m.group(2))
    return out


def _firm_checks(chk, ros):
    local, cloud_bad, local_bad = None, [], []
    for a in ros["agents"]:
        b = _model_block(a["profile"])
        if not b.get("default"):
            cloud_bad.append(a["short"] + " (no model set)")
        elif "11434" in b.get("base_url", ""):
            if local is None:
                try:
                    local = _ollama_models()
                except Exception:
                    local = set()
            if b["default"] not in local and b["default"] + ":latest" not in local:
                local_bad.append("%s: %s is not installed in Ollama" % (a["short"], b["default"]))
    chk("Agent models", not (cloud_bad or local_bad), "every agent has a model that exists" if not (cloud_bad or local_bad) else "; ".join(cloud_bad + local_bad))
    journal = shutil.which("journalctl")
    if local is not None and journal:
        import subprocess
        r = subprocess.run([journal, "-u", "ollama", "--since", "1 hour ago", "--no-pager", "-q"], capture_output=True, text=True, timeout=10)
        n = r.stdout.count("truncated = 1") if r.returncode == 0 else 0
        chk("Local model context", n == 0, "no prompt was cut short in the last hour" if n == 0 else "%d prompts were cut short in the last hour, so an agent may have stopped mid-answer" % n)
    try:
        import providers
        bad = [p for p in providers.status() if p["state"] not in ("ok", "rate_limited")]
        chk("Cloud models", not bad, "Claude and OpenAI both answer" if not bad else "; ".join("%s: %s" % (p["label"], p["message"]) for p in bad))
        open_ = [c["agent"] for c in providers.coverage() if not c["protected"]]
        chk("Model failover", not open_, "every cloud agent falls back to a model if its provider fails" if not open_ else "no fallback for: " + ", ".join(open_))
    except Exception:
        pass
    kdb = roster.HERMES / "kanban.db"
    if kdb.exists():
        k = roster._ro(kdb)
        try:
            now = time.time()
            stuck = k.execute("SELECT COUNT(*) FROM tasks WHERE status='running' AND started_at < ? AND COALESCE(last_heartbeat_at, started_at) < ?",
                              (now - 3600, now - 900)).fetchone()[0]
            blocked = k.execute("SELECT COUNT(*) FROM tasks WHERE status='blocked' AND created_at >= ?", (now - 86400,)).fetchone()[0]
        finally:
            k.close()
        chk("Work in progress", stuck == 0, "nothing is stuck" if stuck == 0 else "%d card(s) have been running for over an hour without a sign of life" % stuck)
        chk("Blocked cards", blocked == 0, "none from the last day" if blocked == 0 else "%d card(s) from the last day are blocked and need a look" % blocked)
    try:
        import firmail
        old = [d for d in firmail.pending() if d["age_s"] > 2 * 3600]
        chk("Emails waiting", not old, "nothing has waited over 2 hours" if not old else "%d email(s) have waited over 2 hours for your approval" % len(old))
    except Exception:
        pass


# -- diagnostics ---------------------------------------------------------------------
def _diagnostics(sample):
    items = []

    def chk(name, ok, detail, strain=False):
        items.append({"name": name, "ok": bool(ok), "detail": detail, "_strain": strain})
    ros = roster.roster()
    for v in sample["volumes"]:
        chk("Disk space on %s" % v["mount"], v["pct"] < 90, "%.0f%% used, %.0f GB free" % (v["pct"], v["free_gb"]), True)
    chk("Memory", sample["memory"]["pct"] < 90, "%.0f%% in use" % sample["memory"]["pct"], True)
    if sample["host"]["load"]:
        la = sample["host"]["load"][0]
        chk("CPU load", la <= sample["host"]["cores"], "load %.2f across %d cores" % (la, sample["host"]["cores"]), True)
    gw = ros["fleet"]["gateway"]
    chk("Hermes gateway", gw["running"], "running (pid %s)" % gw["pid"] if gw["running"] else "not running")
    bad = [a["short"] for a in ros["agents"] if a["status"] == "unreachable"]
    chk("Agent profiles readable", not bad, "all %d readable" % len(ros["agents"]) if not bad else "cannot read: " + ", ".join(bad))
    try:
        age = time.time() - float(_read(str(roster.HERMES / "cron" / "ticker_heartbeat")).split()[0])
        chk("Cron ticker", age < 300, "heartbeat %ds ago" % age)
    except (IndexError, ValueError):
        chk("Cron ticker", False, "no heartbeat found")
    chk("Hermes home", roster.HERMES.is_dir(), str(roster.HERMES))
    chk("Kanban board", (roster.HERMES / "kanban.db").exists(), "kanban.db found" if (roster.HERMES / "kanban.db").exists() else "kanban.db missing")
    try:
        import store
        store.DATA.mkdir(parents=True, exist_ok=True)
        chk("NEXORA data folder writable", os.access(store.DATA, os.W_OK), str(store.DATA))
    except OSError as e:
        chk("NEXORA data folder writable", False, str(e))
    import chat
    chk("hermes command found", bool(chat.hermes_bin()), chat.hermes_bin() or "not in /usr/local/bin, ~/.local/bin or /usr/bin")
    try:
        _firm_checks(chk, ros)
    except Exception as e:   # a check that cannot run must never hide the others
        chk("Firm checks", False, "could not run: %s" % e)
    passed = sum(1 for i in items if i["ok"])
    fails = [i for i in items if not i["ok"]]
    status = "ok" if not fails else ("strain" if all(i["_strain"] for i in fails) else "needs a look")
    for i in items:
        i.pop("_strain")
    return {"items": items, "checks": len(items), "passed": passed,
            "warnings": ["%s: %s" % (i["name"], i["detail"]) for i in fails], "status": status}


# -- sampling ------------------------------------------------------------------------
def _host():
    os_name = platform.system()
    for line in _read("/etc/os-release").splitlines():
        if line.startswith("PRETTY_NAME="):
            os_name = line.split("=", 1)[1].strip('"')
    try:
        up = float(_read("/proc/uptime").split()[0])
    except (IndexError, ValueError):
        up = 0.0
    d, rem = divmod(int(up), 86400)
    h, rem = divmod(rem, 3600)
    la = os.getloadavg() if hasattr(os, "getloadavg") else ()
    return {"hostname": socket.gethostname(), "os": os_name, "arch": platform.machine(), "kernel": platform.release(),
            "timezone": _read("/etc/timezone").strip() or time.tzname[0], "cores": os.cpu_count() or 1,
            "uptime_s": int(up), "uptime": ("%dd %dh" % (d, h)) if d else ("%dh %dm" % (h, rem // 60)),
            "load": [round(x, 2) for x in la]}


def _sample():
    now = time.time()
    cpu, cores = _cpu_pct() if LINUX else (None, [])
    mi = _meminfo() if LINUX else {}
    total, avail = mi.get("MemTotal", 0), mi.get("MemAvailable", 0)
    codes = {a["profile"]: a["code"] for a in roster.roster()["agents"]}
    count, top, agent_bytes = _processes(codes) if LINUX else (None, [], 0)
    vols = _volumes()
    root = next((v for v in vols if v["mount"] == "/"), vols[0] if vols else None)
    host = _host()
    host["disk_kind"] = root["kind"] if root else "unknown"
    s = {"ok": True, "sampled_at": now, "interval_s": INTERVAL, "age_s": 0, "host": host,
         "cpu": {"pct": cpu, "cores": cores},
         "memory": {"total_gb": round(total / 1e9, 1), "used_gb": round((total - avail) / 1e9, 1),
                    "available_gb": round(avail / 1e9, 1), "cache_gb": round((mi.get("Cached", 0) + mi.get("Buffers", 0)) / 1e9, 1),
                    "agent_gb": round(agent_bytes, 2), "pct": round(100.0 * (total - avail) / total, 1) if total else 0},
         "disk": {"mount": root["mount"], "kind": root["kind"], "total_gb": root["total_gb"], "used_gb": root["used_gb"],
                  "free_gb": root["free_gb"], "pct": root["pct"]} if root else {},
         "network": {"mb_s": _net_mb_s(now)},
         "processes": {"count": count, "top": top}, "volumes": vols, "connections": _established()}
    if now - _state["diag_at"] > 15 or _state["diag"] is None:
        _state["diag"], _state["diag_at"] = _diagnostics(s), now
    s["diagnostics"] = _state["diag"]
    return s


def _loop():
    while True:
        t0 = time.time()
        try:
            s = _sample()
            with _lock:
                _samples.append(s)
        except Exception:
            import traceback
            traceback.print_exc()
        time.sleep(max(0.2, INTERVAL - (time.time() - t0)))


def snapshot():
    with _lock:
        samples = list(_samples)
    if not samples:
        s = _sample()
        with _lock:
            _samples.append(s)
        samples = [s]
    last = dict(samples[-1])
    slug = company.current_slug()
    if slug != company.MAIN:   # the sampler runs for the main company: any other company gets its own diagnostics
        hit = _co_diag.get(slug)
        if not hit or time.time() - hit[0] > 15:
            hit = _co_diag[slug] = (time.time(), _diagnostics(last))
        last["diagnostics"] = hit[1]
    last["age_s"] = round(time.time() - last["sampled_at"], 1)
    last["history"] = {"cpu": [x["cpu"]["pct"] for x in samples], "ram": [x["memory"]["pct"] for x in samples],
                       "disk": [x["disk"].get("pct") for x in samples], "network": [x["network"]["mb_s"] for x in samples]}
    import server
    last["server"] = {"uptime_s": round(time.time() - server.STARTED, 1)}
    return last


def register(route, ApiError):
    threading.Thread(target=_loop, daemon=True, name="health-sampler").start()

    @route("GET", "/api/health")
    def health(req, query, body):
        # The keys are at the TOP LEVEL: a "health" wrapper leaves the page
        # designed and the Cockpit's meters dead, silently.
        return snapshot()

    @route("GET", "/api/health/agents")
    def agent_health(req, query, body):
        report = None
        if company.current_slug() == company.MAIN:
            try:
                report = json.loads((store.DATA / "runs" / "agent-health-latest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"report": report, "interval_s": 3600}
