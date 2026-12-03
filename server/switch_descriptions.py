"""Apply the explicitly reviewed five-port description change on the AOS-CX pilot switch."""

import re
import subprocess
from pathlib import Path

import switch_evidence


PORTS = {f"1/1/{number}": f"users{number - 32}" for number in range(33, 38)}
ORIGINAL_DESCRIPTION = "TMP-DELL"
EXECUTION_USER = "socomec-descriptions"
PILOT_OBJECTIVE = (
    "Set the descriptions on ports 1/1/33 through 1/1/37 to users1 through users5, respectively. "
    "Verify each port is already an access port on VLAN 1. Change only missing or incorrect descriptions. "
    "Skip and report any port whose VLAN or mode differs."
)
COMMAND_FAILURE = re.compile(r"invalid input|permission denied|not authorized|authorization failed|incomplete command|ambiguous command", re.I)


def matches(target, objective):
    return (switch_evidence.applies(target) and isinstance(objective, str)
            and objective.split("\n\n", 1)[0].strip() == PILOT_OBJECTIVE)


def execution_args():
    key = switch_evidence.setting("SOCOMEC_SWITCH_DESCRIPTION_KEY")
    if not key or not Path(key).is_absolute() or not Path(key).is_file():
        raise switch_evidence.CollectionError("Configure the dedicated port-description SSH identity before running this change.")
    evidence_key = switch_evidence.setting("SOCOMEC_SWITCH_READONLY_KEY")
    if evidence_key and Path(key).resolve() == Path(evidence_key).resolve():
        raise switch_evidence.CollectionError("The description writer needs its own SSH key.")
    return switch_evidence.ssh_args(EXECUTION_USER, key, tty=True)


def read_ports():
    command, headings = switch_evidence.CHECKS[1]
    table = switch_evidence.read_table(switch_evidence.evidence_ssh_args(), command, headings).splitlines()
    header = re.search(r"\bDesc(?:ription)?\b", table[0].expandtabs())
    if not header:
        raise switch_evidence.CollectionError("The switch did not report an interface description column.")
    ports = {}
    for line in table[1:]:
        columns = line.split()
        if len(columns) >= 6 and columns[0] in PORTS and columns[4] in ("yes", "no"):
            ports[columns[0]] = (columns[1], columns[2], columns[4], line.expandtabs()[header.start():].strip())
    if ports.keys() != PORTS.keys():
        raise switch_evidence.CollectionError("The switch did not report all five approved ports.")
    return ports


def apply_descriptions(args, baseline):
    skipped = []
    for port, desired in PORTS.items():
        vlan, mode, enabled, description = baseline[port]
        if (vlan, mode) != ("1", "access") or description not in (ORIGINAL_DESCRIPTION, desired, "", "--"):
            skipped.append(port)
            continue
        if description == desired:
            continue
        if read_ports()[port] != (vlan, mode, enabled, description):
            skipped.append(port)
            continue
        # Each session handles one fixed interface. A failed selection cannot leave another interface selected.
        commands = f"configure terminal\ninterface {port}\ndescription {desired}\nend\nexit\n"
        try:
            result = subprocess.run(args, input=commands.encode("ascii"), capture_output=True, timeout=18, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise switch_evidence.CollectionError(f"The write on {port} could not be confirmed. Check the live descriptions before retrying.") from exc
        if result.returncode or COMMAND_FAILURE.search((result.stdout + result.stderr).decode("utf-8", "replace")):
            raise switch_evidence.CollectionError(f"The switch did not accept the description operation on {port}.")
    after = read_ports()
    unverified = [port for port, desired in PORTS.items() if after[port] != ("1", "access", baseline[port][2], desired)]
    return list(dict.fromkeys([*skipped, *unverified]))
