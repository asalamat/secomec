"""Local-model digest: turns extracted document text into page-referenced notes so cloud agents read notes, not 200,000 characters.

The local model is only asked to restate facts it can see, with page numbers and verbatim quotes. No tools, no judgment.
Output: <dir>/DIGEST/<file>.md. A page's note is only as good as a 9B model; every line carries its pages so it can be checked.
"""
import json
import pathlib
import re
import urllib.request

MODEL = "qwen3.5-unc-64k"
URL = "http://127.0.0.1:11434/api/chat"
CHUNK_CHARS = 7000
PROMPT = """You are a careful legal note-taker for a criminal defence lawyer in Ontario. Below are pages {a}-{b} of "{name}".
Write notes from ONLY what is on these pages. Do not guess, interpret or advise.
Use this format, leaving out any heading with nothing under it:
PEOPLE: name - role (complainant, accused, officer, witness) as stated
DATES/TIMES/PLACES: each with what happened, e.g. "2026-05-25 21:40, 12 Main St: officers arrive (p.3)"
WHAT IS SAID: who said what, short, with a verbatim quote in "quotes" for anything important to guilt, injury, threats, consent, contact or breach
EXHIBITS/ITEMS: photos, videos, 911 calls, seized items, medical records mentioned
Put the page in brackets after every line, like (p.12). Forms: the tick marks in checkboxes cannot be seen in this text. Never list a form's options or conditions as if they apply; say "form, tick marks not visible" and note only what is filled in (names, dates, free text).
If the pages are only forms, headers or blanks, write: NOTHING SUBSTANTIVE.

PAGES:
{text}"""


def _chat(prompt, model=MODEL, timeout=900, *, response_format=None, context_size=None):
    body = {"model": model, "stream": False, "think": False, "messages": [{"role": "user", "content": prompt}], "options": {"temperature": 0.1, "num_predict": 1500}}
    if response_format is not None:
        body["format"] = response_format
    if context_size is not None:
        body["options"]["num_ctx"] = context_size
    r = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as f:
        return json.load(f)["message"]["content"].strip()


def chunks(text):
    """[(first_page, last_page, text with 'p.N' markers)] splitting on form feeds, about CHUNK_CHARS each."""
    pages = text.split("\f")
    out, cur, a = [], "", 1
    for n, pg in enumerate(pages, 1):
        pg = re.sub(r"[ \t]+", " ", pg).strip()
        if not pg:
            continue
        piece = "\n[p.%d]\n%s\n" % (n, pg[:CHUNK_CHARS])
        if cur and len(cur) + len(piece) > CHUNK_CHARS:
            out.append((a, n - 1, cur))
            cur, a = "", n
        if not cur:
            a = n
        cur += piece
    if cur:
        out.append((a, len(pages), cur))
    return out


def digest(txt_path, out_dir, name=None, progress=None, chat=_chat):
    txt_path = pathlib.Path(txt_path)
    name = name or txt_path.name
    parts = chunks(txt_path.read_text(errors="replace"))
    lines = ["# Digest of %s\n" % name, "Machine notes by a local model (%s), %d section(s). Each line carries its page. Check a quote against %s before relying on it.\n" % (MODEL, len(parts), txt_path.name)]
    for i, (a, b, text) in enumerate(parts, 1):
        try:
            note = chat(PROMPT.format(a=a, b=b, name=name, text=text))
        except Exception as e:
            note = "NOT DIGESTED (%s): read pages %d-%d in the original text." % (str(e)[:80], a, b)
        if "NOTHING SUBSTANTIVE" not in note.upper()[:60]:
            lines.append("## Pages %d-%d\n%s\n" % (a, b, note))
        if progress:
            progress(i, len(parts))
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / (re.sub(r"[^\w.\- ]", "_", txt_path.stem) + ".md")
    dest.write_text("\n".join(lines), encoding="utf-8")
    return dest
