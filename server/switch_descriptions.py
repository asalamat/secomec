"""Apply the explicitly reviewed five-port description change on the AOS-CX pilot switch."""

import base64
import hashlib
import re
import socket
import time
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path

import company


SWITCH = "10.17.102.192"
PORTS = {f"1/1/{number}": f"users{number - 32}" for number in range(33, 38)}
ORIGINAL_DESCRIPTION = "TMP-DELL"
PILOT_OBJECTIVE = (
    "Set the descriptions on ports 1/1/33 through 1/1/37 to users1 through users5, respectively. "
    "Verify each port is already an access port on VLAN 1. Change only missing or incorrect descriptions. "
    "Skip and report any port whose VLAN or mode differs."
)
COMMAND_FAILURE = re.compile(r"invalid input|permission denied|not authorized|authorization failed|incomplete command|ambiguous command", re.I)
PORT_HEADER = re.compile(r"^\s*(?:Port|Interface)\s+.*\b(?:Status|Link)\b", re.I)
ANSI_ESCAPE = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
CLI_PROMPT = re.compile(rb"(?:^|[\r\n])[^\r\n]{1,160}[>#]\s*$")
LEGACY_HP_WELCOME = re.compile(rb"(?:^|[\r\n])[ \t]*Press any key to continue[ .!\t\r\n]*$", re.I)


class SwitchError(RuntimeError):
    pass


class _HandshakeOnly:
    def authenticate(self, transport):
        """Leave the verified transport unauthenticated."""


def is_pilot_switch(target):
    return company.current_slug() == company.MAIN and target.strip() == SWITCH


def matches(target, objective):
    return (is_pilot_switch(target) and isinstance(objective, str)
            and objective.split("\n\n", 1)[0].strip() == PILOT_OBJECTIVE)



def ssh_available():
    return find_spec("paramiko") is not None


def local_host_keys():
    if not ssh_available():
        return None
    import paramiko

    try:
        return paramiko.HostKeys(str(Path.home() / ".ssh" / "known_hosts"))
    except (ValueError, OSError, paramiko.SSHException):
        return None


def has_local_host_key(target):
    keys = local_host_keys()
    return keys is not None and bool(keys.lookup(target))


def key_fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _legacy_transport_factory(paramiko):
    """Build a Paramiko transport that offers the narrow SHA-1 legacy fallback."""
    def factory(sock, **kwargs):
        transport = paramiko.Transport(sock, **kwargs)
        options = transport.get_security_options()
        try:
            kex = tuple(options.kex)
            key_types = tuple(options.key_types)
            options.kex = kex if "diffie-hellman-group14-sha1" in kex else kex + ("diffie-hellman-group14-sha1",)
            options.key_types = key_types if "ssh-rsa" in key_types else key_types + ("ssh-rsa",)
        except (TypeError, ValueError) as exc:
            transport.close()
            raise SwitchError("Legacy SSH requires Paramiko 4.x. Install the SSH dependency from requirements-ssh.txt and restart SOCOMEC.") from exc
        return transport
    return factory


def inspect_host_key(target, *, legacy_ssh=False):
    """Read the presented public key, with no credentials and no trust decision."""
    import paramiko

    try:
        with socket.create_connection((target, 22), timeout=8) as peer:
            transport_factory = _legacy_transport_factory(paramiko) if legacy_ssh else paramiko.Transport
            with transport_factory(peer) as transport:
                transport.start_client(timeout=8)
                return transport.get_remote_server_key()
    except paramiko.ssh_exception.IncompatiblePeer as exc:
        raise SwitchError("SSH compatibility check failed. The device offers no compatible SSH algorithms.") from exc
    except (OSError, paramiko.SSHException) as exc:
        raise SwitchError("SOCOMEC could not read the device host key over SSH on TCP port 22.") from exc


@contextmanager
def connect(username, password, *, target=SWITCH, handshake_only=False, host_key=None, legacy_ssh=False):
    try:
        import paramiko
    except ImportError as exc:
        raise SwitchError("Install the Vault SSH dependency from requirements-ssh.txt.") from exc
    with paramiko.SSHClient() as client:
        if host_key is not None:
            key_type, key_bytes = host_key
            try:
                key = paramiko.PKey.from_type_string(key_type, key_bytes)
            except (ValueError, paramiko.SSHException) as exc:
                raise SwitchError("The saved host key could not be read. Verify the SSH identity in Inventory.") from exc
            client.get_host_keys().add(target, key.get_name(), key)
        else:
            try:
                client.load_host_keys(str(Path.home() / ".ssh" / "known_hosts"))
            except (OSError, paramiko.SSHException) as exc:
                raise SwitchError("Verify the SSH host key in Inventory first.") from exc
        if client.get_host_keys().lookup(target) is None:
            raise SwitchError("Verify the SSH host key in Inventory first.")
        try:
            client.connect(target, username=username, password=password, allow_agent=False, look_for_keys=False,
                           timeout=8, banner_timeout=8, auth_timeout=8,
                           auth_strategy=_HandshakeOnly() if handshake_only else None,
                           transport_factory=_legacy_transport_factory(paramiko) if legacy_ssh else None)
        except paramiko.BadHostKeyException as exc:
            raise SwitchError("The switch SSH host key did not match the trusted key.") from exc
        except paramiko.AuthenticationException as exc:
            raise SwitchError("The switch rejected the attached Vault credential.") from exc
        except paramiko.ssh_exception.IncompatiblePeer as exc:
            if "no acceptable kex algorithm" in str(exc).lower():
                raise SwitchError("The device offers no SSH key-exchange algorithm allowed by SOCOMEC.") from exc
            raise SwitchError("SSH stopped before sign-in because the switch and SOCOMEC have incompatible SSH algorithms.") from exc
        except OSError as exc:
            raise SwitchError("SOCOMEC could not reach the switch SSH service on TCP port 22.") from exc
        except paramiko.SSHException as exc:
            raise SwitchError("SSH session setup failed before the device commands could run.") from exc
        try:
            yield client
        except (paramiko.SSHException, OSError) as exc:
            raise SwitchError("SSH sign-in succeeded, but the switch could not complete an approved command session.") from exc


def verify_handshake(target, *, host_key=None, legacy_ssh=False):
    """Verify transport compatibility and the pinned host key without credentials."""
    with connect(None, None, target=target, handshake_only=True, host_key=host_key, legacy_ssh=legacy_ssh):
        pass


def command_output(client, command, *, shell=False, max_bytes=100_000, legacy_hp_welcome=False):
    with client.get_transport().open_session(timeout=8) as channel:
        channel.settimeout(8)
        channel.set_combine_stderr(True)
        if shell:
            channel.get_pty(term="vt100", width=512, height=128)
            channel.invoke_shell()
            deadline = time.monotonic() + 18
            output = bytearray(_read_cli_prompt(channel, max_bytes=max_bytes, deadline=deadline,
                                                legacy_hp_welcome=legacy_hp_welcome))
            for line in command.splitlines():
                channel.sendall(line.encode("ascii") + b"\n")
                output.extend(_read_cli_prompt(channel, max_bytes=max_bytes - len(output), deadline=deadline))
                if len(output) > max_bytes:
                    raise SwitchError("The switch response exceeded the allowed size.")
            return output.decode("utf-8", "replace")
        else:
            channel.exec_command(command)
            channel.shutdown_write()
        output = bytearray()
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            if channel.recv_ready():
                chunk = channel.recv(16_384)
                output.extend(chunk)
                if len(output) > max_bytes:
                    raise SwitchError("The switch response exceeded the allowed size.")
            elif channel.exit_status_ready():
                if channel.recv_exit_status() not in (0, -1):
                    raise SwitchError("The switch reported an error for the approved command.")
                return output.decode("utf-8", "replace")
            else:
                time.sleep(0.03)
        raise SwitchError("The switch did not finish the approved command in time.")


def _has_cli_prompt(output):
    clean = ANSI_ESCAPE.sub(b"", output)
    clean = re.sub(rb"[\x00-\x08\x0b-\x1f\x7f]", b"", clean)
    return bool(CLI_PROMPT.search(clean))


def _read_cli_prompt(channel, *, max_bytes, deadline=None, legacy_hp_welcome=False):
    """Read through the CLI prompt before sending or verifying commands."""
    output = bytearray()
    deadline = deadline or time.monotonic() + 18
    while time.monotonic() < deadline:
        if channel.recv_ready():
            chunk = channel.recv(16_384)
            output.extend(chunk)
            if len(output) > max_bytes:
                raise SwitchError("The switch response exceeded the allowed size.")
            if _has_cli_prompt(output):
                return bytes(output)
            if legacy_hp_welcome and LEGACY_HP_WELCOME.search(ANSI_ESCAPE.sub(b"", output)):
                channel.sendall(b"\n")
                legacy_hp_welcome = False
        elif channel.exit_status_ready():
            if channel.recv_exit_status() not in (0, -1):
                raise SwitchError("The switch reported an error before returning its CLI prompt.")
            raise SwitchError("The switch closed the command session before returning its CLI prompt.")
        else:
            time.sleep(0.03)
    raise SwitchError("The switch did not return its CLI prompt in time.")


@contextmanager
def legacy_hp_cli(client):
    """Keep the Legacy HP report commands in one terminal session."""
    with client.get_transport().open_session(timeout=8) as channel:
        channel.settimeout(8)
        channel.set_combine_stderr(True)
        channel.get_pty(term="vt100", width=160, height=48)
        channel.invoke_shell()
        _read_cli_prompt(channel, max_bytes=32_000, legacy_hp_welcome=True)

        def read(command, *, max_bytes=100_000):
            channel.sendall(command.encode("ascii") + b"\r")
            return _read_cli_prompt(channel, max_bytes=max_bytes).decode("utf-8", "replace")

        yield read


def save_running_config(client):
    output = command_output(client, "write memory", shell=True)
    if COMMAND_FAILURE.search(output):
        raise SwitchError("The switch did not save the running configuration to startup configuration.")
    return output


def read_ports(client):
    lines = command_output(client, "show interface brief").splitlines()
    index = next((index for index, line in enumerate(lines) if PORT_HEADER.match(line)), None)
    if index is None:
        raise SwitchError("The switch did not return the expected port status table.")
    header = re.search(r"\bDesc(?:ription)?\b", lines[index].expandtabs())
    if not header:
        raise SwitchError("The switch did not report an interface description column.")
    ports = {}
    for line in lines[index + 1:]:
        columns = line.split()
        if len(columns) >= 6 and columns[0] in PORTS and columns[4] in ("yes", "no"):
            ports[columns[0]] = (columns[1], columns[2], columns[4], line.expandtabs()[header.start():].strip())
    if ports.keys() != PORTS.keys():
        raise SwitchError("The switch did not report all five approved ports.")
    return ports


def apply_descriptions(client, baseline):
    skipped = []
    for port, desired in PORTS.items():
        vlan, mode, enabled, description = baseline[port]
        if (vlan, mode) != ("1", "access") or description not in (ORIGINAL_DESCRIPTION, desired, "", "--"):
            skipped.append(port)
            continue
        if description == desired:
            continue
        if read_ports(client)[port] != (vlan, mode, enabled, description):
            skipped.append(port)
            continue
        # A new shell for each fixed interface prevents a failed selection from affecting a preceding interface.
        commands = f"configure terminal\ninterface {port}\ndescription {desired}\nend\n"
        try:
            output = command_output(client, commands, shell=True)
        except SwitchError as exc:
            raise SwitchError(f"The write on {port} could not be confirmed. Check the live descriptions before retrying.") from exc
        if COMMAND_FAILURE.search(output):
            raise SwitchError(f"The switch did not accept the description operation on {port}.")
    after = read_ports(client)
    unverified = [port for port, desired in PORTS.items() if after[port] != ("1", "access", baseline[port][2], desired)]
    return list(dict.fromkeys([*skipped, *unverified]))


def read_port_configuration(client):
    """Collect AOS-CX switch and interface state for the reviewed port editor."""
    version = command_output(client, "show version")
    if not re.search(r"^\s*(?:AOS-CX|ArubaOS-CX)\s*$", version, re.MULTILINE | re.I):
        raise SwitchError("This port editor supports Aruba AOS-CX.")
    system = command_output(client, "show system")
    header = re.search(r"^\s*Hostname\s*:\s*(\S+)", system, re.M | re.I)
    product = re.search(r"^\s*Product Name\s*:\s*(.+)", system, re.M | re.I)
    version_number = re.search(r"^Version\s*:\s*(\S+)", version, re.M | re.I)
    interfaces = command_output(client, "show interface brief")
    header_row = next((i for i, line in enumerate(interfaces.splitlines())
                       if PORT_HEADER.match(line)), None)
    if header_row is None:
        raise SwitchError("The switch did not return its interface brief.")
    lines = interfaces.splitlines()
    port_rows = {}
    for line in lines[header_row + 1:]:
        columns = line.split()
        if len(columns) >= 5 and re.fullmatch(r"\d+/\d+/\d+(?::\d+)?", columns[0]):
            port_rows[columns[0]] = {"vlan": columns[1], "mode": columns[2],
                                     "enabled": columns[4] if columns[4] in ("yes", "no") else "yes",
                                     "link": next((item for item in columns if item.lower() in ("up", "down")), "unknown")}
    vlans = []
    vlan_row = re.compile(r"^\s*(\d+)\s+(\S+)\s+(up|down)(?:\s+\S+\s+\S+(?:\s+(.*))?)?\s*$", re.I)
    for line in command_output(client, "show vlan").splitlines():
        match = vlan_row.match(line)
        if match:
            vlans.append({"id": match[1], "name": match[2], "status": match[3], "interfaces": match[4] or ""})
    running = command_output(client, "show running-config", max_bytes=2_000_000)
    configs = {}
    current_port, current_lines = None, []

    def save_config():
        if current_port:
            configs[current_port] = "\n".join(current_lines)

    for line in running.splitlines():
        interface = re.match(r"^\s*interface\s+(\d+/\d+/\d+(?::\d+)?)\s*$", line, re.I)
        if interface:
            save_config()
            current_port, current_lines = interface[1], [line]
        elif re.match(r"^\s*interface\s+", line, re.I):
            save_config()
            current_port, current_lines = None, []
        elif current_port:
            current_lines.append(line)
    save_config()
    for port, state in port_rows.items():
        config = configs.get(port, "")
        description = re.search(r"^\s*description\s+(.+)$", config, re.M | re.I)
        access = re.search(r"^\s*vlan access\s+(\d+)$", config, re.M | re.I)
        if access:
            state["vlan"] = access[1]
            state["mode"] = "access"
        state["description"] = description[1].strip().strip('"') if description else ""
        state["configuration_digest"] = hashlib.sha256(config.encode("utf-8")).hexdigest()
    return {"platform": "Aruba AOS-CX", "version": version_number[1] if version_number else "Unknown",
            "hostname": header[1] if header else "", "model": product[1].strip() if product else "",
            "ports": port_rows, "vlans": vlans}


def apply_port_configuration(client, change, baseline):
    port = change["port"]
    before = baseline["ports"].get(port)
    if not before:
        raise SwitchError("The selected interface is not present on the switch.")
    desired_vlan = change["vlan"]
    if desired_vlan and not any(vlan["id"] == desired_vlan for vlan in baseline["vlans"]):
        raise SwitchError("The selected VLAN is no longer present on the switch.")
    if read_port_configuration(client)["ports"].get(port) != before:
        raise SwitchError("The selected port changed since approval. Refresh and review a new change.")
    commands = [f"configure terminal", f"interface {port}"]
    if desired_vlan:
        commands.append(f"vlan access {desired_vlan}")
    commands.append("no shutdown" if change["enabled"] else "shutdown")
    commands.extend((f"description {change['description']}" if change["description"] else "no description", "end"))
    output = command_output(client, "\n".join(commands) + "\n", shell=True)
    if COMMAND_FAILURE.search(output):
        raise SwitchError("The switch rejected the approved port configuration.")
    after = read_port_configuration(client)["ports"].get(port)
    if (not after or after["enabled"] != ("yes" if change["enabled"] else "no")
            or (desired_vlan and after["vlan"] != desired_vlan)
            or after["description"] != change["description"]):
        raise SwitchError("The port configuration write could not be verified. Review the live port before retrying.")
    if change.get("save_startup", True):
        try:
            save_running_config(client)
        except SwitchError as exc:
            raise SwitchError("The running configuration changed and verified, but the startup configuration could not be saved. Request an approved rollback if needed.") from exc
    return before, after
