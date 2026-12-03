#!/usr/bin/env python3
"""MCP server (stdio, newline-delimited JSON-RPC) giving a company's agents their email (set NEXORA_COMPANY for any company but the law firm): list, read, send.

A small model does not reliably follow notes about a command line, so the mailbox is offered as three ready
tools. Sending needs the operator's one-time Telegram code, is logged in the vault and is copied to the Yahoo Sent folder.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import firmail  # noqa: E402

S = lambda **p: {"type": "object", "properties": p, "required": [k for k, v in p.items() if not v.pop("optional", False)]}
TOOLS = [
    {"name": "mail_inbox", "description": "List the newest emails in the company's mailbox: id, date, sender, subject. "
     "Use this to receive email. Read-only. Shows at most 50 at a time, newest first; use skip for older ones or query to find an old email by sender, subject or text.",
     "inputSchema": S(count={"type": "integer", "description": "How many, default 10, at most 50", "optional": True}, skip={"type": "integer", "description": "Skip this many of the newest, e.g. 50 for the next page", "optional": True},
                      query={"type": "string", "description": "Search sender, subject and text", "optional": True}, folder={"type": "string", "description": "Mail folder, default INBOX", "optional": True})},
    {"name": "mail_read", "description": "Read one email from the company mailbox by the id that mail_inbox shows. Read-only.",
     "inputSchema": S(id={"type": "string", "description": "The message id, digits only"}, folder={"type": "string", "description": "Same folder you listed, default INBOX", "optional": True})},
    {"name": "mail_draft", "description": "Prepare an email from the company mailbox for the operator's approval. Nothing is sent. The full text and a "
     "one-time code go to the operator on Telegram; you are not given the code. Tell the operator it is waiting.",
     "inputSchema": S(to={"type": "string", "description": "One recipient email address"}, subject={"type": "string"}, body={"type": "string", "description": "Plain text, use real line breaks"},
                      matter={"type": "string", "description": "Matter reference if it concerns a case", "optional": True}, cc={"type": "string", "description": "One cc address", "optional": True})},
    {"name": "mail_send", "description": "Send a drafted email. Needs the draft id and the code that the operator received on Telegram and tells you. "
     "Never guess or invent a code; three wrong codes lock the draft.",
     "inputSchema": S(draft_id={"type": "string", "description": "e.g. D3"}, code={"type": "string", "description": "The 6-digit code from the operator"})},
]


def call(name, a):
    if name == "mail_inbox":
        return firmail.inbox(a.get("count") or 10, a.get("folder") or "INBOX", a.get("skip") or 0, a.get("query") or "")
    if name == "mail_read":
        return firmail.read(a.get("id"), a.get("folder") or "INBOX")
    if name == "mail_draft":
        return firmail.draft(a.get("to"), a.get("subject"), a.get("body"), a.get("matter") or "", a.get("cc") or "")
    if name == "mail_send":
        return firmail.send(a.get("draft_id"), a.get("code"))
    raise ValueError("Unknown tool")


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}}, "serverInfo": {"name": "firm-mail", "version": "1"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        p = msg.get("params") or {}
        try:
            return {"content": [{"type": "text", "text": call(p.get("name"), p.get("arguments") or {})}]}
        except Exception as e:
            return {"content": [{"type": "text", "text": "Error: %s" % e}], "isError": True}
    if method == "ping":
        return {}
    return None if mid is None else {"__error": (-32601, "Method not found")}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        res = handle(msg)
        if msg.get("id") is None:
            continue
        if res is None or "__error" in res:
            code, text = res["__error"] if res else (-32601, "Method not found")
            out = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": code, "message": text}}
        else:
            out = {"jsonrpc": "2.0", "id": msg["id"], "result": res}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
