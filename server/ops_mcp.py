#!/usr/bin/env python3
"""MCP server (stdio) giving every agent one tool, log_issue, to write down what went wrong or what would make the firm better.

It only appends a line to NEXORA/Ops/agent-notes.jsonl; the dashboard reads the file into the Review list.
Set NEXORA_OPS_FILE in the server's env to use another company's file.
"""
import json
import os
import pathlib
import sys
import time

FILE = pathlib.Path(os.environ.get("NEXORA_OPS_FILE") or pathlib.Path.home() / "nexora-companies/lawfirm/vault/NEXORA/Ops/agent-notes.jsonl")
TOOL = {"name": "log_issue", "description": "Write down a problem, a slow step, a missing tool or an idea that would make the firm's work better, so it can be fixed at the next review. "
        "Use it whenever a tool fails or returns something odd, you had to retry or work around something, a step was slow, you were missing information or a tool, or you saw a way to do the work better. "
        "One short factual line per issue. Never put client names, facts of a case or secrets in it: say which matter by its reference only.",
        "inputSchema": {"type": "object", "required": ["agent", "kind", "summary"], "properties": {
            "agent": {"type": "string", "description": "Your own name or profile id"},
            "kind": {"type": "string", "enum": ["error", "slow", "friction", "suggestion", "quality"], "description": "error = something failed; slow = took too long; friction = a workaround or missing tool/info; suggestion = an improvement idea; quality = output you doubt"},
            "summary": {"type": "string", "description": "What happened or what is needed, in one line"},
            "detail": {"type": "string", "description": "Exact error text, the tool used, what you tried, what would fix it"},
            "tool": {"type": "string", "description": "The tool involved, if any"},
            "matter": {"type": "string", "description": "Matter reference only, if any"},
            "severity": {"type": "string", "enum": ["high", "medium", "low"], "description": "high = work could not be finished or could be wrong"}}}}


def call(a):
    if not str(a.get("summary") or "").strip() or not str(a.get("agent") or "").strip():
        raise ValueError("agent and summary are required")
    row = {k: str(a.get(k) or "")[:2000] for k in ("agent", "kind", "summary", "detail", "tool", "matter", "severity")}
    row["at"] = time.time()
    FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return "Logged for the next review. Carry on with your work."


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "firm-ops", "version": "1"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        p = msg.get("params") or {}
        try:
            if p.get("name") != "log_issue":
                raise ValueError("Unknown tool")
            return {"content": [{"type": "text", "text": call(p.get("arguments") or {})}]}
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
