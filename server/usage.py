"""Token use and what was saved, for the Health page. Read from each agent's session database; nothing is estimated except where it says so.

Used     = fresh input + output (full price) plus cached input (read from the provider's prompt cache at a fraction of the price).
Saved    = three measured things, kept apart because they are different:
  cached  tokens the provider served from its prompt cache (read at a fraction of the price) instead of processing again;
  local   tokens run on the local models (no cloud charge at all);
  digest  tokens an agent skips by reading a local-model digest instead of the original document (about 4 characters per token, per read).
"""
import pathlib
import sqlite3
import time

import company
import roster

WINDOWS = (("24 hours", 86400), ("7 days", 7 * 86400), ("30 days", 30 * 86400))
VAULT = company.LazyPath("vault") / "NEXORA"


def _is_local(model, url):
    return "11434" in (url or "") or "localhost" in (url or "") or str(model or "").lower().startswith(("qwen", "llama", "ornith"))


def _sessions(since):
    rows = []
    for p in roster.seats():
        db = roster._home(p) / "state.db"
        if not db.exists():
            continue
        try:
            c = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
            try:
                for r in c.execute("SELECT model, billing_base_url, COALESCE(input_tokens,0), COALESCE(output_tokens,0), COALESCE(cache_read_tokens,0), "
                                   "COALESCE(actual_cost_usd, estimated_cost_usd, 0) FROM sessions WHERE started_at >= ?", (since,)):
                    rows.append(("lead" if p == "default" else p,) + tuple(r))
            finally:
                c.close()
        except sqlite3.Error:
            continue
    return rows


def digest_savings():
    """Per-read saving of every digest in the vault: original text tokens minus digest tokens."""
    out = []
    root = VAULT / "Matters"
    try:
        digests = list(root.glob("*/Emails/DIGEST/*.md"))
    except OSError:
        return out
    for d in digests:
        src = d.parent.parent / "attachments" / "text" / (d.stem + ".txt")
        try:
            a, b = src.stat().st_size, d.stat().st_size
        except OSError:
            continue
        out.append({"matter": d.parts[-4], "name": d.stem, "original_tokens": a // 4, "digest_tokens": b // 4, "saved_per_read": max(0, (a - b) // 4)})
    return out


def summary():
    now = time.time()
    rows = _sessions(now - WINDOWS[-1][1])
    # rows: agent, model, base_url, in, out, cache_read, cost ; started_at was filtered in SQL, windows are re-cut below
    out = {"windows": [], "by_agent": [], "digests": digest_savings(), "as_of": now}
    for label, secs in WINDOWS:
        sel = _sessions(now - secs) if secs != WINDOWS[-1][1] else rows
        inp, outp, cached = sum(r[3] for r in sel), sum(r[4] for r in sel), sum(r[5] for r in sel)
        local = sum(r[3] + r[4] + r[5] for r in sel if _is_local(r[1], r[2]))
        cloud_cached = sum(r[5] for r in sel if not _is_local(r[1], r[2]))
        cloud_in = sum(r[3] + r[5] for r in sel if not _is_local(r[1], r[2]))
        out["windows"].append({"label": label, "sessions": len(sel), "used": inp + outp + cached, "fresh": inp + outp, "cached": cached, "local": local,
                               "cloud_cached": cloud_cached, "cloud_cache_pct": round(100.0 * cloud_cached / cloud_in, 1) if cloud_in else 0.0,
                               "cost_usd": round(sum(r[6] for r in sel), 2)})
    agents = {}
    for r in rows:
        a = agents.setdefault(r[0], {"agent": r[0], "model": r[1], "used": 0, "cached": 0})
        a["used"] += r[3] + r[4] + r[5]
        a["cached"] += r[5]
    out["by_agent"] = sorted(agents.values(), key=lambda a: -a["used"])[:8]
    return out


def register(route, ApiError):
    @route("GET", "/api/usage")
    def get_usage(req, query, body):
        return summary()
