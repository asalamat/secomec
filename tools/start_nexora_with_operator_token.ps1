# Run under the Windows account that normally hosts the local Nexora server.
param([switch]$Check)

$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$python = (Get-Command python -CommandType Application -TotalCount 1).Source
$baseUrl = 'http://127.0.0.1:8800'
$serverScript = Join-Path $workspace 'server\server.py'
$logFolder = Join-Path $workspace 'data\runs'

function Get-NexoraServerId {
    $listener = @(netstat -ano -p tcp | Select-String '^\s*TCP\s+127\.0\.0\.1:8800\s+\S+\s+LISTENING\s+(\d+)\s*$')
    if ($listener.Count -gt 1) { throw 'More than one listener was found on the Nexora port.' }
    if ($listener.Count -eq 1) {
        $serverId = [int]$listener[0].Matches[0].Groups[1].Value
        $running = Get-Process -Id $serverId
        if ($running.Path -ne $python) {
            throw 'The process on port 8800 does not match this Nexora launcher. Use the normal server launcher with the operator token.'
        }
        $health = Invoke-RestMethod "$baseUrl/api/ping" -TimeoutSec 4
        $missions = Invoke-RestMethod "$baseUrl/api/missions" -TimeoutSec 4
        $reports = Invoke-RestMethod "$baseUrl/api/switches/report-batch" -TimeoutSec 4
        if (!$health.ok -or ($missions.missions | Where-Object { $_.status -in 'running', 'planning' }) -or $reports.batch.active) {
            throw 'Wait until Nexora is healthy and active missions and report batches have finished.'
        }
        return $serverId
    }
}

$serverId = Get-NexoraServerId
if ($Check) {
    Write-Output 'Nexora Vault setup checks passed.'
    return
}
if ($Host.Name -eq 'ConsoleHost') {
    $Host.UI.RawUI.WindowTitle = 'Nexora Vault operator setup'
}
Write-Host 'Enter a separate Vault operator token saved in your password manager.'
Write-Host 'Use the same token in the browser when approving a Vault request.'

do {
    $secret = Read-Host 'Vault operator token (24 to 1024 characters)' -AsSecureString
    $valid = $secret.Length -ge 24 -and $secret.Length -le 1024
    if (!$valid) {
        $secret.Dispose()
        Write-Host 'Enter a token between 24 and 1024 characters.'
    }
} until ($valid)

try {
    if ((Get-NexoraServerId) -ne $serverId) {
        throw 'The Nexora server changed while setup was open. Run setup again.'
    }

    New-Item -ItemType Directory -Path $logFolder -Force | Out-Null
    $secretBuffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    try {
        $env:NEXORA_OPERATOR_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretBuffer)
        if ($serverId) {
            Stop-Process -Id $serverId
            Wait-Process -Id $serverId -Timeout 10 -ErrorAction SilentlyContinue
        }
        Start-Process -FilePath $python -ArgumentList '-B', ('"{0}"' -f $serverScript), '8800' `
            -WorkingDirectory $workspace -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $logFolder 'nexora-vault.out.log') `
            -RedirectStandardError (Join-Path $logFolder 'nexora-vault.err.log')
    } finally {
        Remove-Item Env:NEXORA_OPERATOR_TOKEN -ErrorAction SilentlyContinue
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretBuffer)
    }
} finally {
    $secret.Dispose()
}

for ($attempt = 0; $attempt -lt 12; $attempt++) {
    try {
        $queue = Invoke-RestMethod "$baseUrl/api/vault/approvals" -TimeoutSec 2
        if ($queue.decisions_configured) {
            Write-Host "Vault approvals are enabled. Open $baseUrl/#vault and enter the same token when deciding a request."
            return
        }
    } catch {
        # The service may still be starting.
    }
    Start-Sleep -Milliseconds 500
}
throw "Vault approval setup could not be verified. Check the Nexora launch logs in $logFolder."
