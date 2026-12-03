"""Leads for the portal: the prospect notes the agents write, read back as rows to show in tables and charts.

Reads every NEXORA/*leads*.md of the current company. The format the Lead Generation agent writes:
  ## List A - Customers ...      ## List B - Partners ...
  1. Name (detail) - Town                       (customers: sub-bullets "- Does:", "- Why ...:", "- Evidence:", "- Website:", "- Published contact:")
  1. Name - Town. Free text. Source: https://...    (partners: one line)
Nothing here writes; the note stays the source of truth, so a new run of the agent shows up by itself.
"""
import re
import time

import company

NOTES = company.LazyPath("vault") / "NEXORA"
TOWNS = ("Richmond Hill", "Markham", "Vaughan", "Concord", "Newmarket", "Aurora", "Stouffville", "King City", "Georgina", "East Gwillimbury", "Woodbridge", "Thornhill", "Toronto", "North York", "Barrie")
INDUSTRY = (("Accounting", r"cpa|accounting|audit"), ("Dental", r"dental|dentist"), ("Legal", r"\blaw\b|llp|legal"), ("Engineering", r"engineering|structural"), ("Managed IT", r"managed it|msp|\bit\b"))
URL = re.compile(r"https?://[^\s)>\]]+")
ITEM = re.compile(r"^(\d+)\.\s+(.*)$")
BULLET = re.compile(r"^\s+-\s+([^:]+):\s*(.*)$")


def _town(text):
    hits = [(m.start(), t) for t in TOWNS for m in [re.search(r"\b" + t + r"\b", text, re.I)] if m]
    return min(hits)[1] if hits else "Other"   # the first one named: "Markham / Richmond Hill office" is Markham


def _industry(text):
    for name, rx in INDUSTRY:
        if re.search(rx, text, re.I):
            return name
    return "Other"


def parse(md):
    """Rows from one note: [{kind, name, town, industry, text, why, links, contact, size}] and the note's own caveat line."""
    rows, kind, cur = [], None, None
    for ln in md.splitlines():
        if ln.startswith("## "):
            low = ln.lower()
            kind = "customer" if "list a" in low or "customer" in low else "partner" if "list b" in low or "partner" in low else None
            cur = None
            continue
        if kind is None:
            continue
        m = ITEM.match(ln)
        if m:
            head = m.group(2)
            cur = {"kind": kind, "name": "", "town": "", "industry": "", "text": "", "why": "", "links": [], "contact": "", "size": "unknown"}
            rows.append(cur)
            name, _, rest = re.sub(r"\s+-\s+", " - ", head).partition(" - ")
            cur["name"] = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
            cur["industry"] = _industry(head) if kind == "customer" else "Managed IT"
            cur["town"] = _town(rest or head)
            cur["text"] = rest.split(" Source:")[0].strip() if kind == "partner" else ""
            cur["links"] = URL.findall(head)
            sz = re.search(r"(\d+)\s*(?:employees|staff)|about (\d+) (?:staff|employees)", head, re.I)
            if sz:
                cur["size"] = sz.group(1) or sz.group(2)
            continue
        b = BULLET.match(ln)
        if b and cur is not None:
            key, val = b.group(1).lower(), b.group(2)
            if key.startswith("why"):
                cur["why"] = val
            elif key == "does":
                cur["text"] = val
                cur["industry"] = _industry(cur["name"] + " " + val) if cur["industry"] == "Other" else cur["industry"]
            elif key.startswith("published contact"):
                cur["contact"] = val
            cur["links"] += URL.findall(val)
    for r in rows:
        r["links"] = list(dict.fromkeys(r["links"]))[:4]
        sz = re.search(r"(\d+)\s*(?:employees|staff)|about (\d+)", r["why"] + " " + r["text"], re.I)
        if r["size"] == "unknown" and sz:
            r["size"] = sz.group(1) or sz.group(2)
    note = next((ln for ln in md.splitlines() if ln.lower().startswith("prospects for")), "")
    return rows, note


def leads():
    rows, notes = [], []
    try:
        files = sorted(NOTES.glob("*leads*.md"))
    except OSError:
        files = []
    for f in files:
        r, note = parse(f.read_text(encoding="utf-8", errors="replace"))
        r = [x for x in r if x["kind"] == "customer"]   # this company sells only CortexHQ.AI's own services: partner MSPs are not shown
        for x in r:
            x["file"] = f.name
        rows += r
        notes.append({"file": f.name, "updated": f.stat().st_mtime, "about": note[:400]})
    def count(key, kind=None):
        out = {}
        for x in rows:
            if kind is None or x["kind"] == kind:
                out[x[key]] = out.get(x[key], 0) + 1
        return sorted(out.items(), key=lambda kv: -kv[1])
    return {"leads": rows, "notes": notes, "now": time.time(),
            "by_town": count("town"), "by_industry": count("industry", "customer"),
            "customers": len(rows)}


def register(route, ApiError):
    @route("GET", "/api/leads")
    def get_leads(req, query, body):
        return leads()
