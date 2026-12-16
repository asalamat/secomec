"""Export saved switch reports for the read-only SharePoint switch view."""

import argparse
from contextlib import closing
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from device_reports import LEGACY_HP_PLATFORM, LEGACY_HP_PORT, LEGACY_HP_PORT_NAME, _redact_config


PHYSICAL_PORT = re.compile(r"\d+/\d+/\d+(?::\d+)?")
INTERFACE = re.compile(r"interface (\d+/\d+/\d+(?::\d+)?)", re.IGNORECASE)
LEGACY_INTERFACE = re.compile(rf"interface ({LEGACY_HP_PORT_NAME})", re.IGNORECASE)


def port_configuration(configuration, *, legacy_hp=False):
    stanzas = {}
    current = None
    for line in _redact_config(configuration or "").splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            pattern = LEGACY_INTERFACE if legacy_hp else INTERFACE
            match = pattern.fullmatch(line.rstrip())
            current = stanzas.setdefault(match[1].upper(), []) if match else None
        if current is not None:
            current.append(line.rstrip())
    return stanzas


def port_sort_key(name):
    return tuple((0, int(part)) if part.isdecimal() else (1, part.upper())
                 for part in re.findall(r"[A-Za-z]+|\d+", name))


def switch_record(row):
    report = json.loads(row["report"])
    legacy_hp = report.get("platform") == LEGACY_HP_PLATFORM
    stanzas = port_configuration(report.get("configuration"), legacy_hp=legacy_hp)
    port_pattern = LEGACY_HP_PORT if legacy_hp else PHYSICAL_PORT
    statuses = {port["port"].upper(): port for port in report.get("ports", []) if port_pattern.fullmatch(port["port"])}
    ports = []
    for name in sorted(statuses.keys() | stanzas.keys(), key=port_sort_key):
        status = statuses.get(name, {})
        link = status.get("link", "").lower()
        state = "disabled" if status.get("enabled", "").lower() == "no" else link
        vlan = status.get("vlan", "")
        ports.append({
            "name": name,
            "state": state if state in {"up", "down", "disabled"} else "unknown",
            "mode": status.get("mode", ""),
            "vlan": "" if vlan == "--" else vlan,
            "configuration": "\n".join(stanzas.get(name, ())),
        })
    device = {
        "name": report.get("hostname") or row["name"] or row["ip"],
        "ip": row["ip"],
        "model": report.get("model") or row["model"],
        "site": (row["site"] or "").strip(),
        "ports": ports,
    }
    if row["finished_at"] is not None:
        device["collectedAt"] = row["finished_at"]
    return device


def read_snapshot(database):
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT s.name, s.ip, s.model, s.site, r.report, r.finished_at
            FROM network_switches AS s
            JOIN device_read_runs AS r ON r.change_ref = (
                SELECT candidate.change_ref FROM device_read_runs AS candidate
                WHERE candidate.device_id = s.id AND candidate.ip = s.ip AND candidate.report IS NOT NULL
                ORDER BY candidate.finished_at DESC, candidate.change_ref DESC LIMIT 1
            )
            WHERE json_extract(r.report, '$.platform') IN ('Aruba AOS-CX', ?)
            ORDER BY s.name COLLATE NOCASE, s.ip
        """, (LEGACY_HP_PLATFORM,))
        return {"version": 1, "switches": [switch_record(row) for row in rows]}


def add_controller_sites(snapshot, database):
    try:
        sites = json.loads(database.with_name("switch-controllers.local.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if not isinstance(sites, list) or any(not isinstance(site, dict) or not isinstance(site.get("site"), str)
                                        or not isinstance(site.get("ips"), list) for site in sites):
        raise ValueError("Expected Wi-Fi controller configuration with site names and IPv4 address lists.")
    snapshot["controllerSites"] = [{"site": site["site"], "ips": [str(IPv4Address(ip)) for ip in site["ips"]]}
                                   for site in sites]


def write_snapshot(output, snapshot):
    payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
    if output.suffix.lower() == ".html":
        template = Path(__file__).resolve().parents[1] / "sharepoint-switch-view" / "snapshot-page.html"
        payload = template.read_text(encoding="utf-8").replace(
            "/* SWITCH_SNAPSHOT */ null", payload.replace("<", r"\u003c"), 1
        )
    payload = payload.encode("utf-8")
    if output.exists() and output.read_bytes() == payload:
        return False
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as temporary:
        pending = Path(temporary.name)
    try:
        pending.write_bytes(payload)
        os.replace(pending, output)
    finally:
        pending.unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="Company's NEXORA SQLite database")
    parser.add_argument("--output", type=Path, required=True, help="Destination .json or standalone .html snapshot")
    args = parser.parse_args()
    if args.output.suffix.lower() not in {".json", ".html"} or args.database.resolve() == args.output.resolve():
        parser.error("Choose a separate .json or .html output file.")
    try:
        snapshot = read_snapshot(args.database)
        if args.output.suffix.lower() == ".html":
            add_controller_sites(snapshot, args.database)
        updated = write_snapshot(args.output, snapshot)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Switch snapshot could not be exported: {exc}\n")
    if updated:
        print(f"Exported {len(snapshot['switches'])} switch reports.")
    else:
        print("Switch snapshot is already up to date.")


if __name__ == "__main__":
    main()
