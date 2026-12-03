"""A company's mailbox: list, read and send. Used by the mail tools the agents call and by bin/yahoo-mail.py.

The law firm's is Yahoo (the defaults below). Any other company has its own <companies>/<slug>/mail.json:
  {"user": "me@gmail.com", "pass_file": "~/.config/nexora/x.pass", "imap": "imap.gmail.com", "smtp": "smtp.gmail.com", "append_sent": false}
The login is read from the pass file and never printed. Sending needs a named approver, is logged to the company's
vault (NEXORA/Email-log.md) and, where the provider does not do it itself (Yahoo), is copied to the Sent folder.
A company without a mail.json has no mailbox: it never falls back to the law firm's.
"""
import email
import email.header
import email.policy
import html
import imaplib
import os
import pathlib
import json
import re
import secrets
import smtplib
import urllib.parse
import urllib.request
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

USER = "a_salamat@yahoo.com"
_PASS = pathlib.Path.home() / ".config/himalaya/yahoo.pass"
LOG = pathlib.Path(os.environ.get("NEXORA_MAIL_LOG") or pathlib.Path.home() / "nexora-companies/lawfirm/vault/NEXORA/Email-log.md")
ADDR = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def _acct():
    """The account of the current company (NEXORA_COMPANY in an agent's tool process, else the request's company)."""
    slug = os.environ.get("NEXORA_COMPANY") or ""
    if not slug:
        try:
            import company
            slug = company.current_slug()
        except Exception:
            slug = ""
    default = {"user": USER, "pass": _PASS, "imap": "imap.mail.yahoo.com", "smtp": "smtp.mail.yahoo.com", "append_sent": True, "log": LOG, "drafts": DRAFTS, "env": ENV}
    if slug in ("", "main", "lawfirm"):
        return default
    import company
    base = company.ROOT / slug
    try:
        cfg = json.loads((base / "mail.json").read_text())
        user = cfg["user"]
    except (OSError, ValueError, KeyError):
        raise RuntimeError("No email account is set up for this company yet")
    return {"user": user, "pass": pathlib.Path(os.path.expanduser(cfg.get("pass_file") or "")), "imap": cfg.get("imap") or "imap.gmail.com",
            "smtp": cfg.get("smtp") or "smtp.gmail.com", "append_sent": bool(cfg.get("append_sent", False)),
            "log": base / "vault" / "NEXORA" / "Email-log.md", "drafts": base / "mail-drafts.json", "env": base / "hermes" / ".env"}


def _pw():
    try:
        return _acct()["pass"].read_text().strip()
    except OSError:
        raise RuntimeError("The mailbox password is not saved yet")


def _imap():
    a = _acct()
    i = imaplib.IMAP4_SSL(a["imap"], 993, timeout=30)
    i.login(a["user"], _pw())
    return i


def _dec(v):
    return str(email.header.make_header(email.header.decode_header(v or "")))


def _hdr_lines(i, ids):
    """id | date | from | subject for a list of sequence numbers, newest first, in ONE round trip."""
    if not ids:
        return []
    typ, data = i.fetch(",".join(str(x) for x in ids), "(BODY.PEEK[HEADER.FIELDS (DATE FROM SUBJECT)])")
    rows = {}
    for part in data or []:
        if isinstance(part, tuple):
            mid = part[0].split()[0].decode()
            m = email.message_from_bytes(part[1])
            rows[int(mid)] = "%s | %s | %s | %s" % (mid, _dec(m["Date"])[:25], _dec(m["From"])[:45], _dec(m["Subject"])[:80])
    return [rows[x] for x in sorted(rows, reverse=True)]


def inbox(n=10, folder="INBOX", skip=0, query=""):
    """n messages, newest first, one per line: id | date | from | subject. skip=50 gives the next older 50, and
    query searches sender, subject and text, so an old email can be found. Read-only."""
    n, skip = max(1, min(int(n), 50)), max(0, int(skip or 0))
    i = _imap()
    try:
        typ, _ = i.select('"%s"' % str(folder).replace('"', ""), readonly=True)
        if typ != "OK":
            raise ValueError("No such folder: %s" % folder)
        q = str(query or "").strip()
        if q:
            qq = '"%s"' % q.replace("\\", "").replace('"', "")
            ids = [int(x) for x in i.search(None, "OR", "OR", "FROM", qq, "SUBJECT", qq, "TEXT", qq)[1][0].split()]
        else:
            ids = [int(x) for x in i.search(None, "ALL")[1][0].split()]
        total = len(ids)
        chunk = ids[max(0, total - skip - n): total - skip] if total > skip else []
        lines = _hdr_lines(i, chunk)
        head = "%d message(s) %s; showing %d" % (total, ("matching '%s'" % q) if q else "in " + folder, len(lines))
        if total > skip + n:
            head += ". For older ones call again with skip=%d" % (skip + n)
        return head + "\n" + ("\n".join(lines) if lines else "Nothing to show.")
    finally:
        i.logout()


def read(mid, folder="INBOX"):
    if not re.fullmatch(r"\d{1,9}", str(mid)):
        raise ValueError("id must be the number shown by inbox")
    i = _imap()
    try:
        typ, _ = i.select('"%s"' % str(folder).replace('"', ""), readonly=True)
        if typ != "OK":
            raise ValueError("No such folder: %s" % folder)
        data = i.fetch(str(mid), "(BODY.PEEK[])")[1]
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), None)
        if raw is None:
            raise ValueError("No message with id %s in %s" % (mid, folder))
        m = email.message_from_bytes(raw, policy=email.policy.default)   # the legacy parser has no get_body
        part = m.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part else "(no text part)"
        if part is not None and part.get_content_type() == "text/html":
            body = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"(?is)<(script|style).*?</\1>", "", body)))
            body = re.sub(r"\n{3,}", "\n\n", body).strip()
        atts = [p.get_filename() for p in m.iter_attachments() if p.get_filename()]
        return "From: %s\nTo: %s\nDate: %s\nSubject: %s\n%s\n%s" % (m["From"], m["To"], m["Date"], m["Subject"],
                                                                 ("Attachments: " + ", ".join(atts) + "\n") if atts else "", body[:8000])
    finally:
        i.logout()


def _send(to, subject, body, approved_by, matter="", cc=""):
    if not str(approved_by or "").strip():
        raise ValueError("approved_by must name the person who approved this email")
    if not ADDR.match(str(to or "").strip()):
        raise ValueError("to must be exactly one email address")
    if cc and not ADDR.match(cc.strip()):
        raise ValueError("cc must be exactly one email address")
    if not str(subject or "").strip() or not str(body or "").strip():
        raise ValueError("subject and body are required")
    to = to.strip()
    m = EmailMessage()
    a = _acct()
    m["From"], m["To"], m["Subject"] = a["user"], to, str(subject).strip()
    m["Date"], m["Message-ID"] = formatdate(localtime=True), make_msgid(domain=a["user"].split("@")[-1])
    if cc:
        m["Cc"] = cc.strip()
    m.set_content(str(body).replace("\\n", "\n"))
    with smtplib.SMTP_SSL(a["smtp"], 465, timeout=30) as s:
        s.login(a["user"], _pw())
        s.send_message(m)
    note = ""
    try:  # Yahoo does not file SMTP sends in Sent by itself; Gmail does
        if a["append_sent"]:
            i = _imap()
            try:
                i.append("Sent", "\\Seen", imaplib.Time2Internaldate(time.time()), m.as_bytes())
            finally:
                i.logout()
    except Exception as e:
        note = " (not copied to the Sent folder: %s)" % e
    a["log"].parent.mkdir(parents=True, exist_ok=True)
    with open(a["log"], "a", encoding="utf-8") as f:
        f.write("- %s · to %s%s · \"%s\" · matter %s · approved by %s\n" % (time.strftime("%Y-%m-%d %H:%M"), to, " cc " + cc if cc else "",
                str(subject).strip()[:100], matter or "-", approved_by))
    return "Sent to " + to + note


# ---- approval: a draft waits for a one-time code that only reaches the operator, on Telegram ----
DRAFTS = pathlib.Path(os.environ.get("NEXORA_MAIL_DRAFTS") or pathlib.Path.home() / "nexora-companies/lawfirm/mail-drafts.json")
ENV = pathlib.Path(os.environ.get("NEXORA_MAIL_ENV") or pathlib.Path.home() / "nexora-companies/lawfirm/hermes/.env")
EXPIRES = 24 * 3600
MAX_TRIES = 3


def _env(key):
    try:
        lines = _acct()["env"].read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return ""


def _load():
    try:
        return json.loads(_acct()["drafts"].read_text())
    except (OSError, ValueError):
        return {}


def _save(d):
    dst = _acct()["drafts"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, dst)


def _telegram(text):
    token, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_ALLOWED_USERS").split(",")[0].strip()
    if not token or not chat:
        raise RuntimeError("Telegram is not set up for this company")
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
    with urllib.request.urlopen(urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % token, data=data), timeout=20) as r:
        if r.status != 200:
            raise RuntimeError("Telegram refused the message")


def _hash(code):
    import hashlib
    return hashlib.sha256(("nexora-mail:" + str(code).strip()).encode()).hexdigest()


def draft(to, subject, body, matter="", cc=""):
    """Park an email and ask the operator on Telegram. The code goes only to the operator, never back to the caller."""
    if not ADDR.match(str(to or "").strip()):
        raise ValueError("to must be exactly one email address")
    if cc and not ADDR.match(cc.strip()):
        raise ValueError("cc must be exactly one email address")
    if not str(subject or "").strip() or not str(body or "").strip():
        raise ValueError("subject and body are required")
    d = {k: v for k, v in _load().items() if time.time() - v["at"] < EXPIRES}
    did = "D%d" % (1 + max([int(k[1:]) for k in d] + [0]))
    code = "%06d" % secrets.randbelow(10 ** 6)
    d[did] = {"to": to.strip(), "subject": str(subject).strip(), "body": str(body).replace("\\n", "\n"), "matter": matter or "", "cc": cc or "",
              "code_hash": _hash(code), "tries": 0, "at": time.time()}
    _save(d)
    try:
        _telegram("EMAIL FOR YOUR APPROVAL (%s)\nFrom: %s\nTo: %s%s\nSubject: %s\nMatter: %s\n\n%s\n\n"
                  "To send it: press Approve on the dashboard first page, or tell the Lead: send %s with code %s\nTo stop it, ignore this or say cancel %s." %
                  (did, _acct()["user"], to.strip(), "\nCc: " + cc if cc else "", d[did]["subject"], matter or "-", d[did]["body"][:2500], did, code, did))
    except RuntimeError:   # no Telegram bot yet: the draft still waits, and the operator approves it on the dashboard
        return "Draft %s is waiting for the operator, who approves it on the dashboard first page (Cockpit). Do not send it yourself." % did
    return "Draft %s is waiting. The operator has been sent the full text on Telegram with a code. Do not send it yourself: ask the operator to reply with the code, then call mail_send with the draft id and that code." % did


def send(draft_id, code):
    d = _load()
    x = d.get(str(draft_id).strip().upper())
    if not x or time.time() - x["at"] > EXPIRES:
        raise ValueError("No such draft, or it has expired. Make a new draft.")
    if x["tries"] >= MAX_TRIES:
        raise ValueError("Too many wrong codes: this draft is locked. Make a new draft.")
    if not secrets.compare_digest(_hash(code or ""), x["code_hash"]):
        x["tries"] += 1
        _save(d)
        raise ValueError("That code is wrong (%d tries left). Only the operator has the code." % (MAX_TRIES - x["tries"]))
    del d[str(draft_id).strip().upper()]
    _save(d)
    return _send(x["to"], x["subject"], x["body"], "operator (Telegram code)", x["matter"], x["cc"])


def approve(draft_id, approver="operator (dashboard)", subject=None, body=None):
    """The operator approves on the dashboard, which is already behind the login: no code needed. They may fix the
    subject or text first; what is sent is exactly what they saw."""
    d = _load()
    k = str(draft_id).strip().upper()
    x = d.get(k)
    if not x or time.time() - x["at"] > EXPIRES:
        raise ValueError("No such draft, or it has expired. Ask the Lead to make a new draft.")
    subject = x["subject"] if subject is None else str(subject).strip()
    body = x["body"] if body is None else str(body)
    out = _send(x["to"], subject, body, approver, x["matter"], x["cc"])  # a failed send keeps the draft
    del d[k]
    _save(d)
    return out


def pending():
    """Drafts waiting for the operator: what, to whom, how old. Never the code or its hash."""
    now = time.time()
    return sorted(({"id": k, "to": v["to"], "cc": v.get("cc", ""), "subject": v["subject"], "body": v["body"], "matter": v["matter"],
                    "age_s": int(now - v["at"]), "tries": v["tries"]}
                   for k, v in _load().items() if now - v["at"] < EXPIRES), key=lambda x: x["age_s"])


def cancel(draft_id):
    d = _load()
    k = str(draft_id).strip().upper()
    if k not in d:
        raise ValueError("No such draft")
    del d[k]
    _save(d)
    return "Draft %s cancelled" % k
