"""Make imported attachments readable for the agents: PDF text, Word text, zip contents, and a list of what still needs a human or OCR.

Writes next to the emails: attachments/text/<file>.txt (extracted text), attachments/unzipped/<zip>/ (zip contents) and
ATTACHMENTS.md (every attachment, which email it came from, whether an agent can read it).
"""
import pathlib
import re
import subprocess
import zipfile
import xml.etree.ElementTree as ET

MIN_TEXT = 200            # a PDF with less text than this is a scan
TINY_IMAGE = 30 * 1024    # smaller images are nearly always logos and signatures
MAX_UNZIP = 400 * 1024 * 1024
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".webp"}
TEXTY = {".txt", ".csv", ".md", ".eml", ".html", ".htm", ".rtf", ".json", ".xml", ".log"}


def _pdf_text(p):
    r = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, timeout=120)
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""


def _docx_text(p):
    with zipfile.ZipFile(p) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    return "\n".join("".join(t.text or "" for t in para.iter(ns + "t")) for para in root.iter(ns + "p"))


def _unzip(p, into):
    """Extract a zip without trusting its paths. Returns the extracted files."""
    out, total = [], 0
    with zipfile.ZipFile(p) as z:
        for info in z.infolist():
            if info.is_dir() or info.filename.startswith("__MACOSX/") or pathlib.PurePath(info.filename).name.startswith("._"):
                continue   # Mac resource forks are not documents
            target = (into / info.filename).resolve()
            total += info.file_size
            if into.resolve() not in target.parents or total > MAX_UNZIP:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(info))
            out.append(target)
    return out


def _status(p, textdir):
    """(status, text file or ''), extracting text when the file has any."""
    ext = p.suffix.lower()
    try:
        if ext == ".pdf":
            text = _pdf_text(p)
        elif ext == ".docx":
            text = _docx_text(p)
        elif ext in TEXTY:
            text = p.read_text(errors="replace")
        elif ext in IMAGES:
            if p.stat().st_size < TINY_IMAGE:
                return "logo or signature image (skipped)", ""
            return "IMAGE: needs a visual read (photo, scan or screenshot)", ""
        else:
            return "unsupported type %s: not read" % (ext or "none"), ""
    except Exception as e:
        return "UNREADABLE: %s" % str(e)[:80], ""
    if len(text.strip()) < MIN_TEXT:
        return ("SCANNED PDF: no text layer, needs OCR or a visual read" if ext == ".pdf" else "almost empty"), ""
    textdir.mkdir(parents=True, exist_ok=True)
    t = textdir / re.sub(r"[^\w.\- ]", "_", p.name)
    t = t.with_name(t.name + ".txt")
    t.write_text(text, encoding="utf-8")
    return "text extracted (%d chars)" % len(text), str(t)


def index(dest):
    """Process every attachment under dest/attachments and write dest/ATTACHMENTS.md. Returns counts."""
    dest = pathlib.Path(dest)
    root = dest / "attachments"
    if not root.is_dir():
        return {"files": 0}
    textdir, rows, queue = root / "text", [], sorted(p for p in root.iterdir() if p.is_file())
    seen = set()
    while queue:
        p = queue.pop(0)
        if p in seen:
            continue
        seen.add(p)
        status, text = _status(p, textdir)
        if p.suffix.lower() == ".zip":
            try:
                inner = _unzip(p, root / "unzipped" / re.sub(r"[^\w.\- ]", "_", p.stem))
                status = "zip: %d file(s) extracted to attachments/unzipped/" % len(inner)
                queue.extend(inner)
            except Exception as e:
                status = "UNREADABLE zip: %s" % str(e)[:80]
        mail = re.match(r"(\d+)-", p.name)
        rows.append((str(p.relative_to(dest)), mail.group(1) if mail else "", status, text and str(pathlib.Path(text).relative_to(dest))))
    names = {}
    for f in dest.glob("*.md"):
        m = re.match(r"(?:\d{4}-\d\d-\d\d-\d{4}|undated)-(\d+)-", f.name)
        if m:
            names[m.group(1)] = f.name
    need = [r for r in rows if r[2].startswith(("IMAGE", "SCANNED", "UNREADABLE", "unsupported"))]
    out = ["# Attachments: what can be read\n",
           "%d attachment(s). %d have extracted text (read the .txt, not the original). %d still need a visual read or OCR (listed first).\n" % (
               len(rows), sum(1 for r in rows if r[3]), len(need)),
           "| Attachment | Email | Status | Text |", "|---|---|---|---|"]
    for r in need + [r for r in rows if r not in need]:
        out.append("| %s | %s | %s | %s |" % (r[0], names.get(r[1], r[1] or "(from a zip)"), r[2], r[3] or ""))
    (dest / "ATTACHMENTS.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    return {"files": len(rows), "text": sum(1 for r in rows if r[3]), "needs_visual": len(need)}
