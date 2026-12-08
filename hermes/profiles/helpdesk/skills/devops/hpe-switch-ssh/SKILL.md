---
name: hpe-switch-ssh
description: "Use the SOCOMEC Vault-approved SSH workflow for HPE/Aruba AOS-CX switches."
---

# HPE / Aruba AOS-CX SSH

Use this workflow for an authorized switch task when SOCOMEC has attached the device's Vault credential. For change work, execute only the approved change plan and scope. Do not open a direct SSH session as a substitute for the application change workflow.

## Before connecting

1. Confirm the mission or change identifies the target IP and requested read or change operation.
2. Confirm an available Vault credential is linked to that exact inventory device and IP. If missing or unavailable, stop and ask the operator to attach or repair it.
3. Confirm the device host key is trusted in the local OpenSSH `known_hosts` file. Never disable host-key checking or accept an unknown key without operator verification.
4. For configuration changes, confirm the request is approved and run only the approved commands. Rollback needs its own approval.

## Password SSH helper

Prefer SOCOMEC's integrated Vault SSH connector. When an approved local helper handoff is needed, run `tools/nexora_ssh.sh` from Git Bash. It reads the password from standard input, creates short-lived protected askpass files, requires a trusted host key, and deletes its temporary files when SSH exits.

```bash
printf '%s\n' "$VAULT_PASSWORD" | bash tools/nexora_ssh.sh <host> <user> "show version"
```

The helper expects the password from a protected Vault handoff. Never type the password in a command, pass it as an argument, save it in a file yourself, or include it in agent notes, mission text, logs, or shell history. Do not use `StrictHostKeyChecking=no`. Use only read-only `show` commands unless an approved change explicitly authorizes a configuration command.

## AOS-CX commands

| Command | Use |
|---|---|
| `show version` | Firmware and release |
| `show system` | Hostname and product details |
| `show interface brief` | Port state, VLAN, link and description |
| `show vlan` | VLAN IDs and names |
| `show running-config` | Running configuration; handle as sensitive evidence |
| `show lldp neighbors` | Connected neighbor information |
| `show environment` | Power, fans and temperature |

AOS-CX is a network operating system, not a Linux shell. Commands such as `whoami`, `uname`, `cat`, and `ls` are not AOS-CX commands. `display` is generally associated with other HPE operating systems.
