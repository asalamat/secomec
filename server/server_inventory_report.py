"""Collect fixed Windows and Linux inventory data over the approved SSH session."""

import base64
import re

import switch_descriptions as ssh


LINUX_SECTIONS = (
    ("System", "hostname; uname -srmo; cat /etc/os-release; uptime"),
    ("Hardware identity", "printf 'Hostname: '; hostname; "
     "printf 'Manufacturer: '; tr -d '\\n' 2>/dev/null < /sys/class/dmi/id/sys_vendor; printf '\\n'; "
     "printf 'Model: '; tr -d '\\n' 2>/dev/null < /sys/class/dmi/id/product_name; printf '\\n'"),
    ("Processor", "lscpu"),
    ("Memory", "free -h"),
    ("File systems", "df -hP -l -x tmpfs -x devtmpfs"),
    ("Network interfaces", "ip -brief address"),
    ("Default routes", "ip route show default; ip -6 route show default"),
    ("Services", "systemctl list-units --type=service --all --no-pager --no-legend --plain"),
    ("Failed units", "systemctl --failed --no-pager --no-legend --plain"),
)

WINDOWS_SECTIONS = (
    ("System", "Get-CimInstance Win32_ComputerSystem | Select-Object Name, Manufacturer, Model, SystemType"),
    ("Operating system and memory", "Get-CimInstance Win32_OperatingSystem | Select-Object Caption, Version, BuildNumber, OSArchitecture, LastBootUpTime, TotalVisibleMemorySize, FreePhysicalMemory"),
    ("Processor", "Get-CimInstance Win32_Processor | Select-Object Name, NumberOfCores, NumberOfLogicalProcessors, MaxClockSpeed"),
    ("File systems", "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | Select-Object DeviceID, FileSystem, Size, FreeSpace"),
    ("Network interfaces", "Get-NetIPAddress | Select-Object InterfaceAlias, IPAddress, PrefixLength, AddressFamily"),
    ("Default routes", "Get-NetRoute | Where-Object DestinationPrefix -in @('0.0.0.0/0', '::/0') | Select-Object InterfaceAlias, DestinationPrefix, NextHop, RouteMetric"),
    ("Services", "Get-CimInstance Win32_Service | Select-Object Name, State, StartMode"),
    ("Installed hotfixes", "Get-HotFix | Select-Object HotFixID, InstalledOn, Description"),
)

WINDOWS_MARKER = "@@SOCOMEC-INVENTORY-"
WINDOWS_SECTION = re.compile(rf"^{WINDOWS_MARKER}(\d+)@@[ \t]*$", re.MULTILINE)
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
SECTION_LIMIT = 24_000
EMPTY_IDENTITY = {"unknown", "none", "not specified", "n/a", "default string",
                  "to be filled by o.e.m.", "system manufacturer", "system product name"}


def read_identity(text, labels):
    """Read only the named identity fields from a CLI label/value table."""
    result = {}
    for line in text.splitlines():
        label, separator, value = line.partition(":")
        field = labels.get(label.strip().lower())
        if not (separator and field):
            continue
        value = " ".join(value.split())
        if value and value.lower() not in EMPTY_IDENTITY and not CONTROL_CHARS.search(value):
            result[field] = value[:120]
    return result


def _section(title, output):
    value = CONTROL_CHARS.sub("", output).strip()
    if len(value) > SECTION_LIMIT:
        value = value[:SECTION_LIMIT] + "\n[Output truncated]"
    return {"title": title, "text": value or "No entries returned."}


def _windows_command():
    lines = ["[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
             "$ErrorActionPreference = 'Stop'", "$ProgressPreference = 'SilentlyContinue'"]
    for index, (_, command) in enumerate(WINDOWS_SECTIONS):
        lines.append(f"'{WINDOWS_MARKER}{index}@@'")
        formatter = "Format-List" if index < 2 else "Format-Table -AutoSize"
        lines.append(f"try {{ {command} | {formatter} | Out-String -Width 200 }} "
                     "catch { 'Unavailable for this server or SSH account.' }")
    encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
    return f"powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand {encoded}"


def windows_report(client):
    output = ssh.command_output(client, _windows_command()).replace("\r\n", "\n")
    segments = WINDOWS_SECTION.split(output)
    if segments[1::2] != [str(i) for i in range(len(WINDOWS_SECTIONS))]:
        raise ssh.SwitchError("The SSH endpoint did not return a Windows PowerShell inventory report.")
    sections = [_section(title, text) for (title, _), text in zip(WINDOWS_SECTIONS, segments[2::2])]
    identity = read_identity(sections[0]["text"], {"name": "hostname", "manufacturer": "vendor", "model": "model"})
    return {"platform": "Windows", "sections": sections, **identity}


def linux_report(client):
    if ssh.command_output(client, "uname -s").strip() != "Linux":
        raise ssh.SwitchError("The SSH endpoint did not identify itself as Linux. Check the report type.")
    sections = []
    for title, command in LINUX_SECTIONS:
        try:
            output = ssh.command_output(client, command)
        except ssh.SwitchError:
            output = "Unavailable for this server or SSH account."
        sections.append(_section(title, output))
    identity = read_identity(sections[1]["text"], {"hostname": "hostname", "manufacturer": "vendor", "model": "model"})
    return {"platform": "Linux", "sections": sections, **identity}
