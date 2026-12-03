#!/usr/bin/env python3
"""A read-only MCP server (stdio, newline-delimited JSON-RPC) that lets an agent check the customer database.

Two tools, no writes. Used by the support agent so that a message arriving by email or Telegram can be
checked against the contact register without a shell command, which Hermes refuses to run unattended.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import customers  # noqa: E402

TOOLS = [
    {"name": "customer_lookup",
     "description": "Look up a customer in NEXORA's customer database by company name, customer code, a contact's email "
                    "address, a phone number or an email domain. Returns the contact register (authorizers and callback "
                    "numbers), open tickets, assets and recent history. Read-only. Use it before replying to any client "
                    "and before any identity verification.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string",
                     "description": "Company name, sender email, phone number or domain, e.g. 'jim@acme.ca' or 'Acme Dental'"}},
                     "required": ["query"]}},
    {"name": "customer_list", "description": "List every customer on file (code, name, type, status). Read-only.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}}, "serverInfo": {"name": "nexora-customers", "version": "1"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        p = msg.get("params") or {}
        args = p.get("arguments") or {}
        if p.get("name") == "customer_lookup":
            q = args.get("query")
            text = customers.lookup_text(q) if isinstance(q, str) and q.strip() else "query is required"
        elif p.get("name") == "customer_list":
            text = customers.list_text()
        else:
            return {"content": [{"type": "text", "text": "Unknown tool"}], "isError": True}
        return {"content": [{"type": "text", "text": text}]}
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
            continue  # a notification gets no reply
        if isinstance(res, dict) and "__error" in res:
            out = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": res["__error"][0], "message": res["__error"][1]}}
        else:
            out = {"jsonrpc": "2.0", "id": msg["id"], "result": res if res is not None else {}}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
