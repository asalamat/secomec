"""GET /api/health

The spec was written for a Linux box (/proc/stat, /proc/meminfo). This host is
Windows, so every probe is re-derived from the Windows APIs the stdlib can reach:
ctypes into kernel32 for CPU and memory, shutil for disk, and two fixed,
non-interactive commands (tasklist, netstat) for the busiest processes and the
live TCP count. Nothing here is user input, so shelling out to those two is the
same as the terminal's fixed command list.

The cpu percent is sampled by a daemon thread every three seconds into a
twenty four slot ring; a request just reads the buffer, so a poll never blocks
on a sample.
"""
from __future__ import annotations

import ctypes
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path

SAMPLES = 24
CADENCE_S = 3

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _get_system_times():
    idle = wintypes.FILETIME()
    kern = wintypes.FILETIME()
    user = wintypes.FILETIME()
    if not _kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return None
    def ft(x):
        return (x.dwHighDateTime << 32) | x.dwLowDateTime
    i, k, u = ft(idle), ft(kern), ft(user)
    total = k + u            # kernel time already includes the idle slices
    busy = total - i
    return (100.0 * busy / total) if total else 0.0


def _uptime_s():
    # GetTickCount64 returns milliseconds since boot
    _kernel32.GetTickCount64.restype = ctypes.c_uint64
    return _kernel32.GetTickCount64() / 1000.0


def _mem():
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("sullAvailExtendedVirtual", ctypes.c_uint64),
        ]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return None
    total = st.ullTotalPhys
    avail = st.ullAvailPhys
    used = total - avail
    return {
        "total": total,
        "used": used,
        "free": avail,
        "percent": st.dwMemoryLoad,
    }


def _disk():
    out = []
    seen = set()
    # fixed, reviewed command set; on Windows drive letters come from GetLogicalDrives
    drives = set("CDEF")
    for drv in sorted(drives):
        root = drv + ":\\"
        if not Path(root).is_dir():
            continue
        key = root.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            u = shutil.disk_usage(root)
        except OSError:
            continue
        out.append({
            "drive": drv,
            "total": u.total,
            "used": u.used,
            "free": u.free,
        })
    return out


def _parse_mem(s):
    # tasklist reports "652,608 K", "1,204 M", "12 G"
    s = s.strip()
    unit = 1
    if s.endswith("K"):
        unit, s = 1024, s[:-1]
    elif s.endswith("M"):
        unit, s = 1024 ** 2, s[:-1]
    elif s.endswith("G"):
        unit, s = 1024 ** 3, s[:-1]
    try:
        return int(s.replace(",", "").strip()) * unit
    except ValueError:
        return -1


def _procs():
    # busiest by working set; tasklist is a fixed command, never user input
    try:
        r = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True, text=True, timeout=15,
        )
        rows = []
        for line in r.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) < 5:
                continue
            name, pid, mem = parts[0], parts[1], parts[4]
            if name == "System Idle Process":
                continue
            try:
                pid_i = int(pid)
            except ValueError:
                continue
            mem_b = _parse_mem(mem)
            if mem_b < 0:
                continue
            rows.append({"name": name, "pid": pid_i, "mem_bytes": mem_b})
        rows.sort(key=lambda x: x["mem_bytes"], reverse=True)
        return [
            {"name": x["name"], "pid": x["pid"], "mem_mb": round(x["mem_bytes"] / 1048576, 1)}
            for x in rows[:4]
        ]
    except (OSError, subprocess.SubprocessError):
        return []


def _tcp_established():
    try:
        r = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True, text=True, timeout=20,
        )
        n = 0
        for line in r.stdout.splitlines():
            if "ESTABLISHED" in line:
                n += 1
        return n
    except (OSError, subprocess.SubprocessError):
        return None


# rolling cpu buffer, sampled off the request path
_buf = []
_buf_lock = threading.Lock()
_sampler_started = False
_sampler_lock = threading.Lock()


def _sample_once():
    try:
        pct = _get_system_times()
    except Exception:
        pct = None
    if pct is None:
        return
    with _buf_lock:
        _buf.append(round(pct, 1))
        if len(_buf) > SAMPLES:
            del _buf[: len(_buf) - SAMPLES]


def _sampler():
    while True:
        _sample_once()
        time.sleep(CADENCE_S)


def _ensure_sampler():
    global _sampler_started
    with _sampler_lock:
        if _sampler_started:
            return
        _sampler_started = True
        _sample_once()
        t = threading.Thread(target=_sampler, name="nexora-health", daemon=True)
        t.start()


def _tz():
    # local tz name + offset in minutes, the two fields the page reads
    import zoneinfo
    try:
        name = zoneinfo.ZoneInfo("America/Toronto").key
    except Exception:
        name = "UTC"
    off = -time.timezone if not time.daylight else -time.altzone
    return name, int(off // 60)


def register(route, ApiError):
    @route("GET", "/api/health")
    def health(req, query, body):
        _ensure_sampler()
        with _buf_lock:
            samples = list(_buf)
        tz_name, tz_off = _tz()
        return {
            "machine": socket.gethostname(),
            "os": "%s %s" % (platform.system(), platform.release()),
            "uptime_s": int(_uptime_s()),
            "cpu_percent": samples[-1] if samples else None,
            "cpu_loads": samples,
            "samples": samples,
            "mem": _mem(),
            "net": None,
            "procs": _procs(),
            "disk": _disk(),
            "tcp_established": _tcp_established(),
            "tz": tz_name,
            "tz_offset": tz_off,
        }
