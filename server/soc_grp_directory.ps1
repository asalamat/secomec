$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.DirectoryServices.Protocols
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$base = 'DC=soc-grp,DC=net'
$scope = [System.DirectoryServices.Protocols.SearchScope]::Subtree
$attributes = [string[]]@('sAMAccountName', 'userPrincipalName', 'mail', 'userAccountControl', 'msDS-User-Account-Control-Computed')
$errors = @{}

if ($request.probe) {
    $base = ''
    $scope = [System.DirectoryServices.Protocols.SearchScope]::Base
    $filter = '(objectClass=*)'
    $attributes = [string[]]@('defaultNamingContext')
} elseif ($request.by_display_name) {
    $name = [string]$request.identifier
    if ($name -cnotmatch "\A[A-Za-z][A-Za-z'.-]{0,31}(?: [A-Za-z][A-Za-z'.-]{0,31}){1,4}\z") {
        throw 'An exact display name is required.'
    }
    $filter = "(&(objectCategory=person)(objectClass=user)(displayName=$name))"
    $attributes = [string[]]@('mail')
} else {
    $account = [string]$request.identifier
    if ($account -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9.-]{0,126})?\z') {
        throw 'An exact account identifier is required.'
    }
    $filter = "(&(objectCategory=person)(objectClass=user)(|(sAMAccountName=$account)(userPrincipalName=$account)(mail=$account)))"
}

function Get-Attribute($entry, [string]$name) {
    $attribute = $entry.Attributes[$name]
    if ($attribute -and $attribute.Count) {
        return $attribute.GetValues([string])[0]
    }
    return $null
}

foreach ($server in @($request.servers)) {
    if ($server -cnotmatch '\A[a-z0-9-]+\.soc-grp\.net\z') {
        throw 'Invalid SOC-GRP domain controller.'
    }
    $connection = $null
    try {
        $endpoint = [System.DirectoryServices.Protocols.LdapDirectoryIdentifier]::new($server, 389, $true, $false)
        $connection = [System.DirectoryServices.Protocols.LdapConnection]::new($endpoint)
        $connection.AuthType = [System.DirectoryServices.Protocols.AuthType]::Kerberos
        $connection.SessionOptions.ProtocolVersion = 3
        $connection.SessionOptions.Signing = $true
        $connection.SessionOptions.Sealing = $true
        $connection.SessionOptions.ReferralChasing = [System.DirectoryServices.Protocols.ReferralChasingOptions]::None
        $connection.Timeout = [TimeSpan]::FromSeconds(3)
        $connection.Bind()
        $search = [System.DirectoryServices.Protocols.SearchRequest]::new($base, $filter, $scope, $attributes)
        $search.SizeLimit = 2
        $search.TimeLimit = [TimeSpan]::FromSeconds(3)
        $response = $connection.SendRequest($search)
        if ($request.probe) {
            if ($response.Entries.Count -eq 1 -and (Get-Attribute $response.Entries[0] 'defaultNamingContext') -ieq 'DC=soc-grp,DC=net') {
                @{status='ready'; server=$server} | ConvertTo-Json -Compress
                return
            }
            continue
        }
        if ($response.Entries.Count -eq 0) {
            @{status='not_found'; server=$server} | ConvertTo-Json -Compress
            return
        }
        if ($response.Entries.Count -gt 1) {
            @{status='ambiguous'; server=$server} | ConvertTo-Json -Compress
            return
        }
        $user = $response.Entries[0]
        $flags = Get-Attribute $user 'userAccountControl'
        $computed = Get-Attribute $user 'msDS-User-Account-Control-Computed'
        @{
            status='found'
            server=$server
            user=@{
                username=(Get-Attribute $user 'sAMAccountName')
                upn=(Get-Attribute $user 'userPrincipalName')
                email=(Get-Attribute $user 'mail')
                enabled=$(if ($null -ne $flags) { ([int]$flags -band 2) -eq 0 } else { $null })
                locked=$(if ($null -ne $computed) { ([int]$computed -band 16) -ne 0 } else { $null })
            }
        } | ConvertTo-Json -Compress
        return
    } catch [System.DirectoryServices.Protocols.DirectoryOperationException] {
        if ($_.Exception.Response.ResultCode -eq [System.DirectoryServices.Protocols.ResultCode]::SizeLimitExceeded) {
            @{status='ambiguous'; server=$server} | ConvertTo-Json -Compress
            return
        }
    } catch [System.DirectoryServices.Protocols.LdapException] {
        $code = [string]$_.Exception.ErrorCode
        $errors[$code] = 1 + [int]$errors[$code]
        # Try the next approved controller without emitting directory or credential details.
    } finally {
        if ($null -ne $connection) { $connection.Dispose() }
    }
}
$result = @{status='unavailable'; ldap_errors=$errors}
$result | ConvertTo-Json -Compress
