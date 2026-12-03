"""The crew's long-term memory, read for them.

A small local model does not reliably open its own notes: asked about a customer it filed a fact in its own
store and never read the vault. So NEXORA finds the customer notes that a message mentions and puts them in
front of the agent as context. Read only; the agents write the vault themselves.
"""
import base64
import os
import re

import company

VAULT = company.LazyPath("vault")
CUSTOMERS = VAULT / "NEXORA" / "Customers"
MAX_NOTES = 3
MAX_CHARS = 3000


def customer_context(text, log_as=None):
    """What the crew knows about the customers a message mentions, or an empty string: the structured
    records from the customer database first, then the free-form vault notes. log_as is an agent code;
    when given, the mention is noted in each customer's history."""
    import customers
    return customers.context(text, log_as) + _notes(text)


def _notes(text):
    """A block of the customer notes whose name appears in text, or an empty string."""
    try:
        files = sorted(p for p in CUSTOMERS.glob("*.md") if not p.name.startswith("_"))
    except OSError:
        return ""
    low = (text or "").lower()
    parts = []
    for p in files:
        name = p.stem
        if re.search(r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])", low):
            try:
                body = p.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            parts.append("--- Customer note: %s ---\n%s" % (name, body[:MAX_CHARS]))
        if len(parts) >= MAX_NOTES:
            break
    if not parts:
        return ""
    return ("Context from the crew's long-term memory (the customer notes in the Obsidian vault). "
            "Follow them; where a note says UNKNOWN, ask Ali instead of guessing.\n\n" + "\n\n".join(parts) + "\n\n--- End of notes ---\n\n")


MAX_BYTES = 22 * 1024 * 1024
HIDDEN_TOP = {"Evidence"}  # evidence has its own page: fingerprinted, read-only, with a custody log


def _folders():
    """Folders the notes folder holds, two levels deep, as paths relative to it. Evidence and dot folders are left out."""
    out = [""]
    try:
        for a in sorted(p for p in VAULT.iterdir() if p.is_dir() and not p.name.startswith(".") and p.name not in HIDDEN_TOP):
            out.append(a.name)
            out += [a.name + "/" + b.name for b in sorted(a.iterdir()) if b.is_dir() and not b.name.startswith(".") and b.name not in HIDDEN_TOP]
    except OSError:
        pass
    return out


def _free_name(folder, name):
    """name, or name-2, name-3 ... so an upload never overwrites a file that is already there."""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    n, cand = 1, name
    while (folder / cand).exists():
        n += 1
        cand = "%s-%d%s" % (stem, n, "." + ext if ext else "")
    return cand


def register(route, ApiError):
    import store

    @route("GET", "/api/vault/folders")
    def folders(req, query, body):
        return {"root": str(VAULT), "folders": _folders()}

    @route("POST", "/api/vault/upload")
    def upload(req, query, body):
        rel = str(body.get("folder") or "").strip().strip("/")
        if rel not in _folders():
            raise ApiError(400, "Pick one of the folders in the list")
        name = os.path.basename(str(body.get("name") or "").replace("\\", "/")).strip()
        name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")[:120]
        if not name or name.startswith("."):
            raise ApiError(400, "That file name cannot be used")
        try:
            data = base64.b64decode(body.get("data") or "", validate=True)
        except ValueError:
            raise ApiError(400, "data must be the file, base64 encoded")
        if not data:
            raise ApiError(400, "The file is empty")
        if len(data) > MAX_BYTES:
            raise ApiError(413, "Files are limited to %d MB each" % (MAX_BYTES >> 20))
        folder = VAULT / rel if rel else VAULT
        folder.mkdir(parents=True, exist_ok=True)
        saved = _free_name(folder, name)
        fd = os.open(folder / saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)  # never overwrites
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        store.audit("operator", "vault.upload", {"folder": rel, "name": saved, "bytes": len(data)})
        return {"folder": rel, "name": saved, "bytes": len(data)}
