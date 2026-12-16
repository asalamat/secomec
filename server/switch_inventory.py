"""Company-scoped switch inventory and bulk import."""

import csv
import io
import ipaddress
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import store


SCHEMA = """
CREATE TABLE IF NOT EXISTS network_switches (
    id INTEGER PRIMARY KEY,
    ip TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    site TEXT NOT NULL,
    vendor TEXT NOT NULL,
    model TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS network_discovery_scans (
    id INTEGER PRIMARY KEY,
    subnet TEXT NOT NULL,
    scanned_at REAL NOT NULL,
    tested INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS network_discovery_hosts (
    scan_id INTEGER NOT NULL REFERENCES network_discovery_scans(id),
    ip TEXT NOT NULL,
    ssh INTEGER NOT NULL,
    rdp INTEGER NOT NULL,
    PRIMARY KEY (scan_id, ip)
);
CREATE TABLE IF NOT EXISTS network_inventory_observations (
    ip TEXT PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES network_discovery_scans(id),
    ssh INTEGER NOT NULL,
    rdp INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS network_subnet_locations (
    subnet TEXT PRIMARY KEY,
    site TEXT NOT NULL,
    scan_id INTEGER NOT NULL REFERENCES network_discovery_scans(id)
);
"""
FIELDS = ("ip", "name", "site", "vendor", "model")
INSERT = "INSERT INTO network_switches(ip,name,site,vendor,model) VALUES(?,?,?,?,?) ON CONFLICT(ip) DO NOTHING"
IMPORT_LIMIT = 5000
PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
PORTS = (22, 3389)
_scan_lock = threading.Lock()


def scan_subnet(value):
    if not isinstance(value, str) or len(value) > 32 or "/" not in value:
        raise ValueError("Enter a private IPv4 subnet in CIDR format, such as 10.17.102.0/24.")
    try:
        network = ipaddress.IPv4Network(value.strip(), strict=True)
    except ValueError as exc:
        raise ValueError("Use a valid IPv4 network address and prefix, such as 10.17.102.0/24.") from exc
    if network.prefixlen < 24 or not any(network.subnet_of(block) for block in PRIVATE_NETWORKS):
        raise ValueError("Scan one private IPv4 subnet at a time, with a /24 or longer prefix.")
    return network


def port_reachable(address, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.75)
            return connection.connect_ex((address, port)) == 0
    except OSError:
        return False


def probe(address):
    ip = str(address)
    ssh, rdp = (port_reachable(ip, port) for port in PORTS)
    return ip, ssh, rdp


def discovery_result(scan):
    if scan:
        hosts = store.query("SELECT ip,ssh,rdp FROM network_discovery_hosts WHERE scan_id=?", (scan["id"],))
        scan["hosts"] = sorted(hosts, key=lambda host: ipaddress.IPv4Address(host["ip"]))
    return {"scan": scan}


def inventory_text(value, label):
    if not isinstance(value, str) or len(value.strip()) > 120 or any(ord(char) < 32 for char in value.strip()):
        raise ValueError(f"{label} must be plain text of up to 120 characters.")
    return value.strip()


def switch_fields(data):
    values = [inventory_text(data.get(field, ""), field.capitalize()) for field in FIELDS]
    try:
        if "%" in values[0]:
            raise ValueError
        values[0] = str(ipaddress.ip_address(values[0]))
    except ValueError as exc:
        raise ValueError("Enter a valid management IP address.") from exc
    return values


def csv_switches(source):
    reader = csv.reader(io.StringIO(source.lstrip("\ufeff"), newline=""), strict=True)
    headers = [field.strip().lower() for field in next(reader, [])]
    headers = ["site" if field == "location" else field for field in headers]
    if ("ip" not in headers or len(headers) != len(set(headers)) or any(field not in FIELDS for field in headers)):
        raise ValueError("Use an ip column and optionally name, location (or site), vendor, and model.")
    rows = []
    for cells in reader:
        if not any(cell.strip() for cell in cells):
            continue
        if len(rows) == IMPORT_LIMIT:
            raise ValueError(f"Import up to {IMPORT_LIMIT:,} switches per file.")
        try:
            if len(cells) != len(headers):
                raise ValueError("The number of fields does not match the header.")
            rows.append(switch_fields(dict(zip(headers, cells))))
        except ValueError as exc:
            raise ValueError(f"CSV line {reader.line_num}. {exc}") from exc
    if not rows:
        raise ValueError("Add at least one switch to the CSV.")
    return rows


def audit(db, action, detail):
    db.execute("INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
               (time.time(), "operator", "switch_inventory." + action, json.dumps(detail)))


def save_discovered_devices(db, scan_id, subnet, site):
    added = db.execute("INSERT INTO network_switches(ip,name,site,vendor,model) "
                       "SELECT ip,'',?,'','' FROM network_discovery_hosts WHERE scan_id=? "
                       "ON CONFLICT(ip) DO NOTHING", (site, scan_id)).rowcount
    assigned = 0
    remembered = 0
    if site:
        remembered = db.execute("INSERT INTO network_subnet_locations(subnet,site,scan_id) VALUES(?,?,?) "
                                "ON CONFLICT(subnet) DO UPDATE SET site=excluded.site,scan_id=excluded.scan_id "
                                "WHERE excluded.scan_id>network_subnet_locations.scan_id OR "
                                "(excluded.scan_id=network_subnet_locations.scan_id AND excluded.site<>network_subnet_locations.site)",
                                (subnet, site, scan_id)).rowcount
        assigned = db.execute("UPDATE network_switches SET site=?,revision=revision+1 WHERE site='' AND ip IN "
                              "(SELECT ip FROM network_discovery_hosts WHERE scan_id=?)", (site, scan_id)).rowcount
    updated = db.execute("INSERT INTO network_inventory_observations(ip,scan_id,ssh,rdp) "
                         "SELECT ip,scan_id,ssh,rdp FROM network_discovery_hosts WHERE scan_id=? "
                         "ON CONFLICT(ip) DO UPDATE SET scan_id=excluded.scan_id,ssh=excluded.ssh,rdp=excluded.rdp "
                         "WHERE excluded.scan_id>network_inventory_observations.scan_id", (scan_id,)).rowcount
    summary = {"added": added, "observations": updated, "assigned": assigned}
    if added or updated or assigned or remembered:
        audit(db, "save_scan", {"id": scan_id, **summary})
    return summary


def register(route, ApiError):
    def local_discovery(req):
        host = req.headers.get("Host", "").lower()
        port = req.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or req.headers.get("Origin", "").lower() != f"http://{host}":
            raise ApiError(403, "Open network discovery on the local SOCOMEC dashboard.")

    @route("GET", "/api/switches")
    def listing(req, query, body):
        store.ensure(SCHEMA, "switch_inventory")
        return {"switches": store.query("SELECT s.*,o.ssh,o.rdp,d.scanned_at FROM network_switches s "
                                        "LEFT JOIN network_inventory_observations o ON o.ip=s.ip "
                                        "LEFT JOIN network_discovery_scans d ON d.id=o.scan_id "
                                        "ORDER BY s.site COLLATE NOCASE,s.name COLLATE NOCASE,s.ip")}

    @route("GET", "/api/switches/discovery")
    def latest_scan(req, query, body):
        store.ensure(SCHEMA, "switch_inventory")
        result = discovery_result(store.one("SELECT * FROM network_discovery_scans ORDER BY id DESC LIMIT 1"))
        result["locations"] = store.query("SELECT subnet,site FROM network_subnet_locations ORDER BY subnet")
        return result

    @route("POST", "/api/switches/discovery")
    def discover(req, query, body):
        local_discovery(req)
        try:
            network = scan_subnet(body.get("subnet"))
            site = inventory_text(body.get("site", ""), "Location")
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        if not _scan_lock.acquire(blocking=False):
            raise ApiError(409, "A scan is already running. Wait for it to finish.")
        try:
            scanned_at = time.time()
            addresses = list(network.hosts())
            with ThreadPoolExecutor(max_workers=24) as workers:
                found = [result for result in workers.map(probe, addresses) if any(result[1:])]
            store.ensure(SCHEMA, "switch_inventory")
            db = store.con()
            with db:
                scan = {"subnet": str(network), "scanned_at": scanned_at, "tested": len(addresses)}
                scan["id"] = db.execute("INSERT INTO network_discovery_scans(subnet,scanned_at,tested) VALUES(?,?,?)",
                                        (scan["subnet"], scanned_at, len(addresses))).lastrowid
                db.executemany("INSERT INTO network_discovery_hosts(scan_id,ip,ssh,rdp) VALUES(?,?,?,?)",
                               ((scan["id"], *result) for result in found))
                audit(db, "scan", {"id": scan["id"], "found": len(found)})
                saved = save_discovered_devices(db, scan["id"], scan["subnet"], site) if site else None
            return {**discovery_result(scan), "saved": saved}
        finally:
            _scan_lock.release()

    @route("POST", "/api/switches/discovery/save")
    def save_scan(req, query, body):
        local_discovery(req)
        scan_id = body.get("id")
        if type(scan_id) is not int or not 0 < scan_id < 2**63:
            raise ApiError(400, "Choose a saved scan result.")
        try:
            site = inventory_text(body.get("site", ""), "Location")
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        store.ensure(SCHEMA, "switch_inventory")
        db = store.con()
        with db:
            scan = db.execute("SELECT subnet FROM network_discovery_scans WHERE id=?", (scan_id,)).fetchone()
            if scan is None:
                raise ApiError(404, "Scan result not found in this company's inventory.")
            return save_discovered_devices(db, scan_id, scan["subnet"], site)

    @route("POST", "/api/switches")
    def save(req, query, body):
        try:
            fields = switch_fields(body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        switch_id, revision = body.get("id"), body.get("revision")
        if switch_id is not None and any(type(value) is not int or not 0 < value < 2**63 for value in (switch_id, revision)):
            raise ApiError(400, "Select a valid switch record.")
        store.ensure(SCHEMA, "switch_inventory")
        db = store.con()
        with db:
            if switch_id is None:
                result = db.execute(INSERT, fields)
                if not result.rowcount:
                    raise ApiError(409, "That management IP is already in the inventory.")
                switch_id = result.lastrowid
                audit(db, "add", {"id": switch_id})
            else:
                result = db.execute("UPDATE network_switches SET ip=?,name=?,site=?,vendor=?,model=?,revision=revision+1 "
                                    "WHERE id=? AND revision=? AND NOT EXISTS "
                                    "(SELECT 1 FROM network_switches WHERE ip=? AND id<>?)",
                                    (*fields, switch_id, revision, fields[0], switch_id))
                if not result.rowcount:
                    raise ApiError(409, "This record has changed or the management IP is already in use. Reload the inventory.")
                audit(db, "edit", {"id": switch_id})
        return {"id": switch_id}

    @route("POST", "/api/switches/remove")
    def remove_devices(req, query, body):
        # This is destructive to the inventory record and its device bindings,
        # so accept it only from the same local dashboard origin.
        import device_reports
        device_reports._require_local_dashboard(req, ApiError)
        devices = body.get("devices")
        if not isinstance(devices, list):
            devices = []
        ids = [item.get("id") for item in devices if isinstance(item, dict)]
        if (body.get("confirmed") is not True or not devices or len(devices) > 500
                or len(ids) != len(devices) or any(type(value) is not int or not 0 < value < 2**63 for value in ids)
                or any(not isinstance(item.get("ip"), str) or not 1 <= len(item["ip"]) <= 45 for item in devices)
                or len(set(ids)) != len(ids)):
            raise ApiError(400, "Confirm removal of one or more valid selected devices.")
        store.ensure(SCHEMA, "switch_inventory")
        device_reports._ensure()
        db = store.con()
        marks = ",".join("?" for _ in ids)
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(f"SELECT id,ip FROM network_switches WHERE id IN ({marks})", tuple(ids)).fetchall()
            if len(rows) != len(ids):
                raise ApiError(409, "One or more devices changed or were already removed. Reload the inventory.")
            expected = {item["id"]: item["ip"] for item in devices}
            if any(expected[row["id"]] != row["ip"] for row in rows):
                raise ApiError(409, "One or more device addresses changed. Reload the inventory and select them again.")
            active = db.execute(
                "SELECT 1 FROM device_report_batch_items r LEFT JOIN missions m ON m.id=r.mission_id "
                f"WHERE r.device_id IN ({marks}) AND (r.status IN ('queued','checking') OR m.status='running') LIMIT 1",
                tuple(ids)).fetchone()
            if active:
                raise ApiError(409, "A report is running or queued for a selected device. Wait for it to finish before removing the device.")
            for row in rows:
                db.execute("DELETE FROM device_vault_links WHERE device_id=?", (row["id"],))
                db.execute("DELETE FROM device_ssh_host_keys WHERE device_id=?", (row["id"],))
                # Mission reports remain in the Changes history; drop their
                # inventory pointer so its foreign key does not block removal.
                db.execute("DELETE FROM device_read_runs WHERE device_id=?", (row["id"],))
                db.execute("DELETE FROM network_inventory_observations WHERE ip=?", (row["ip"],))
                db.execute("DELETE FROM network_switches WHERE id=?", (row["id"],))
            audit(db, "remove", {"ids": sorted(ids), "count": len(ids)})
        return {"removed": len(ids)}

    @route("POST", "/api/switches/import")
    def import_csv(req, query, body):
        source = body.get("csv")
        if not isinstance(source, str) or len(source) > 2_000_000:
            raise ApiError(400, "Choose a CSV file under 2 MB.")
        try:
            rows = csv_switches(source)
        except (csv.Error, ValueError) as exc:
            raise ApiError(400, str(exc)) from exc
        store.ensure(SCHEMA, "switch_inventory")
        db = store.con()
        with db:
            added = db.executemany(INSERT, rows).rowcount
            summary = {"added": added, "duplicates": len(rows) - added}
            audit(db, "import", summary)
        return summary
