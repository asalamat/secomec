# SOCOMEC

SOCOMEC is a local mission, inventory, Vault, and change-control dashboard. The Python API serves the dashboard on `127.0.0.1:8800`; it is intentionally bound to loopback.

## Requirements

- Windows 10/11 or Linux, Python 3.11 or newer, and Git.
- Install the optional SSH dependency for device inventory and report workflows: `python -m pip install -r requirements-ssh.txt`.
- For Helpdesk switch work, install Hermes separately and add the project skill documented in [Hermes setup](hermes/README.md).
- Configure local Vault credentials and trusted SSH host keys through SOCOMEC. These are machine-specific runtime data and must not be copied from another installation.

## Start on Windows

From PowerShell in the repository root:

```powershell
python -m pip install -r requirements-ssh.txt
python server\server.py 8800
```

Open `http://127.0.0.1:8800`. Keep the server process running while using the dashboard. `Ctrl+C` stops it. Do not expose the listener to a public or untrusted network.

## Start on Linux

From the repository root, install Python and the optional SSH dependency, then run:

```bash
python3 -m pip install -r requirements-ssh.txt
python3 server/server.py 8800
```

Open `http://127.0.0.1:8800`. The included `restart.sh` is for an existing Linux user systemd installation; it is not a Windows service manager.

## Device access and change safety

- Add devices in Inventory and verify their SSH host keys before reading them.
- Link the intended Vault credential to the exact inventory device and IP before starting an SSH mission or report.
- Read-only reports use the Inventory SSH connector and save the collected evidence in SOCOMEC's local data store.
- Device changes must be proposed, reviewed, and approved in the Change workflow. SOCOMEC rechecks the approved baseline before sending commands. A rollback requires separate approval.
- The optional `tools/nexora_ssh.sh` helper is for authorized Git Bash sessions. It accepts the credential through standard input and requires a trusted `known_hosts` entry; see the project skill under `hermes/`.

## Vault access decisions

Set `NEXORA_OPERATOR_TOKEN` in the SOCOMEC server's launch environment to a separate, randomly generated secret of at least 24 characters. Give it only to operators who decide Vault requests. Use a masked prompt or a secret manager to populate the environment. The server removes this value from its environment before starting workers. In Vault, enter this token when approving or declining a request. The ordinary dashboard token and agent client tokens do not grant this permission.

For the default local Windows installation on port 8800, run `.\tools\start_nexora_with_operator_token.ps1` from the Nexora workspace and enter the token at the masked prompt. The launcher sets it for this server run.

Existing Vault request links retain their IDs. Previously approved requests return to **Awaiting approval** so an operator can confirm them through the new flow. Previously declined requests retain their decision.

## Hourly switch reports

Run `python tools/brampton_port_utilization.py --all-sites --check` to check inventory readiness without opening SSH sessions. Run the same command without `--check` to generate a report for all sites. Reports and the history used to compare switch counters and configurations are saved under `data/runs/brampton-hourly`.

The installed Network Ops Hermes job runs `nexora-brampton-hourly.py` in script-only mode at the top of each hour. Its local wrapper forwards `--all-sites` to the collector and runs under the Windows account that owns the saved Vault links. Keep the wrapper script name when editing the job so its reports remain linked in NEXORA job history.

## Local directory inventory

For the Ask Sean directory connector, create `server/soc_grp_directory.local.json` using a JSON array of `["controller-dns-label", "IPv4 address"]` entries from the approved controller inventory. The installer copies that configuration next to the deployed connector.

## Tests

Run the focused port-change tests from the repository root:

```powershell
python -m unittest discover -s tests -p "test_switch_port_configuration.py"
```

## Rebuild and restore

1. Clone this repository on the target machine.
2. Install Python and the optional dependencies above.
3. Install Hermes separately if Helpdesk agents are required, then copy the project skill using [Hermes setup](hermes/README.md).
4. Start SOCOMEC with the command for the operating system.
5. Recreate Vault entries, SSH host-key trust, agent connections, and device inventory through their supported interfaces. These are intentionally not part of Git.

Runtime databases, credentials, reports, user sessions, logs, and Hermes state are local installation data. Keep them out of commits and backups intended for source distribution.
