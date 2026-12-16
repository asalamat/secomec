"""Collect a dated switch port report through NEXORA's device Vault links."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html import escape
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import switch_descriptions as ssh

CX_MODEL = re.compile(r"\b(?:4100i|6000|6100|6200[FM]?|6300[FM]?|6400)\b", re.I)
CX_VERSION = re.compile(r"^\s*(?:AOS-CX|ArubaOS-CX)\s*$", re.I | re.M)
LEGACY_VERSION = re.compile(r"ArubaOS-Switch|ProCurve|\b[A-Z]{1,2}\.1[356]\.\d+", re.I)
AUTH_REJECTED = "The switch rejected the attached Vault credential."
PHYSICAL_PORT = re.compile(
    r"^Interface[ \t]+(\d+/\d+/\d+)[ \t]+is[ \t]+([^\r\n]+)", re.M
)
LEGACY_ROW = re.compile(
    r"^\s*(\S+)\s+(\S+)\s*\|\s*([\d,.]+)\s+[\d,.]+\s+([\d.]+)%?"
    r"\s*\|\s*([\d,.]+)\s+[\d,.]+\s+([\d.]+)%?\s*$"
)


@dataclass(frozen=True)
class Port:
    number: str
    state: str
    description: str
    speed: str
    interval: str
    rx_mbps: float | None
    tx_mbps: float | None
    rx_util: float | None
    tx_util: float | None
    tx_drops: str = ""
    crc_errors: str = ""

    @property
    def peak(self):
        return max((v for v in (self.rx_util, self.tx_util) if v is not None), default=-1)


@dataclass(frozen=True)
class ConfigSnapshot:
    digest: str
    interfaces: dict[str, str] | None


@dataclass(frozen=True)
class SwitchSample:
    ports: list[Port]
    warning: str = ""
    config: ConfigSnapshot | None = None


def config_snapshot(output, *, physical_interfaces):
    clean = ssh.ANSI_ESCAPE.sub(b"", output.encode()).decode()
    lines = [line.rstrip() for line in clean.splitlines()]
    headers = {"current configuration:", "running configuration:"}
    start = next((index + 1 for index, line in enumerate(lines) if line.strip().lower() in headers), 0)
    lines = lines[start:]
    if not any(re.match(r"^(?:hostname|interface|vlan|module|stacking)\b", line, re.I) for line in lines):
        return None
    lines = [line for line in lines if line.strip() and not re.match(
        r"^(?:!\s*$|!\s*(?:version\b|last configuration change\b)|;\s*(?:ver\b|.*configuration editor)|"
        r"[\w.()/:@-]+[>#]\s*$)", line, re.I)]
    digest = sha256("\n".join(lines).encode()).hexdigest()
    interfaces = None
    if physical_interfaces:
        sections = {}
        port = None
        for line in lines:
            if not line[:1].isspace():
                match = re.fullmatch(r"interface\s+(\d+/\d+/\d+)\s*", line, re.I)
                port = match[1] if match else None
                if port:
                    sections[port] = []
            elif port is not None:
                sections[port].append(line)
        interfaces = {port: sha256("\n".join(stanza).encode()).hexdigest() for port, stanza in sections.items()}
    return ConfigSnapshot(digest, interfaces)


def read_switches(site="Brampton"):
    query = """
        SELECT s.ip, s.name, s.site, s.model, v.credential, k.key_type, k.key_bytes,
               COALESCE(c.legacy_enabled, 0) AS legacy
        FROM network_switches s
        LEFT JOIN device_vault_links v ON s.id = v.device_id AND s.ip = v.ip
        LEFT JOIN device_ssh_host_keys k ON s.id = k.device_id AND s.ip = k.ip
        LEFT JOIN device_ssh_compatibility c ON s.id = c.device_id AND s.ip = c.ip
        WHERE ? IS NULL OR s.site = ?
    """
    database = ROOT / "data" / "nexora.db"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        return sorted(db.execute(query, (site, site)),
                      key=lambda row: ((row["site"] or "").casefold(), IPv4Address(row["ip"])))


def read_complete(client, command):
    # Larger stacks can send more output after the first apparent idle period.
    with client.get_transport().open_session(timeout=10) as channel:
        channel.settimeout(12)
        channel.set_combine_stderr(True)
        channel.exec_command(command)
        deadline = time.monotonic() + 45
        output = bytearray()
        while time.monotonic() < deadline:
            chunk = channel.recv(65_536)
            if not chunk:
                while not channel.exit_status_ready() and time.monotonic() < deadline:
                    time.sleep(.05)
                if not channel.exit_status_ready():
                    break
                if channel.recv_exit_status() not in (0, -1):
                    raise ssh.SwitchError(f"The switch rejected {command}.")
                return output.decode("utf-8", "replace")
            output.extend(chunk)
            if len(output) > 4_000_000:
                raise ssh.SwitchError(f"The response to {command} exceeded the report size limit.")
    raise ssh.SwitchError(f"The response to {command} exceeded the time limit.")


def physical_ports(text):
    matches = list(PHYSICAL_PORT.finditer(text))
    for index, header in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        block = text[header.end():end]

        def field(pattern):
            return re.search(r"^[ \t]*" + pattern, block, re.M)

        description = field(r"Description:[ \t]*([^\r\n]*)")
        speed = field(r"Speed[ \t]+([\d.]+[ \t]+[A-Za-z]+/s)")
        interval = field(r"Rate collection interval:[ \t]*(\d+)")
        rates = field(r"Mbits[ \t]*/[ \t]*sec[ \t]+([\d.]+)[ \t]+([\d.]+)")
        utilization = field(r"Utilization[ \t]+%[ \t]+([\d.]+)[ \t]+([\d.]+)")
        drops = field(r"Dropped[ \t]+[\d,]+[ \t]+([\d,]+)")
        crc = field(r"CRC/FCS[ \t]+([\d,]+)")
        yield Port(
            header[1], header[2].strip(), description[1].strip() if description else "",
            speed[1] if speed else "", interval[1] + " s" if interval else "",
            float(rates[1]) if rates else None, float(rates[2]) if rates else None,
            float(utilization[1]) if utilization else None,
            float(utilization[2]) if utilization else None,
            drops[1] if drops else "", crc[1] if crc else "",
        )


def legacy_ports(text):
    for line in text.splitlines():
        match = LEGACY_ROW.fullmatch(line)
        if match:
            yield Port(
                match[1], "", "", match[2], "Real-time",
                float(match[3].replace(",", "")) / 1000,
                float(match[5].replace(",", "")) / 1000,
                float(match[4]), float(match[6]),
            )


def trusted_key(device, local_keys, *, verify_live):
    if device["key_type"] is not None:
        return device["key_type"], device["key_bytes"]
    ip = device["ip"]
    keys = local_keys.lookup(ip) if local_keys else None
    if not keys:
        raise ssh.SwitchError("Missing trusted SSH host key.")
    if len(keys) == 1 or not verify_live:
        key = next(iter(keys.values()))
    else:
        key = ssh.inspect_host_key(ip, legacy_ssh=bool(device["legacy"]))
        if not local_keys.check(ip, key):
            raise ssh.SwitchError("The switch SSH host key did not match the trusted key.")
    return key.get_name(), key.asbytes()


def collect(device, local_keys, saved_rejections):
    from credential_prompt_windows import open_credentials

    if not device["credential"]:
        return SwitchSample([], "Missing device-scoped Vault credential.")
    if saved_rejections.get(device["ip"]) == sha256(device["credential"]).hexdigest():
        return SwitchSample([], "Prior SSH sign-in rejected. Update the device Vault link to resume collection.")
    protected = bytearray(device["credential"])
    try:
        host_key = trusted_key(device, local_keys, verify_live=True)
        with open_credentials(protected) as login, ssh.connect(
            *login, target=device["ip"], host_key=host_key, legacy_ssh=bool(device["legacy"])
        ) as client:
            def read_config(reader, is_cx):
                try:
                    raw = reader("show running-config")
                    return config_snapshot(raw, physical_interfaces=is_cx)
                except (OSError, ssh.SwitchError):
                    return None

            def read_ports(reader, is_cx):
                if is_cx:
                    ports = list(physical_ports(reader("show interface")))
                else:
                    ports = list(legacy_ports(reader("show interfaces port-utilization")))
                config = read_config(reader, is_cx)
                warning = "" if any(port.peak >= 0 for port in ports) else "No utilization values could be read. Check the switch platform and command output."
                return SwitchSample(ports, warning, config)

            def read(command):
                return read_complete(client, command)

            if CX_MODEL.search(device["model"] or ""):
                return read_ports(read, True)
            if not device["legacy"]:
                try:
                    version = read("show version")
                except ssh.SwitchError:
                    version = ""
                if CX_VERSION.search(version):
                    return read_ports(read, True)
                if LEGACY_VERSION.search(version):
                    return read_ports(read, False)
            with ssh.legacy_hp_cli(client) as terminal:
                version = terminal("show version")
                if LEGACY_VERSION.search(version):
                    terminal("no page")
                    return read_ports(terminal, False)
            return SwitchSample([], "Unsupported or unidentified switch platform.")
    except ssh.SwitchError as error:
        return SwitchSample([], str(error))
    except socket.timeout:
        return SwitchSample([], "The switch timed out while returning counters.")
    except (OSError, ValueError):
        return SwitchSample([], "Could not open the device Vault link or read the SSH response.")
    finally:
        protected[:] = bytes(len(protected))


def html_table(headers, rows):
    def cells(tag, values):
        return "".join(f"<{tag}>{escape(str(value))}</{tag}>" for value in values)

    head = cells("th", headers)
    body = "".join(f"<tr>{cells('td', values)}</tr>" for values in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def formatted(value):
    return "—" if value is None or value == "" else f"{value:,.2f}" if isinstance(value, float) else value


def write_output(path, contents):
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, prefix=".brampton-", suffix=".tmp", encoding="utf-8", delete=False,
    ) as handle:
        staging = Path(handle.name)
        handle.write(contents)
    try:
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def counter_delta(current, previous):
    if not current or not previous:
        return None
    delta = int(current.replace(",", "")) - int(previous.replace(",", ""))
    return delta if delta >= 0 else None


def recommendation(port, previous_state, new_drops, new_crc):
    interface = f"show interface {port.number}"
    utilization = f"{interface} utilization" if "/" in port.number else "show interfaces port-utilization"
    if new_crc:
        yield (1, f"{new_crc:,} new RX CRC/FCS errors",
               "Compare far-end counters and inspect the link media or optics.", f"{interface} error-statistics")
    if port.state != "down" and re.match(r"10(?:\.0+)?\s*Mb/s$|10(?:FDx|HDx)$", port.speed, re.I):
        yield (2, f"{port.speed} negotiated link",
               "Verify the expected speed and check the cable, jack, and endpoint negotiation.",
               interface if "/" in port.number else utilization)
    if previous_state == "up" and port.state == "down":
        yield (2, "Previously up, now down",
               "Check if the endpoint was disconnected or powered off. Inspect both ends if the link should be up.", interface)
    if new_drops:
        yield (3, f"{new_drops:,} new TX drops",
               "Check egress queue drops, traffic mix, and the negotiated link speed.", f"{interface} queues")
    if port.peak >= 70:
        yield (4, f"{port.peak:.2f}% peak RX or TX",
               "Correlate with latency timestamps and check for sustained load or queue drops.", utilization)


def access_recommendation(warning):
    warning = warning.lower()
    if "vault" in warning or "sign-in rejected" in warning:
        return "Update the credential for this management IP in NEXORA Network Inventory."
    if "host key" in warning:
        return "Verify the switch fingerprint through a trusted source before retrying SSH."
    if "reach" in warning or "timed out" in warning:
        return "Check switch power, management routing, and TCP port 22 reachability from NEXORA."
    return "Verify the device platform, software version, and permission to run the report commands."


def configuration_status(current, previous):
    if current is None:
        return "Unavailable"
    if previous is None:
        return "Baseline captured"
    return "Changed" if current != previous else "Unchanged"


def create_report(started, finished, devices, results, previous=None, *, all_sites=False):
    previous = previous or {}
    title = "Switch port utilization across all sites" if all_sites else "Brampton switch port utilization"
    summary = []
    site_coverage = {}
    counts = 0
    ranked = []
    recommendations = []
    sections = []
    headers = ("Site", "Switch", "Management IP", "Port", "Description", "State", "Link speed",
               "Rate interval", "RX Mbps", "TX Mbps", "RX %", "TX %", "TX drops total",
               "RX CRC/FCS total", "New TX drops", "New RX CRC/FCS", "Configuration changed")
    for device, sample in zip(devices, results):
        ports, warning, config = sample.ports, sample.warning, sample.config
        ip = device["ip"]
        site = (device["site"] if "site" in device.keys() else "Brampton") or "Site unrecorded"
        name = device["name"] or "Hostname unrecorded"
        counts += len(ports)
        totals = site_coverage.setdefault(site, [0, 0, 0])
        totals[0] += 1
        totals[1] += not warning
        totals[2] += len(ports)
        baseline = previous.get(ip, {})
        prior_config = baseline.get("configuration", {})
        status = configuration_status(config.digest if config else None, prior_config.get("digest"))
        summary.append((site, name, ip, len(ports), warning or "Collected", status,
                        prior_config.get("at") or "—"))
        if warning:
            recommendations.append((5, site, name, ip, "—", warning, access_recommendation(warning), "—"))
        if status == "Changed":
            recommendations.append((4, site, name, ip, "—", "Running configuration changed",
                                    "Check the approved change record for this switch.", "—"))
        if not ports:
            continue
        prior_ports = baseline.get("ports", {})
        prior_time = baseline.get("at")
        interval = f"Previous counter sample {prior_time}." if prior_time else "No previous counter sample for this switch."
        rows = []
        for port in ports:
            counters = prior_ports.get(port.number, {})
            new_drops = counter_delta(port.tx_drops, counters.get("drops"))
            new_crc = counter_delta(port.crc_errors, counters.get("crc"))
            port_config = "Unavailable"
            if config and config.interfaces is not None:
                prior_interfaces = prior_config.get("interfaces")
                port_config = configuration_status(config.interfaces.get(port.number, ""),
                                                   prior_interfaces.get(port.number, "") if prior_interfaces is not None else None)
            elif config:
                port_config = "Switch-level only"
            rows.append((site, name, ip, port.number, *map(formatted, (
                port.description, port.state, port.speed, port.interval, port.rx_mbps,
                port.tx_mbps, port.rx_util, port.tx_util, port.tx_drops, port.crc_errors,
                new_drops, new_crc, port_config,
            ))))
            if port.peak > 0:
                ranked.append((port.peak, site, name, ip, port))
            for priority, evidence, action, command in recommendation(port, counters.get("state"), new_drops, new_crc):
                recommendations.append((priority, site, name, ip, port.number, evidence, action, command))
        sections.append(
            f"<section><h2>{escape(site)} · {escape(name)} · {escape(ip)}</h2><p>{escape(interval)}</p>"
            f"{html_table(headers, rows)}</section>"
        )
    top = [
        (site, name, ip, p.number, p.description, formatted(p.rx_util), formatted(p.tx_util),
         formatted(p.rx_mbps), formatted(p.tx_mbps))
        for _, site, name, ip, p in sorted(ranked, key=lambda row: row[0], reverse=True)[:15]
    ]
    covered = sum(not sample.warning for sample in results)
    advised = html_table(
        ("Site", "Switch", "Management IP", "Port", "Evidence", "Recommended check", "Read-only command"),
        [row[1:] for row in sorted(recommendations, key=lambda row: row[0])],
    ) if recommendations else "<p>No recommendation triggers fired in the samples available.</p>"
    site_summary = html_table(("Site", "Inventory switches", "Collected", "Port rows"),
                              [(site, *totals) for site, totals in site_coverage.items()]) if all_sites else ""
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title>
<style>
body {{font: 15px/1.5 system-ui,sans-serif; margin: 2rem; color: #14263a}}
h2 {{margin-top: 2rem}} section {{overflow-x:auto}}
table {{border-collapse:collapse; width:100%}}
td,th {{border:1px solid #d6dde4; padding:.28rem .55rem; text-align:left}}
th {{background:#e9eff5}} tbody tr:nth-child(even) {{background:#f7f9fb}}
@media print {{thead {{display:table-header-group}} tr {{break-inside:avoid}} body {{margin:0}}}}
</style>
<h1>{title}</h1>
<p>Collected {escape(started.isoformat(timespec="seconds"))} to {escape(finished.isoformat(timespec="seconds"))}.
{covered} of {len(devices)} switches returned utilization. {counts} physical port rows.</p>
<p>This hourly report is a snapshot of each switch’s reported interval. TX drops and RX CRC/FCS
totals are cumulative. New counts use the last successful counter sample for each switch.
A dash can mean an unavailable counter, a first sample, or a counter reset.</p>
<p>Configuration status compares each switch and its direct port settings with the last successful
configuration sample. Site-wide or shared switch settings are reflected in the switch status.</p>
<h2>Switch coverage</h2>
{site_summary}
{html_table(("Site", "Switch", "Management IP", "Port rows", "Result", "Configuration changed", "Previous configuration sample"), summary)}
<h2 id="recommendations">Recommendations</h2>
<p>Checks are based on reported symptoms. A 70% sample is a review threshold for this report.</p>
{advised}
<h2>Highest sampled utilization</h2>
{html_table(("Site", "Switch", "Management IP", "Port", "Description", "RX %", "TX %", "RX Mbps", "TX Mbps"), top)}
{''.join(sections)}
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check inventory and Vault readiness without SSH.")
    parser.add_argument("--all-sites", action="store_true", help="Include every switch in NEXORA Inventory.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "data" / "runs" / "brampton-hourly")
    args = parser.parse_args()
    if sys.platform != "win32" or not ssh.ssh_available():
        parser.exit(2, "Run under the Windows Vault user with requirements-ssh.txt installed.\n")
    devices = read_switches(None if args.all_sites else "Brampton")
    if not devices:
        parser.exit(2, "No switches match the selected scope in NEXORA Inventory.\n")
    local_keys = ssh.local_host_keys()
    if args.check:
        for device in devices:
            problems = []
            if not device["credential"]:
                problems.append("missing Vault link")
            else:
                from credential_prompt_windows import open_credentials

                protected = bytearray(device["credential"])
                try:
                    with open_credentials(protected):
                        pass
                except (OSError, ValueError):
                    problems.append("Vault link cannot be opened by this Windows user")
                finally:
                    protected[:] = bytes(len(protected))
            try:
                trusted_key(device, local_keys, verify_live=False)
            except ssh.SwitchError:
                problems.append("missing trusted SSH key")
            readiness = ", ".join(problems) or "Vault link and saved host key present"
            print(f"{device['ip']}  {device['name'] or 'Hostname unrecorded'}  {readiness}")
        return
    args.output_dir.mkdir(parents=True, exist_ok=True)
    rejection_path = args.output_dir / ".ssh-rejections.json"
    try:
        saved_rejections = json.loads(rejection_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved_rejections = {}
    baseline_path = args.output_dir / ".counter-baseline.json"
    try:
        previous = json.loads(baseline_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        previous = {}
    started = datetime.now().astimezone()
    with ThreadPoolExecutor(max_workers=8 if args.all_sites else 4) as pool:
        results = list(pool.map(lambda device: collect(device, local_keys, saved_rejections), devices))
    finished = datetime.now().astimezone()
    report = create_report(started, finished, devices, results, previous, all_sites=args.all_sites)
    output = args.output_dir / f"brampton-utilization-{started:%Y%m%d-%H%M%S-%f}.html"
    write_output(output, report)
    inventory_ips = {device["ip"] for device in devices}
    next_baseline = {ip: baseline for ip, baseline in previous.items() if not args.all_sites or ip in inventory_ips}
    for device, sample in zip(devices, results):
        ports = sample.ports
        entry = next_baseline.get(device["ip"], {}).copy()
        if any(port.tx_drops or port.crc_errors for port in ports):
            entry.update({
                "at": finished.isoformat(timespec="seconds"),
                "ports": {port.number: {"state": port.state, "drops": port.tx_drops, "crc": port.crc_errors} for port in ports},
            })
        if sample.config:
            entry["configuration"] = {"at": finished.isoformat(timespec="seconds"),
                                      "digest": sample.config.digest, "interfaces": sample.config.interfaces}
        if entry:
            next_baseline[device["ip"]] = entry
    if next_baseline != previous:
        write_output(baseline_path, json.dumps(next_baseline))
    active_rejections = {ip: fingerprint for ip, fingerprint in saved_rejections.items()
                         if not args.all_sites and ip not in inventory_ips}
    for device, sample in zip(devices, results):
        if not device["credential"]:
            continue
        fingerprint = sha256(device["credential"]).hexdigest()
        if sample.warning == AUTH_REJECTED or saved_rejections.get(device["ip"]) == fingerprint:
            active_rejections[device["ip"]] = fingerprint
    if active_rejections != saved_rejections:
        write_output(rejection_path, json.dumps(active_rejections))
    print(output)
    if all(sample.warning for sample in results):
        parser.exit(1, "No switch returned utilization. See the report for per-switch status.\n")


if __name__ == "__main__":
    main()
