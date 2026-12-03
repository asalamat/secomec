"""Create and check SOCOMEC Vault approval requests. Accepts request details only."""
import argparse
import json
import os
import re
import secrets
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


SUMMARY = re.compile(r"Vault approval [g-z]{12}")
STATUSES = {"open": "pending", "fixed": "approved", "ignored": "declined"}


def api(company, route, payload=None):
    headers = {"X-Company": company, "Content-Type": "application/json"}
    token = os.environ.get("NEXORA_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request("http://127.0.0.1:8800/api" + route, data=data, headers=headers)
    with urlopen(request, timeout=15) as response:
        result = json.load(response)
    if result.get("ok") is not True:
        raise ValueError("SOCOMEC did not accept the request")
    return result


def describe(value, label, limit):
    value = value.strip()
    if not value or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"Use one line for {label}, up to {limit} characters")
    if re.search(r"(?i)\b(?:password|passphrase|secret|token|api.?key)\s*[:=]|https?://[^/\s]+@", value):
        raise ValueError("Use service and activity descriptions only")
    return value


def submit(company, agent, service, purpose):
    service = describe(service, "the service", 100)
    purpose = describe(purpose, "the activity", 240)
    roster = api(company, "/agents")["agents"]
    match = next((entry for entry in roster if agent.casefold() in {
        entry["code"].casefold(), entry["profile"].casefold(),
    }), None)
    if not match:
        raise ValueError("Use an agent code or profile from this company's Fleet")
    # The existing Review store normalizes digits and hashes when deduplicating.
    reference = "".join(secrets.choice("ghjklmnpqrstvwxyz") for _ in range(12))
    details = json.dumps({"service": service, "purpose": purpose}, ensure_ascii=False)
    result = api(company, "/ops/add", {"agent": match["code"], "kind": "suggestion",
                 "summary": "Vault approval " + reference, "detail": details})
    return {"id": result["id"], "status": "pending"}


def check(company, request_id):
    result = api(company, "/ops?status=all")
    for row in result["issues"]:
        if row["id"] == request_id and SUMMARY.fullmatch(row["summary"]):
            return {"id": request_id, "status": STATUSES.get(row["status"], "pending")}
    raise ValueError("Vault approval request is not in this company's recent queue")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", default="main")
    commands = parser.add_subparsers(required=True, dest="operation")
    request = commands.add_parser("request", help="Ask the operator to review an access request")
    request.add_argument("--agent", required=True, help="Your Fleet code or profile")
    request.add_argument("--service", required=True)
    request.add_argument("--purpose", required=True)
    status = commands.add_parser("status", help="Check the operator's decision")
    status.add_argument("id", type=int)
    args = parser.parse_args()
    try:
        result = submit(args.company, args.agent, args.service, args.purpose) if args.operation == "request" else check(args.company, args.id)
    except HTTPError as exc:
        print(f"SOCOMEC returned HTTP {exc.code}", file=sys.stderr)
        return 1
    except (URLError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
