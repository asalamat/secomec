# Hermes assets for SOCOMEC

This folder contains the project-specific Helpdesk skill required for switch SSH tasks. It is source material; Hermes profiles, sessions, databases, Vault data, memories, logs, and runtime files remain local and must not be copied into Git.

## Install the Helpdesk skill on Windows

From PowerShell at the repository root:

```powershell
$source = Join-Path $PWD 'hermes\profiles\helpdesk\skills\devops\hpe-switch-ssh'
$target = Join-Path $env:LOCALAPPDATA 'hermes\profiles\helpdesk\skills\devops\hpe-switch-ssh'
New-Item -ItemType Directory -Force -Path $target | Out-Null
Copy-Item -LiteralPath (Join-Path $source 'SKILL.md') -Destination (Join-Path $target 'SKILL.md') -Force
```

Restart or refresh the Hermes Helpdesk profile so it discovers the skill. Install Hermes itself separately using the organization's approved package and configuration. Do not restore a Hermes database or Vault directory from a source repository.

## Windows gateway identity fix for source-based Hermes installs

Some Windows environments resolve a Unix `whoami.exe` from `PATH` before Windows' account-query utility. The gateway then rejects its own scheduled task identity check. The patch in `patches/windows-whoami-system-path.patch` pins that check to `%SystemRoot%\System32\whoami.exe` and adds a regression test. From a Hermes source checkout, apply it with:

```powershell
git apply C:\path\to\nexora\hermes\patches\windows-whoami-system-path.patch
```

The Microsoft Store desktop package is installed under the protected `WindowsApps` directory; do not edit its files in place. Use an updated signed package that includes the fix, or a source-based Hermes install where the patch can be applied and tested.
