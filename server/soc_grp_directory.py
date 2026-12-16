"""Live, exact-account lookups against the operator's SOC-GRP controller inventory."""

from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import subprocess


DOMAIN = "soc-grp.net"
CONTROLLER_CONFIG = Path(__file__).with_suffix(".local.json")


def load_controllers(path=CONTROLLER_CONFIG):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    if not isinstance(data, list) or any(
        not isinstance(entry, list) or len(entry) != 2
        or not isinstance(entry[0], str) or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", entry[0])
        or not isinstance(entry[1], str) for entry in data
    ):
        raise ValueError("Expected local directory controller entries with a DNS label and IPv4 address.")
    return tuple((name, str(IPv4Address(ip))) for name, ip in data)


CONTROLLERS = load_controllers()
SERVER_NAMES = tuple(f"{name}.{DOMAIN}" for name, _ in CONTROLLERS)
ACCOUNT_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
ACCOUNT_ADDRESS = ACCOUNT_NAME + r"@[A-Za-z0-9][A-Za-z0-9.-]{0,126}"
IDENTIFIER = rf"(?:{ACCOUNT_ADDRESS}|{ACCOUNT_NAME})"
DISPLAY_NAME = r"[A-Za-z][A-Za-z'.-]{0,31}(?: [A-Za-z][A-Za-z'.-]{0,31}){1,4}"
EMAIL_NAME = re.compile(
    rf"\s*(?:please\s+)?(?:find|look up|get)\s+({DISPLAY_NAME})(?:['’]s)?\s+"
    r"email(?: address)?\s+(?:from|in|on)\s+(?:the\s+)?(?:domain controller|active directory)[.!?]?\s*",
    re.I,
)
DIRECTORY_TERMS = re.compile(r"\b(?:active directory|soc-grp\.net|domain controller|domain account|domain user|"
                             r"account status|user status|user account|sAMAccountName|UPN|locked out|"
                             r"password expira\w*|group membership)\b", re.I)
GENERAL_QUESTION = re.compile(r"^\s*(?:how (?:do|does|to|can|should)|what (?:is an?|are)|explain|"
                              r"where (?:can|do) I find (?:the )?(?:policy|procedure))\b", re.I)
ACTION = re.compile(r"^\s*(?:(?:please|can you)\s+)*(?:reset|unlock|enable|disable|"
                    r"delete|add|remove|create|change|set|modify)\b", re.I)
ACCOUNT_FIELD = re.compile(rf"\b(?:sAMAccountName|UPN|username)\s*[:=]\s*({IDENTIFIER})(?![\w@.-])", re.I)
ADDRESS = re.compile(rf"(?<![\w@.-])({ACCOUNT_ADDRESS})(?![\w@-])")
ACCOUNT_STATUS = re.compile(rf"^\s*(?:is|was)\s+({IDENTIFIER})\s+(?:locked|disabled|enabled|active)\b", re.I)
NAMED_USER = re.compile(rf"^\s*(?:please\s+)?(?:check|look up|find|verify)\s+(?:the\s+)?"
                        rf"(?:(?:AD|domain)\s+)?(?:user|account)\s+({IDENTIFIER})(?=\s|[?!,;]|$)", re.I)
AMBIGUOUS = {"the", "a", "an", "is", "are", "status", "account", "accounts", "user", "users", "all", "list", "current"}
POLICY = (
    "For live SOC-GRP Active Directory account information, use Ask Sean's authenticated directory lookup "
    "with /ad followed by the exact username or UPN, or /ad email followed by the exact display name. "
    "Use only the approved soc-grp.net controller inventory. "
    "Do not infer a user's current status from cached documents, search snippets, or fixtures. "
    "If no live result is available, say which information remains unverified. "
    "This workflow does not change accounts or group membership. Keep account results out of shared cards, logs, and knowledge imports."
)


def directory_request(question):
    """Return a request kind and exact identifier, or None for ordinary knowledge questions."""
    question = question.strip()
    email = re.fullmatch(rf"/ad[ \t]+email[ \t]+({DISPLAY_NAME})", question, re.I)
    if email:
        return "email", email[1]
    direct = re.fullmatch(r"/ad(?:[ \t]+(.+))?", question, re.I)
    if direct:
        identifier = (direct[1] or "").strip()
        if re.fullmatch(DISPLAY_NAME, identifier):
            return "email", identifier
        return "lookup", identifier if re.fullmatch(IDENTIFIER, identifier) else None
    if email_name := EMAIL_NAME.fullmatch(question):
        return "email", re.sub(r"['’]s$", "", email_name[1], flags=re.I)
    if GENERAL_QUESTION.search(question):
        return None
    status = ACCOUNT_STATUS.match(question)
    named = NAMED_USER.match(question)
    if not (DIRECTORY_TERMS.search(question) or status or named):
        return None
    if ACTION.search(question):
        return "write", None
    identifiers = {match.lower().rstrip(".") for match in ADDRESS.findall(question)}
    identifiers.update(match.lower() for match in ACCOUNT_FIELD.findall(question))
    if status or named:
        candidate = (status or named)[1].lower()
        if candidate not in AMBIGUOUS:
            identifiers.add(candidate)
    return "lookup", next(iter(identifiers)) if len(identifiers) == 1 else None


def lookup(identifier, *, runner=subprocess.run, probe=False, by_display_name=False):
    """Run one fixed, read-only Windows LDAP query, trying approved DCs in order."""
    if not probe and not re.fullmatch(DISPLAY_NAME if by_display_name else IDENTIFIER, identifier):
        raise ValueError("Provide an exact username, UPN, or display name.")
    if os.name != "nt" and runner is subprocess.run:
        return {"status": "unavailable"}
    if not SERVER_NAMES:
        return {"status": "unavailable"}
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_suffix(".ps1")
    request = json.dumps({"servers": SERVER_NAMES, "identifier": identifier, "probe": probe,
                          "by_display_name": by_display_name})
    try:
        result = runner([str(shell), "-NoProfile", "-NonInteractive", "-File", str(script)],
                        input=request, encoding="utf-8", capture_output=True, timeout=55)
        if result.returncode:
            return {"status": "unavailable"}
        reply = json.loads(result.stdout)
        if reply.get("status") == "unavailable":
            errors = reply.get("ldap_errors")
            if isinstance(errors, dict):
                if probe:
                    return {"status": "unavailable", "ldap_errors": errors}
                if errors.get("49"):
                    return {"status": "authentication_failed"}
            return {"status": "unavailable"}
        if reply.get("server") not in SERVER_NAMES or reply.get("status") not in {"found", "not_found", "ambiguous", "ready"}:
            return {"status": "unavailable"}
        return reply
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return {"status": "unavailable"}


def answer(request, *, authorized, read_user=lookup):
    kind, identifier = request
    if kind == "write":
        return "This Active Directory workflow is read-only. Account changes use the approved IT process."
    if not authorized:
        return "Live SOC-GRP account lookups require an authorized Ask Sean administrator session."
    if not identifier:
        return "Provide one exact SOC-GRP username or UPN, for example `/ad username`."
    result = read_user(identifier, by_display_name=True) if kind == "email" else read_user(identifier)
    status = result["status"]
    if status == "authentication_failed":
        return ("The domain controllers rejected the Nexora service's Kerberos authentication. "
                "A SOC-GRP service identity with directory read access is required to verify the result.")
    if status == "unavailable":
        field = "email address" if kind == "email" else "account status"
        return f"I could not complete a secure lookup on an approved SOC-GRP domain controller. The {field} is unverified."
    server = result["server"]
    if status == "not_found":
        return f"No exact user match was returned by {server}. Check the name, username, or UPN."
    if status == "ambiguous":
        return f"{server} returned more than one match. Use the exact sAMAccountName or UPN."
    user = result.get("user") or {}
    if kind == "email":
        email = user.get("email")
        return (f"Active Directory email from {server}\n\n{email}" if email else
                f"The account was found on {server}. Its directory email field is empty.")
    enabled = {True: "Enabled", False: "Disabled"}.get(user.get("enabled"), "Unavailable")
    lockout = {True: "Locked", False: "Unlocked"}.get(user.get("locked"), "Unavailable")
    return (
        f"Live Active Directory result from {server}\n\n"
        f"- Username: {user.get('username') or 'Unavailable'}\n"
        f"- UPN: {user.get('upn') or 'Unavailable'}\n"
        f"- Email: {user.get('email') or 'Unavailable'}\n"
        f"- Account: {enabled}\n"
        f"- Lockout: {lockout}"
    )


def runbook():
    rows = "\n".join(f"| {name}.{DOMAIN} | {ip} |" for name, ip in CONTROLLERS)
    return (
        "# SOC-GRP Active Directory account lookups\n\n"
        f"{POLICY}\n\n"
        "The scope is `DC=soc-grp,DC=net`. Use a secure Kerberos-authenticated read on the controller FQDN. "
        "Try the next approved controller only if the current one cannot serve the query. "
        "The IPs below are the supplied DNS inventory, useful for identification.\n\n"
        "| Domain controller | IPv4 |\n| --- | --- |\n" + rows + "\n"
    )
