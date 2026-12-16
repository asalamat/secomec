"""Create and check SOCOMEC Vault approval requests. Accepts request details only."""
import argparse
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


MISSION_ID = re.compile(r"(?<![\w-])NX-[0-9]{4,6}(?![\w-])", re.I)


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


def submit(company, agent, service, purpose, mission=None):
    service = describe(service, "the service", 100)
    purpose = describe(purpose, "the activity", 240)
    roster = api(company, "/agents")["agents"]
    match = next((entry for entry in roster if agent.casefold() in {
        entry["code"].casefold(), entry["profile"].casefold(),
    }), None)
    if not match:
        raise ValueError("Use an agent code or profile from this company's Fleet")
    if mission is None:
        references = {mid.upper() for mid in MISSION_ID.findall(purpose)}
        if len(references) > 1:
            raise ValueError("Use --mission to select the mission for this request")
        mission = next(iter(references), "")
    result = api(company, "/vault/approvals/request", {
        "agent": match["code"], "service": service, "purpose": purpose, "mission": mission,
    })
    return {"id": result["id"], "status": result["status"]}


def check(company, request_id):
    row = api(company, f"/vault/approvals?id={request_id}")["request"]
    return {"id": row["id"], "status": row["status"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", default="main")
    commands = parser.add_subparsers(required=True, dest="operation")
    request = commands.add_parser("request", help="Ask the operator to review an access request")
    request.add_argument("--agent", required=True, help="Your Fleet code or profile")
    request.add_argument("--service", required=True)
    request.add_argument("--purpose", required=True)
    request.add_argument("--mission", help="Mission ID for a mission-specific request")
    status = commands.add_parser("status", help="Check the operator's decision")
    status.add_argument("id", type=int)
    args = parser.parse_args()
    try:
        result = (submit(args.company, args.agent, args.service, args.purpose, args.mission)
                  if args.operation == "request" else check(args.company, args.id))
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
