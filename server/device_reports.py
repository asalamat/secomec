"""Operator-started, read-only inventory reports using device-scoped Vault entries."""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import sqlite3
import time

import company
import credential_vault
import knowledge
import missions
import server_inventory_report
import store
import switch_descriptions as ssh
import switch_inventory


SCHEMA = """
CREATE TABLE IF NOT EXISTS device_vault_links (
    device_id INTEGER PRIMARY KEY REFERENCES network_switches(id), ip TEXT NOT NULL, credential BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS device_read_runs (
    change_ref TEXT PRIMARY KEY REFERENCES missions(id), device_id INTEGER NOT NULL REFERENCES network_switches(id),
    ip TEXT NOT NULL, report TEXT, finished_at REAL
);
CREATE TABLE IF NOT EXISTS device_ssh_host_keys (
    device_id INTEGER PRIMARY KEY REFERENCES network_switches(id), ip TEXT NOT NULL,
    key_type TEXT NOT NULL, key_bytes BLOB NOT NULL, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS device_report_batches (
    id INTEGER PRIMARY KEY, report_type TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS device_report_batch_items (
    batch_id INTEGER NOT NULL REFERENCES device_report_batches(id), device_id INTEGER NOT NULL,
    ip TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', mission_id TEXT REFERENCES missions(id),
    error TEXT, PRIMARY KEY(batch_id,device_id)
);
CREATE TRIGGER IF NOT EXISTS device_vault_unlink_on_address_change
AFTER UPDATE OF ip ON network_switches WHEN OLD.ip <> NEW.ip
BEGIN
    DELETE FROM device_vault_links WHERE device_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS device_ssh_untrust_on_address_change
AFTER UPDATE OF ip ON network_switches WHEN OLD.ip <> NEW.ip
BEGIN
    DELETE FROM device_ssh_host_keys WHERE device_id=OLD.id;
END;
"""
PORT_ROW = re.compile(r"^\s*(\d+/\d+/\d+(?::\d+)?)\s+(\d+|--)\s+(\S+)\s+\S+\s+(yes|no)\s+(up|down)\b", re.I)
VLAN_ROW = re.compile(r"^\s*(\d+)\s+(\S+)\s+(up|down)(?:\s+\S+\s+\S+(?:\s+(.*))?)?\s*$", re.I)
REPORT_TYPES = {"aos-cx": "Aruba AOS-CX", "windows": "Windows", "linux": "Linux"}
INVENTORY_IDENTITY = {"name": "hostname", "vendor": "vendor", "model": "model"}
BATCH_WORKERS = 3
HOSTNAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}"
CONFIG_HOSTNAME = re.compile(rf"^hostname\s+\"?({HOSTNAME})\"?[ \t]*$", re.MULTILINE | re.I)
CONFIG_LINE = re.compile(r"^(?:Current configuration:|!\s*Version\b|hostname\s+|interface\s+|vlan\s+)", re.MULTILINE | re.I)
SECRET_LINE = re.compile(
    r"\b(?:passwords?|passphrase|ciphertext|plaintext|secret|credentials?|community|usernames?|"
    r"key(?=\s|$)|key-string|keychain|token|private-key|ssh-rsa|ssh-ed25519|psk|pre-shared-key|auth-pass|priv-pass)\b"
    r"|^\s*(?:user\b|ssh authorized-key\b|crypto pki\b|crypto ca\b|radius-server\b|tacacs-server\b|"
    r"snmpv3 user\b|snmp-server host\b|certificate\b|!export-password\b)",
    re.I,
)
BANNER = re.compile(r"^\s*banner\s+\S+(?:\s+(\S+))?", re.I)
BLOB = re.compile(r"^[A-Za-z0-9+/=_-]{32,}$")
PEM_BLOCK = re.compile(r"-----BEGIN [^\r\n]+-----.*?(?:-----END [^\r\n]+-----|\Z)", re.S)


def _redact_config(raw):
    lines = []
    banner_end = None
    secret_indent = None
    raw = PEM_BLOCK.sub("! [Key or certificate data withheld]", raw)
    raw = server_inventory_report.CONTROL_CHARS.sub("", raw)
    for line in raw.splitlines():
        line = line.expandtabs()
        value = line.strip()
        indent = len(line) - len(line.lstrip())
        if banner_end is not None:
            if value.endswith(banner_end):
                banner_end = None
            continue
        if secret_indent is not None and (not value or indent > secret_indent or BLOB.fullmatch(value)):
            continue
        secret_indent = None
        if banner := BANNER.match(line):
            lines.append("! [Banner withheld]")
            delimiter = banner[1] or ""
            if banner.end() == len(line.rstrip()) and 0 < len(delimiter) <= 2:
                banner_end = delimiter
        elif SECRET_LINE.search(line) or BLOB.fullmatch(value):
            lines.append(" " * indent + "! [Credential-related setting withheld]")
            secret_indent = indent
        else:
            lines.append(line)
    return "\n".join(lines).strip()


def _running_config(client):
    try:
        raw = ssh.command_output(client, "show running-config", max_bytes=512_000).replace("\r\n", "\n")
    except ssh.SwitchError:
        return None, "Running configuration was unavailable. Check the account's permission to run show running-config and the response size."
    if not CONFIG_LINE.search(raw):
        return None, "The switch did not return a recognizable running configuration. Check the account's read permissions."
    return _redact_config(raw), None


def _hostname(client, configuration):
    match = CONFIG_HOSTNAME.search(configuration or "")
    if match:
        return match[1]
    try:
        value = ssh.command_output(client, "show hostname").strip()
        if re.fullmatch(HOSTNAME, value):
            return value
    except ssh.SwitchError:
        pass


def _switch_identity(client, configuration):
    try:
        system = ssh.command_output(client, "show system")
    except ssh.SwitchError:
        system = ""
    identity = server_inventory_report.read_identity(
        system, {"hostname": "hostname", "vendor": "vendor", "product name": "model", "model": "model"}
    )
    if not re.fullmatch(HOSTNAME, identity.get("hostname", "")):
        identity["hostname"] = _hostname(client, configuration)
    return identity


def _read_table(client, command, pattern, fields):
    try:
        output = ssh.command_output(client, command)
    except ssh.SwitchError:
        return []
    return [dict(zip(fields, match.groups())) for line in output.splitlines() if (match := pattern.match(line))]


def _ensure():
    store.ensure(switch_inventory.SCHEMA, "switch_inventory")
    store.ensure(SCHEMA, "device_reports")
    store.ensure(knowledge.SCHEMA, "knowledge")


def _private_ipv4(ip):
    return ipaddress.ip_address(ip).version == 4 and any(ipaddress.IPv4Address(ip) in net for net in switch_inventory.PRIVATE_NETWORKS)


def _require_local_dashboard(req, ApiError):
    host = req.headers.get("Host", "").lower()
    origin = req.headers.get("Origin")
    port = req.server.server_port
    safe_local_host = host in (f"127.0.0.1:{port}", f"localhost:{port}")
    same_origin = origin is not None and origin.lower() == f"http://{host}"
    if not safe_local_host or (origin is not None and not same_origin) or (req.command not in ("GET", "HEAD") and not same_origin):
        raise ApiError(403, "Open the device in the local SOCOMEC dashboard.")


def _inventory_host_key(device_id, ip):
    return store.one("SELECT key_type,key_bytes,fingerprint FROM device_ssh_host_keys "
                     "WHERE device_id=? AND ip=?", (device_id, ip))


def _host_key_value(row):
    return (row["key_type"], row["key_bytes"]) if row else None


def _collect(ip, protected, report_type, host_key=None):
    from credential_prompt_windows import open_credentials

    with open_credentials(protected) as login, ssh.connect(*login, target=ip, host_key=host_key) as client:
        if report_type == "windows":
            return server_inventory_report.windows_report(client)
        if report_type == "linux":
            return server_inventory_report.linux_report(client)
        version = ssh.command_output(client, "show version")
        if not re.search(r"^\s*(?:AOS-CX|ArubaOS-CX)\s*$", version, re.MULTILINE | re.I):
            raise ssh.SwitchError("This reader supports Aruba AOS-CX. The device did not identify itself as AOS-CX.")
        ports = _read_table(client, "show interface brief", PORT_ROW, ("port", "vlan", "mode", "enabled", "link"))
        vlans = _read_table(client, "show vlan", VLAN_ROW, ("id", "name", "status", "interfaces"))
        configuration, configuration_error = _running_config(client)
        identity = _switch_identity(client, configuration)
    if not (ports or vlans or configuration):
        raise ssh.SwitchError("The switch returned no usable running configuration, interface table, or VLAN table. Check the account's read permissions.")
    match = re.search(r"^Version\s*:\s*([\w.-]+)", version, re.MULTILINE)
    return {"platform": "Aruba AOS-CX", "version": match[1] if match else "Unknown", "ports": ports, "vlans": vlans,
            "configuration": configuration, "configuration_error": configuration_error, **identity}


def _render(ip, report):
    if "sections" in report:
        lines = [f"# {report['platform']} server report for {ip}"]
        for section in report["sections"]:
            content = [" " + line if line.startswith("```") else line for line in section["text"].splitlines()]
            lines.extend(["", f"## {section['title']}", "", "```", *content, "```"])
        return "\n".join(lines) + "\n"
    hostname = report.get("hostname")
    lines = [f"# Device report for {hostname} ({ip})" if hostname else f"# Device report for {ip}",
             "", f"{report['platform']} {report['version']}", "", "## Port configuration", ""]
    lines.extend(f"- {item['port']} · VLAN {item['vlan']} · {item['mode']} · enabled {item['enabled']} · link {item['link']}"
                 for item in report["ports"])
    lines.extend(["", "## VLAN configuration", ""])
    lines.extend(f"- VLAN {item['id']} · {item['name']} · {item['status']}" for item in report["vlans"])
    if report.get("configuration"):
        lines.extend(["", "Open this device in Network inventory to view the collected running configuration."])
    elif report.get("configuration_error"):
        lines.extend(["", report["configuration_error"]])
    return "\n".join(lines) + "\n"


def _sync_inventory_identity(db, mid, ip, report, revision, now):
    observed = {column: report[key] for column, key in INVENTORY_IDENTITY.items() if report.get(key)}
    if not observed:
        return
    row = db.execute("SELECT n.* FROM network_switches n JOIN device_read_runs r ON r.device_id=n.id "
                     "WHERE r.change_ref=? AND n.ip=? AND n.revision=?", (mid, ip, revision)).fetchone()
    if not row:
        return
    changed = {column: value for column, value in observed.items() if row[column] != value}
    if changed:
        db.execute("UPDATE network_switches SET name=?,vendor=?,model=?,revision=revision+1 WHERE id=?",
                   (*(changed.get(column, row[column]) for column in INVENTORY_IDENTITY), row["id"]))
        db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                   (now, "SOCOMEC", "device.identity_sync", json.dumps({"mission": mid, "ip": ip, **changed})))


def _configuration_source(device_id, ip):
    return f"inventory:running-config:{device_id}", f"Inventory running configuration for {ip}"


def _attach_running_config(db, mid, ip, report):
    configuration = report.get("configuration")
    if not configuration:
        return
    row = db.execute("SELECT n.id FROM network_switches n JOIN device_read_runs r ON r.device_id=n.id "
                     "WHERE r.change_ref=? AND n.ip=?", (mid, ip)).fetchone()
    if not row:
        return
    source_key, source = _configuration_source(row["id"], ip)
    hostname = report.get("hostname")
    label = f"{hostname}-{ip}" if hostname else ip
    data = f"! SOCOMEC Inventory running configuration for {ip}\n{configuration}\n".encode("utf-8")
    db.execute("SAVEPOINT inventory_configuration")
    try:
        knowledge.import_document(label + "-running-config.txt", data, source=source, source_key=source_key, db=db)
    except (knowledge.DocumentError, sqlite3.Error):
        db.execute("ROLLBACK TO SAVEPOINT inventory_configuration")
        report["configuration_attachment_error"] = "The configuration was collected, but Knowledge could not save its text attachment."
    finally:
        db.execute("RELEASE SAVEPOINT inventory_configuration")


def _finish(mid, report, ip, error, inventory_revision=None):
    with missions._mlock:
        db = store.con()
        with db:
            now = time.time()
            result = _render(ip, report) if report else None
            changed = db.execute("UPDATE missions SET status='review',completed_at=?,result=?,error=? WHERE id=? AND status='running'",
                                 (now, result, error, mid)).rowcount
            if not changed:
                return
            state = "done" if report else "failed"
            db.execute("UPDATE mission_steps SET status=?,completed_at=?,error=? WHERE mission_id=?", (state, now, error, mid))
            if report:
                _attach_running_config(db, mid, ip, report)
                if inventory_revision is not None:
                    _sync_inventory_identity(db, mid, ip, report, inventory_revision, now)
            db.execute("UPDATE device_read_runs SET report=?,finished_at=? WHERE change_ref=?",
                       (json.dumps(report) if report else None, now, mid))
            db.execute("INSERT INTO mission_events(mission_id,ts,kind,text) VALUES(?,?,?,?)",
                       (mid, now, state, error or "The read-only device report is ready."))


def _read(mid, device_id, ip, report_type, inventory_revision):
    link = store.one("SELECT v.credential FROM device_vault_links v JOIN network_switches s ON s.id=v.device_id "
                     "WHERE v.device_id=? AND v.ip=? AND s.ip=v.ip", (device_id, ip))
    if not link:
        _finish(mid, None, ip, "The device Vault link is no longer available for this IP.")
        return
    protected = bytearray(link["credential"])
    try:
        host_key = _host_key_value(_inventory_host_key(device_id, ip))
        report = _collect(ip, protected, report_type, host_key)
        report["type"] = report_type
    except ssh.SwitchError as exc:
        _finish(mid, None, ip, str(exc))
    except (OSError, ImportError):
        _finish(mid, None, ip, "Windows could not open the device credential or complete its SSH session.")
    else:
        _finish(mid, report, ip, None, inventory_revision)
    finally:
        protected[:] = bytes(len(protected))


def register(route, ApiError):
    def get_device(value):
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) < 19:
            value = int(value)
        if type(value) is not int or not 0 < value < 2**63:
            raise ApiError(400, "Select an inventory device.")
        _ensure()
        device = store.one("SELECT id,ip,name,site,vendor,model,revision FROM network_switches WHERE id=?", (value,))
        if not device:
            raise ApiError(404, "The device is not in this company's inventory.")
        return device

    def local(req):
        _require_local_dashboard(req, ApiError)

    def save_link(device, protected):
        try:
            db = store.con()
            with db:
                row = db.execute("INSERT INTO device_vault_links(device_id,ip,credential) "
                                 "SELECT id,ip,? FROM network_switches WHERE id=? AND ip=? "
                                 "ON CONFLICT(device_id) DO UPDATE SET ip=excluded.ip,credential=excluded.credential",
                                 (protected, device["id"], device["ip"]))
                if not row.rowcount:
                    raise ApiError(409, "The device IP changed. Reopen its inventory record.")
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                           (time.time(), "operator", "device.vault_link", json.dumps({"id": device["id"]})))
        finally:
            protected[:] = bytes(len(protected))
        return {"vault_linked": True}

    @route("GET", "/api/switches/device")
    def detail(req, query, body):
        device = get_device(query.get("id"))
        args = (device["id"], device["ip"])
        linked = store.one("SELECT 1 FROM device_vault_links WHERE device_id=? AND ip=?", args)
        latest = store.one("SELECT m.id,m.status,m.error FROM device_read_runs r JOIN missions m ON m.id=r.change_ref "
                           "WHERE r.device_id=? AND r.ip=? ORDER BY m.num DESC LIMIT 1", args)
        result = store.one("SELECT report,finished_at FROM device_read_runs WHERE device_id=? AND ip=? AND report IS NOT NULL "
                           "ORDER BY finished_at DESC LIMIT 1", args)
        attachment = store.one("SELECT id,name,imported_at FROM knowledge_documents WHERE source_key=? AND source=?",
                               _configuration_source(*args))
        host_key = _inventory_host_key(*args)
        host_key_status = "inventory" if host_key else "local" if ssh.has_local_host_key(device["ip"]) else "missing"
        return {"device": device, "vault_linked": bool(linked), "latest_mission": latest,
                "report": json.loads(result["report"]) if result else None,
                "collected_at": result["finished_at"] if result else None, "configuration_attachment": attachment,
                "ssh_host_key": {"status": host_key_status, "fingerprint": host_key["fingerprint"] if host_key else None}}

    @route("GET", "/api/switches/device/port-config")
    def port_config(req, query, body):
        local(req)
        device = get_device(query.get("id"))
        ip = device["ip"]
        # Device credentials are DPAPI-protected and scoped to this inventory record.
        link = store.one("SELECT credential FROM device_vault_links WHERE device_id=? AND ip=?", (device["id"], ip))
        if not link:
            raise ApiError(409, "Link a Vault credential to this device before loading its ports.")
        from credential_prompt_windows import open_credentials
        host_key = _host_key_value(_inventory_host_key(device["id"], ip))
        try:
            if not host_key:
                raise ssh.SwitchError("Verify the SSH host key in Inventory before loading ports.")
            ssh.verify_handshake(ip, host_key=host_key)
            with open_credentials(bytearray(link["credential"])) as login, ssh.connect(*login, target=ip, host_key=host_key) as client:
                result = ssh.read_port_configuration(client)
        except (OSError, ssh.SwitchError) as exc:
            raise ApiError(409, str(exc) or "Could not read the switch port configuration.") from exc
        return {"device": device, "configuration": result}

    def host_key_target(req, body):
        local(req)
        device = get_device(body.get("id"))
        if body.get("ip") != device["ip"]:
            raise ApiError(409, "The device IP changed. Reopen its inventory record.")
        if not _private_ipv4(device["ip"]):
            raise ApiError(400, "SSH host-key verification requires a private IPv4 address.")
        if not ssh.ssh_available():
            raise ApiError(503, "Install the local Vault SSH dependency before verifying devices.")
        return device

    def probe_host_key(ip):
        try:
            return ssh.inspect_host_key(ip)
        except ssh.SwitchError as exc:
            raise ApiError(409, str(exc)) from exc

    @route("POST", "/api/switches/device/host-key/check")
    def check_host_key(req, query, body):
        device = host_key_target(req, body)
        key = probe_host_key(device["ip"])
        return {"key_type": key.get_name(), "fingerprint": ssh.key_fingerprint(key)}

    @route("POST", "/api/switches/device/host-key/trust")
    def trust_host_key(req, query, body):
        device = host_key_target(req, body)
        expected = body.get("fingerprint")
        public_key = body.get("public_key")
        if expected is None and isinstance(public_key, str) and len(public_key) <= 4400:
            match = re.fullmatch(r"(?:ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521))\s+([A-Za-z0-9+/=]+)(?:[ \t].*)?",
                                 public_key.strip())
            if match:
                try:
                    digest = hashlib.sha256(base64.b64decode(match[1], validate=True)).digest()
                    expected = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")
                except ValueError:
                    pass
        if not isinstance(expected, str) or not re.fullmatch(r"SHA256:[a-zA-Z0-9+/]{43}", expected):
            raise ApiError(400, "Enter the SHA256 fingerprint or SSH public host key from a trusted source.")
        device_id, ip = device["id"], device["ip"]
        previous = _inventory_host_key(device_id, ip)
        key = probe_host_key(ip)
        observed = ssh.key_fingerprint(key)
        if not hmac.compare_digest(expected, observed):
            raise ApiError(409, "The verified fingerprint does not match the key the device presented.")
        if previous and previous["fingerprint"] != observed and body.get("replace") is not True:
            raise ApiError(409, "Confirm replacement of the saved device key after independent verification.")
        db = store.con()
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = _inventory_host_key(device_id, ip)
            if current != previous:
                raise ApiError(409, "The device key has changed in Inventory. Reopen verification.")
            saved = db.execute("INSERT INTO device_ssh_host_keys(device_id,ip,key_type,key_bytes,fingerprint) "
                               "SELECT id,ip,?,?,? FROM network_switches WHERE id=? AND ip=? AND revision=? "
                               "ON CONFLICT(device_id) DO UPDATE SET ip=excluded.ip,key_type=excluded.key_type,"
                               "key_bytes=excluded.key_bytes,fingerprint=excluded.fingerprint",
                               (key.get_name(), key.asbytes(), observed, device_id, ip, device["revision"]))
            if not saved.rowcount:
                raise ApiError(409, "The device changed. Reopen its inventory record.")
            db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                       (time.time(), "operator", "device.ssh_host_key_verified",
                        json.dumps({"id": device_id, "ip": ip, "fingerprint": observed})))
        return {"status": "inventory", "fingerprint": observed}

    @route("POST", "/api/switches/device/credential")
    def credential(req, query, body):
        local(req)
        device = get_device(body.get("id"))
        entry_id = body.get("entry_id")
        if entry_id is None and body.get("unlink") is True:
            store.execute("DELETE FROM device_vault_links WHERE device_id=?", (device["id"],))
            store.audit("operator", "device.vault_unlink", {"id": device["id"]})
            return {"vault_linked": False}
        if not _private_ipv4(device["ip"]) or not isinstance(entry_id, str) or not 1 <= len(entry_id) <= 64:
            raise ApiError(400, "Choose a Vault entry for this device’s private IPv4 address.")
        try:
            protected = credential_vault.scoped_ciphertext(entry_id, device["ip"])
        except credential_vault.CredentialUnavailable as exc:
            raise ApiError(409, "Choose an available Vault credential whose service label matches the exact device IP.") from exc
        return save_link(device, protected)

    @route("POST", "/api/switches/device/credential/save")
    def save_credential(req, query, body):
        local(req)
        device = get_device(body.get("id"))
        if body.get("ip") != device["ip"]:
            raise ApiError(409, "The device IP changed. Reopen its inventory record.")
        if not _private_ipv4(device["ip"]):
            raise ApiError(400, "A device Vault link requires a private IPv4 address.")
        protected = credential_vault.seal_inline_credentials(body.pop("username", None), body.pop("password", None), ApiError)
        return save_link(device, protected)

    def check_read_state(db, device_id, ip, *, reuse_running):
        if not db.execute("SELECT 1 FROM device_vault_links v JOIN network_switches s ON s.id=v.device_id "
                          "WHERE v.device_id=? AND v.ip=? AND s.ip=v.ip", (device_id, ip)).fetchone():
            raise ApiError(409, "Link a Vault credential to this exact inventory IP before running the report.")
        active = db.execute("SELECT m.id FROM device_read_runs r JOIN missions m ON m.id=r.change_ref "
                            "WHERE r.device_id=? AND m.status='running'", (device_id,)).fetchone()
        if active and not reuse_running:
            raise ApiError(409, "A report is already running for this device.")
        return {"mission_id": active["id"], "status": "running"} if active else None

    def start_read(device, report_type, *, reuse_running=True):
        ip = device["ip"]
        if not _private_ipv4(ip):
            raise ApiError(400, "Inventory reports require a private IPv4 device.")
        if not ssh.ssh_available():
            raise ApiError(503, "Install the local Vault SSH dependency before reading devices.")
        db = store.con()
        if active := check_read_state(db, device["id"], ip, reuse_running=reuse_running):
            return active
        try:
            host_key = _host_key_value(_inventory_host_key(device["id"], ip))
            ssh.verify_handshake(ip, host_key=host_key)
        except ssh.SwitchError as exc:
            store.audit("operator", "device.ssh_check_blocked", {"id": device["id"], "ip": ip, "reason": str(exc)})
            raise ApiError(409, str(exc)) from exc
        with missions._mlock:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if active := check_read_state(db, device["id"], ip, reuse_running=reuse_running):
                    return active
                num = (db.execute("SELECT MAX(num) FROM missions").fetchone()[0] or 1000) + 1
                mid = f"NX-{num}"
                now = time.time()
                db.execute("INSERT INTO missions(id,num,name,objective,status,created_at,started_at,max_steps,time_limit_min) "
                           "VALUES(?,?,?,?,'running',?,?,1,5)", (mid, num, f"Device report · {device['name'] or ip}",
                           f"Collect a read-only {REPORT_TYPES[report_type]} inventory report for {ip} over SSH.", now, now))
                db.execute("INSERT INTO mission_steps(mission_id,idx,agent,title,status,started_at) "
                           "VALUES(?,0,'SOCOMEC','Read the approved device configuration','running',?)", (mid, now))
                db.execute("INSERT INTO device_read_runs(change_ref,device_id,ip) VALUES(?,?,?)", (mid, device["id"], ip))
                db.execute("INSERT INTO mission_events(mission_id,ts,kind,text) VALUES(?,?,?,?)",
                           (mid, now, "created", "The operator started a read-only inventory report."))
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                           (now, "operator", "device.read", json.dumps({"id": device["id"], "mission": mid, "type": report_type})))
            company.spawn(_read, mid, device["id"], ip, report_type, device["revision"],
                          daemon=True, name=f"device-read-{mid}").start()
        return {"mission_id": mid, "status": "running"}

    def requested_type(body):
        report_type = body.get("type", "aos-cx")
        if not isinstance(report_type, str) or report_type not in REPORT_TYPES:
            raise ApiError(400, "Choose Windows, Linux, or Aruba AOS-CX.")
        if body.get("confirmed") is not True:
            raise ApiError(400, "Confirm the read-only report request.")
        return report_type

    @route("POST", "/api/switches/device/read")
    def read(req, query, body):
        local(req)
        report_type = requested_type(body)
        device = get_device(body.get("id"))
        if body.get("ip", device["ip"]) != device["ip"]:
            raise ApiError(409, "The device IP changed. Reopen its inventory record.")
        return start_read(device, report_type)

    def batch_worker(batch_id, report_type):
        db = store.con()
        while True:
            with db:
                item = db.execute("UPDATE device_report_batch_items SET status='checking' WHERE rowid=("
                                  "SELECT rowid FROM device_report_batch_items WHERE batch_id=? AND status='queued' "
                                  "ORDER BY rowid LIMIT 1) RETURNING device_id,ip", (batch_id,)).fetchone()
            if not item:
                return
            args = batch_id, item["device_id"]
            try:
                device = get_device(item["device_id"])
                if device["ip"] != item["ip"]:
                    raise ApiError(409, "The device IP changed. Select the current inventory record and try again.")
                mission_id = start_read(device, report_type, reuse_running=False)["mission_id"]
            except ApiError as exc:
                store.execute("UPDATE device_report_batch_items SET status='blocked',error=? WHERE batch_id=? AND device_id=?",
                              (str(exc), *args))
                continue
            except Exception:
                logging.getLogger(__name__).exception("Could not start Inventory report batch %s for device %s", *args)
                store.execute("UPDATE device_report_batch_items SET status='blocked',error=? WHERE batch_id=? AND device_id=?",
                              ("An internal error prevented this device report from starting.", *args))
                continue
            store.execute("UPDATE device_report_batch_items SET status='submitted',mission_id=? WHERE batch_id=? AND device_id=?",
                          (mission_id, *args))
            while store.one("SELECT id FROM missions WHERE id=? AND status='running'", (mission_id,)):
                time.sleep(1)

    @route("GET", "/api/switches/report-batch")
    def report_batch(req, query, body):
        _ensure()
        batch = store.one("SELECT * FROM device_report_batches ORDER BY id DESC LIMIT 1")
        if batch:
            items = store.query("SELECT r.device_id,r.ip,n.name,n.site,r.mission_id,"
                                "COALESCE(m.error,r.error) AS error,CASE "
                                "WHEN m.status='running' THEN 'running' WHEN m.result IS NOT NULL AND m.error IS NULL THEN 'ready' "
                                "WHEN r.mission_id IS NOT NULL THEN 'failed' ELSE r.status END AS status "
                                "FROM device_report_batch_items r LEFT JOIN missions m ON m.id=r.mission_id "
                                "LEFT JOIN network_switches n ON n.id=r.device_id AND n.ip=r.ip "
                                "WHERE r.batch_id=? ORDER BY r.rowid", (batch["id"],))
            batch["items"] = items
            batch["active"] = any(item["status"] in ("queued", "checking", "running") for item in items)
        return {"batch": batch}

    @route("DELETE", "/api/switches/report-batch")
    def clear_report_batch(req, query, body):
        local(req)
        batch_id = body.get("id") if isinstance(body, dict) else None
        db = store.con()
        with db:
            db.execute("BEGIN IMMEDIATE")
            if batch_id is None:
                active = db.execute("SELECT 1 FROM device_report_batch_items r LEFT JOIN missions m ON m.id=r.mission_id "
                                    "WHERE r.status IN ('queued','checking') OR m.status='running' LIMIT 1").fetchone()
                if active:
                    raise ApiError(409, "Wait for the active report batch to finish before clearing Inventory results.")
                count = db.execute("SELECT COUNT(*) FROM device_report_batches").fetchone()[0]
                db.execute("DELETE FROM device_report_batches")
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                           (time.time(), "operator", "device.report_batches_clear", json.dumps({"count": count})))
                return {"cleared": count}
            if type(batch_id) is not int or batch_id <= 0:
                raise ApiError(400, "Choose a valid report batch.")
            active = db.execute("SELECT 1 FROM device_report_batch_items r LEFT JOIN missions m ON m.id=r.mission_id "
                                "WHERE r.batch_id=? AND (r.status IN ('queued','checking') OR m.status='running') LIMIT 1",
                                (batch_id,)).fetchone()
            if active:
                raise ApiError(409, "Wait for this report batch to finish before removing it.")
            deleted = db.execute("DELETE FROM device_report_batches WHERE id=?", (batch_id,)).rowcount
            if deleted:
                db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                           (time.time(), "operator", "device.report_batch_remove", json.dumps({"id": batch_id})))
        return {"removed": bool(deleted)}

    def batch_selection(body):
        devices = body.get("devices")
        if not isinstance(devices, list) or not devices:
            raise ApiError(400, "Select devices from Inventory.")
        chosen = {}
        for item in devices:
            if (not isinstance(item, dict) or type(item.get("id")) is not int or not 0 < item["id"] < 2**63
                    or not isinstance(item.get("ip"), str) or not 1 <= len(item["ip"]) <= 45):
                raise ApiError(400, "Select valid device records from Inventory.")
            if item["id"] in chosen and item["ip"] != chosen[item["id"]]:
                raise ApiError(400, "A device has conflicting IP addresses in the selection.")
            chosen[item["id"]] = item["ip"]
        return chosen

    def batch_requirements(chosen):
        keys = ssh.local_host_keys()
        checks = []
        for device_id, ip in chosen.items():
            row = store.one("SELECT n.id,n.ip,n.name,n.site,v.device_id IS NOT NULL AS vault_linked,"
                            "k.device_id IS NOT NULL AS inventory_key FROM network_switches n "
                            "LEFT JOIN device_vault_links v ON v.device_id=n.id AND v.ip=n.ip "
                            "LEFT JOIN device_ssh_host_keys k ON k.device_id=n.id AND k.ip=n.ip "
                            "WHERE n.id=? AND n.ip=?", (device_id, ip))
            if not row:
                checks.append({"id": device_id, "ip": ip, "error": "The device address changed or is unavailable."})
                continue
            if not _private_ipv4(ip):
                row["error"] = "Reports require a private IPv4 address."
            row["host_key_verified"] = bool(row.pop("inventory_key") or (keys is not None and keys.lookup(ip)))
            checks.append(row)
        return checks

    @route("POST", "/api/switches/report-batch/readiness")
    def batch_readiness(req, query, body):
        local(req)
        chosen = batch_selection(body)
        _ensure()
        return {"devices": batch_requirements(chosen)}

    @route("POST", "/api/switches/report-batch")
    def create_report_batch(req, query, body):
        local(req)
        report_type = requested_type(body)
        chosen = batch_selection(body)
        _ensure()
        db = store.con()
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM device_report_batch_items r LEFT JOIN missions m ON m.id=r.mission_id "
                          "WHERE r.status IN ('queued','checking') OR m.status='running' LIMIT 1").fetchone():
                raise ApiError(409, "A report batch is already running.")
            checks = batch_requirements(chosen)
            if any(row.get("error") or not row.get("vault_linked") or not row.get("host_key_verified") for row in checks):
                return {"setup_required": True, "devices": checks}
            batch_id = db.execute("INSERT INTO device_report_batches(report_type,created_at) VALUES(?,?)",
                                  (report_type, time.time())).lastrowid
            db.executemany("INSERT INTO device_report_batch_items(batch_id,device_id,ip) VALUES(?,?,?)",
                           ((batch_id, device_id, ip) for device_id, ip in chosen.items()))
        for index in range(min(BATCH_WORKERS, len(chosen))):
            company.spawn(batch_worker, batch_id, report_type, daemon=True, name=f"report-batch-{batch_id}-{index}").start()
        return {"id": batch_id}

    def recover():
        _ensure()
        store.execute("UPDATE device_report_batch_items SET status='blocked',error=? WHERE status IN ('queued','checking')",
                      ("SOCOMEC restarted before collection started. Select the device and run the report again.",))
        rows = store.query("SELECT m.id,r.ip FROM device_read_runs r JOIN missions m ON m.id=r.change_ref WHERE m.status='running'")
        for row in rows:
            _finish(row["id"], None, row["ip"], "SOCOMEC restarted before the device read completed. Start a new read from Inventory.")

    company.each(recover)
