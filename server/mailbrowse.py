"""Browse the law firm's Yahoo mailbox from the dashboard and import chosen emails into the case files.

Read-only on the mailbox: folders are opened read-only and messages fetched with BODY.PEEK, so nothing is marked
read, moved or deleted. An imported email becomes a readable .md note (headers, body, attachment list), the
untouched original as .eml, and its attachments, in Matters/<matter>/Emails/ (or Mailbox/<folder>/ when it
belongs to no case yet). The same email is never imported twice into the same place (matched by Message-ID).
"""
import base64
import email
import email.policy
import email.utils
import html
import json
import os
import re
import secrets
import threading
import time

import attachments
import company
import firmail
import store

VAULT = company.LazyPath("vault") / "NEXORA"
PAGE = 50
MAX_ATTACHMENT = 25 * 1024 * 1024
MAX_JOB = 20000
JOBS = {}
_jobs_lock = threading.Lock()
_folder_cache = {}


# -- IMAP folder names are modified UTF-7 ---------------------------------------------------
def _b64decode(s):
    s = s.replace(",", "/")
    return base64.b64decode(s + "=" * (-len(s) % 4)).decode("utf-16-be")


def decode_name(raw):
    return re.sub(r"&([^-]*)-", lambda m: "&" if not m.group(1) else _b64decode(m.group(1)), raw)


def _folders(i):
    typ, data = i.list()
    out = []
    for line in data or []:
        if not line:
            continue
        s = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
        m = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$', s)
        if not m:
            continue
        name = m.group("name").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if "\\Noselect" in m.group("flags"):
            continue
        out.append(name)
    return out


def _quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _select(i, folder):
    """Open a folder read-only, but only one the server itself listed."""
    if folder not in _folders(i):
        raise ValueError("No such folder")
    typ, data = i.select(_quote(folder), readonly=True)
    if typ != "OK":
        raise ValueError("Could not open that folder")
    return int((data[0] or b"0").decode() or 0)


# -- listing ---------------------------------------------------------------------------------
_counts = {"at": 0.0, "val": {}, "busy": False}


def _refresh_counts(names):
    """STATUS is one round trip per folder (about a third of a second each): done in the background, kept for 5 minutes."""
    try:
        i = firmail._imap()
        try:
            for name in names:
                typ, data = i.status(_quote(name), "(MESSAGES)")
                m = re.search(rb"MESSAGES (\d+)", data[0]) if typ == "OK" and data and data[0] else None
                if m:
                    _counts["val"][name] = int(m.group(1))
        finally:
            i.logout()
        _counts["at"] = time.time()
    except Exception:
        pass
    finally:
        _counts["busy"] = False


def folders():
    """Names at once; message counts fill in from the background refresh (counts_ready says when it has finished)."""
    i = firmail._imap()
    try:
        names = _folders(i)
    finally:
        i.logout()
    stale = time.time() - _counts["at"] > 300
    if stale and not _counts["busy"]:
        _counts["busy"] = True
        company.spawn(_refresh_counts, names, daemon=True, name="mail-counts").start()
    out = [{"name": n, "label": decode_name(n), "count": _counts["val"].get(n)} for n in names]
    out.sort(key=lambda f: (f["name"].upper() != "INBOX", f["label"].lower()))
    return out, not _counts["busy"]


def _search_args(q):
    q = (q or "").strip()
    if not q:
        return ["ALL"], None
    if q.isascii():
        s = _quote(q)
        return ["OR", "OR", "FROM", s, "SUBJECT", s, "TEXT", s], None
    return ["OR", "OR", "FROM", q.encode(), "SUBJECT", q.encode(), "TEXT", q.encode()], "UTF-8"


def _uids(i, q):
    args, charset = _search_args(q)
    typ, data = i.uid("SEARCH", *(["CHARSET", charset] if charset else []), *args)
    if typ != "OK":
        raise ValueError("The mail server could not run that search")
    return [int(x) for x in (data[0] or b"").split()]


def _headers(i, ids, by_seq=False):
    """uid -> {from, subject, date, size}, for a short list of uids (or of sequence numbers)."""
    out = {}
    if not ids:
        return out
    cmd = (lambda *a: i.fetch(*a)) if by_seq else (lambda *a: i.uid("FETCH", *a))
    typ, data = cmd(",".join(str(u) for u in ids), "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT)])")
    for part in data or []:
        if not isinstance(part, tuple):
            continue
        meta = part[0].decode("utf-8", "replace")
        u = re.search(r"UID (\d+)", meta)
        if not u:
            continue
        size = re.search(r"RFC822\.SIZE (\d+)", meta)
        m = email.message_from_bytes(part[1], policy=email.policy.default)
        out[int(u.group(1))] = {"uid": int(u.group(1)), "from": str(m["From"] or "")[:120], "to": str(m["To"] or "")[:120],
                                "subject": str(m["Subject"] or "(no subject)")[:200], "date": str(m["Date"] or "")[:40],
                                "size": int(size.group(1)) if size else 0}
    return out


def _all_uids(i):
    """Every uid in the open folder. Yahoo's SEARCH stops at 10,000 results, so ask for the uids by position instead."""
    typ, data = i.fetch("1:*", "(UID)")
    return sorted(int(m) for line in data or [] if line for m in re.findall(rb"UID (\d+)", line if isinstance(line, bytes) else line[0]))


def messages(folder, page=1, q=""):
    i = firmail._imap()
    try:
        n = _select(i, folder)
        page = max(1, int(page))
        if not (q or "").strip():   # no search: page by position, newest first, however large the folder
            hi = n - (page - 1) * PAGE
            seqs = list(range(hi, max(0, hi - PAGE), -1))
            h = _headers(i, seqs, by_seq=True)
            msgs = sorted(h.values(), key=lambda x: -x["uid"])
            return {"folder": folder, "total": n, "page": page, "pages": max(1, -(-n // PAGE)), "messages": msgs}
        uids = sorted(_uids(i, q), reverse=True)   # uids grow with arrival: newest first
        chunk = uids[(page - 1) * PAGE: page * PAGE]
        h = _headers(i, chunk)
        return {"folder": folder, "total": len(uids), "page": page, "pages": max(1, -(-len(uids) // PAGE)),
                "messages": [h[u] for u in chunk if u in h]}
    finally:
        i.logout()


def _body(m):
    part = m.get_body(preferencelist=("plain", "html"))
    if part is None:
        return "(no text part)"
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def preview(folder, uid):
    i = firmail._imap()
    try:
        _select(i, folder)
        typ, data = i.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
        if raw is None:
            raise ValueError("That message is gone")
        m = email.message_from_bytes(raw, policy=email.policy.default)
        atts = [{"name": p.get_filename() or "attachment", "size": len(p.get_payload(decode=True) or b"")} for p in m.iter_attachments()]
        return {"uid": int(uid), "from": str(m["From"] or ""), "to": str(m["To"] or ""), "cc": str(m["Cc"] or ""), "date": str(m["Date"] or ""),
                "subject": str(m["Subject"] or ""), "body": _body(m)[:20000], "attachments": atts}
    finally:
        i.logout()


# -- import ----------------------------------------------------------------------------------
def _slug(s, n=50):
    return (re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-")[:n].strip("-")) or "no-subject"


def _fname(s):
    s = re.sub(r"[^A-Za-z0-9._ -]+", "_", os.path.basename(s or "")).strip(" .") or "attachment"
    return s[:100]


def target_dir(matter, folder):
    import cases
    if matter:
        if not cases.MATTER_RE.match(matter):
            raise ValueError("matter must be 2-40 letters, digits, - or _")
        d = cases.MATTERS / matter
        if not d.is_dir():
            raise ValueError("No case file for " + matter)
        return d / "Emails"
    return VAULT / "Mailbox" / _slug(decode_name(folder), 40)


def _save_one(raw, folder, uid, dest, index):
    m = email.message_from_bytes(raw, policy=email.policy.default)
    key = (str(m["Message-ID"] or "").strip()) or "%s#%s" % (folder, uid)
    if key in index:
        return "skipped"
    try:
        when = email.utils.parsedate_to_datetime(str(m["Date"]))
        stamp = when.strftime("%Y-%m-%d-%H%M")
    except Exception:
        stamp = "undated"
    base = "%s-%s-%s" % (stamp, uid, _slug(str(m["Subject"] or "")))
    (dest / "eml").mkdir(parents=True, exist_ok=True)
    (dest / "eml" / (base + ".eml")).write_bytes(raw)
    atts = []
    for p in m.iter_attachments():
        data = p.get_payload(decode=True) or b""
        name = _fname(p.get_filename())
        if len(data) > MAX_ATTACHMENT:
            atts.append("%s (%d KB, too large to copy, it is in the .eml)" % (name, len(data) // 1024))
            continue
        (dest / "attachments").mkdir(exist_ok=True)
        rel = "attachments/%s-%s-%s" % (uid, secrets.token_hex(2), name)
        (dest / rel).write_bytes(data)
        atts.append("%s (%d KB) -> %s" % (name, max(1, len(data) // 1024), rel))
    md = "# %s\n\n- **From:** %s\n- **To:** %s\n%s- **Date:** %s\n- **Mailbox folder:** %s\n- **Message-ID:** %s\n- **Imported:** %s\n- **Original:** eml/%s.eml\n%s\n---\n\n%s\n" % (
        str(m["Subject"] or "(no subject)"), m["From"] or "", m["To"] or "",
        ("- **Cc:** %s\n" % m["Cc"]) if m["Cc"] else "", m["Date"] or "", decode_name(folder), key,
        time.strftime("%Y-%m-%d %H:%M"), base, ("- **Attachments:**\n" + "".join("  - %s\n" % a for a in atts)) if atts else "", _body(m))
    (dest / (base + ".md")).write_text(md, encoding="utf-8")
    index[key] = base + ".md"
    return "saved"


def _run(job, folder, uids, matter):
    try:
        dest = target_dir(matter, folder)
        dest.mkdir(parents=True, exist_ok=True)
        ipath = dest / ".mail-index.json"
        try:
            index = json.loads(ipath.read_text())
        except (OSError, ValueError):
            index = {}
        i = firmail._imap()
        try:
            _select(i, folder)
            for n, u in enumerate(uids, 1):
                if job["cancel"]:
                    job["state"] = "cancelled"
                    break
                try:
                    typ, data = i.uid("FETCH", str(u), "(BODY.PEEK[])")
                    raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
                    if raw is None:
                        raise ValueError("message %s is gone" % u)
                    job[_save_one(raw, folder, u, dest, index)] += 1
                except Exception as e:
                    job["errors"].append("%s: %s" % (u, e))
                    job["errors"] = job["errors"][-20:]
                    job["failed"] += 1
                job["done"] = n
                if n % 10 == 0:
                    ipath.write_text(json.dumps(index))
        finally:
            ipath.write_text(json.dumps(index))
            i.logout()
        try:
            job["attachments"] = attachments.index(dest)
        except Exception as e:
            job["errors"].append("attachments: %s" % e)
        if job["state"] == "running":
            job["state"] = "done"
        store.audit("operator", "mailbox.import", {"folder": folder, "matter": matter or "", "saved": job["saved"], "skipped": job["skipped"], "failed": job["failed"]})
    except Exception as e:
        job["state"], job["error"] = "failed", str(e)


def start_import(folder, uids, matter="", whole_folder=False, q=""):
    dest = target_dir(matter, folder)   # fail early on a bad matter
    i = firmail._imap()
    try:
        _select(i, folder)
        if whole_folder:
            uids = sorted(_uids(i, q) if (q or "").strip() else _all_uids(i))
        else:
            have = set(_all_uids(i))
            uids = sorted({int(u) for u in uids if int(u) in have})
    finally:
        i.logout()
    if not uids:
        raise ValueError("Nothing to import")
    if len(uids) > MAX_JOB:
        raise ValueError("That is %d emails; import at most %d at a time (search or pick a smaller set)" % (len(uids), MAX_JOB))
    job = {"id": secrets.token_hex(4), "state": "running", "folder": folder, "matter": matter or "", "total": len(uids), "done": 0, "saved": 0,
           "skipped": 0, "failed": 0, "errors": [], "cancel": False, "started": time.time(), "where": str(dest).split("/NEXORA/", 1)[-1]}
    with _jobs_lock:
        for k in [k for k, v in JOBS.items() if v["state"] != "running" and time.time() - v["started"] > 3600]:
            del JOBS[k]
        JOBS[job["id"]] = job
    company.spawn(_run, job, folder, uids, matter or "", daemon=True, name="mail-import").start()
    return job


def _index_matter(matter):
    if not matter:
        raise ValueError("Say which case")
    return attachments.index(target_dir(matter, ""))


def _public(j):
    return {k: v for k, v in j.items() if k != "cancel"}


def register(route, ApiError):
    def guard(fn, *a):
        try:
            return fn(*a)
        except ValueError as e:
            raise ApiError(400, str(e))
        except OSError as e:
            raise ApiError(502, "Could not reach the mailbox: %s" % e)
        except Exception as e:
            if e.__class__.__module__.startswith("imaplib"):
                raise ApiError(502, "The mail server said: %s" % e)
            raise

    @route("GET", "/api/mailbox/folders")
    def get_folders(req, query, body):
        fl, ready = guard(folders)
        return {"folders": fl, "counts_ready": ready, "account": firmail.USER}

    @route("GET", "/api/mailbox/messages")
    def get_messages(req, query, body):
        return guard(messages, query.get("folder", ""), query.get("page", "1") or 1, query.get("q", ""))

    @route("GET", "/api/mailbox/message")
    def get_message(req, query, body):
        if not re.fullmatch(r"\d{1,12}", query.get("uid", "")):
            raise ApiError(400, "uid must be a number")
        return guard(preview, query.get("folder", ""), query["uid"])

    @route("POST", "/api/mailbox/import")
    def post_import(req, query, body):
        uids = body.get("uids") or []
        if not body.get("all") and not (isinstance(uids, list) and uids and all(isinstance(u, int) for u in uids)):
            raise ApiError(400, "Pick at least one email")
        job = guard(start_import, body.get("folder", ""), uids, str(body.get("matter") or "").strip(), bool(body.get("all")), str(body.get("q") or ""))
        return {"job": _public(job)}

    @route("POST", "/api/mailbox/index")
    def post_index(req, query, body):
        return guard(_index_matter, str(body.get("matter") or "").strip())

    @route("GET", "/api/mailbox/job")
    def get_job(req, query, body):
        j = JOBS.get(query.get("id", ""))
        if not j:
            raise ApiError(404, "No such import")
        return {"job": _public(j)}

    @route("POST", "/api/mailbox/job/cancel")
    def cancel_job(req, query, body):
        j = JOBS.get(str(body.get("id")))
        if not j:
            raise ApiError(404, "No such import")
        j["cancel"] = True
        return {"job": _public(j)}
