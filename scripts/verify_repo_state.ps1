# Read-only Puella-Partner repository preflight. Exit: 0 PASS, 1 WARNING, 2 FAIL, 3 ERROR.
[CmdletBinding()]
param(
    [string]$ExpectedBranch,
    [string[]]$AllowedUntrackedPaths = @(),
    [switch]$RequireOriginMainEqualsHead,
    [switch]$AllowTrackedChanges,
    [string]$ExpectedOrigin = 'github.com/aotogonov15-dotcom/Puella-Partner'
)

$ErrorActionPreference = 'Stop'
$script:problems = [System.Collections.Generic.List[string]]::new()
$script:warnings = [System.Collections.Generic.List[string]]::new()
$script:repoPath = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))

function Invoke-GitRead {
    param([string[]]$Arguments, [switch]$AllowMissing)
    $result = & git -C $script:repoPath @Arguments 2>$null
    $code = $LASTEXITCODE
    $expectedMissing = $AllowMissing -and ($code -eq 1 -or
        ($code -eq 128 -and $Arguments[0] -eq 'rev-parse'))
    if ($code -ne 0 -and -not $expectedMissing) {
        throw "Git read failed ($($Arguments[0]), exit $code)."
    }
    if ($code -ne 0) { return @() }
    return @($result)
}

function Parse-RemoteUrl {
    param([string]$Value)
    # A malformed authority is wholly opaque: never try to recover a host from it.
    $opaque = [pscustomobject]@{ Valid = $false; Identity = $null; Display = '[configured URL redacted]' }
    if ([string]::IsNullOrWhiteSpace($Value) -or $Value -cne $Value.Trim() -or
        $Value -match '[\s\x00-\x1f\x7f?#]') { return $opaque }

    $hostName = $null
    $path = $null
    if ($Value -match '^(?<scheme>https?|ssh)://(?<authority>[^/?#]+)(?<path>/[^?#]+)$') {
        $scheme = $Matches.scheme.ToLowerInvariant()
        $authority = $Matches.authority
        $path = $Matches.path.TrimStart('/')
        $parts = @($authority -split '@')
        if ($parts.Count -gt 2) { return $opaque }
        if ($parts.Count -eq 2 -and ($parts[0] -notmatch '^[A-Za-z0-9._~!$&''()*+,;=:%-]+$')) { return $opaque }
        $hostPort = $parts[-1]
        if ($hostPort -notmatch '^(?<host>[A-Za-z0-9.-]+)(?::(?<port>[0-9]+))?$') { return $opaque }
        $hostName = $Matches.host.ToLowerInvariant()
        $port = $Matches.port
        if ($scheme -eq 'https') {
            if ($port -and $port -cne '443') { return $opaque }
        } elseif ($scheme -eq 'ssh') {
            if ($parts.Count -ne 2 -or $parts[0] -cne 'git' -or
                ($port -and $port -cne '22')) { return $opaque }
        } else { return $opaque }
    } elseif ($Value -match '^(?<user>[A-Za-z0-9._-]+)@(?<host>[A-Za-z0-9.-]+):(?<path>[^/?#]+/[^/?#]+)$') {
        if ($Matches.user -cne 'git') { return $opaque }
        $hostName = $Matches.host.ToLowerInvariant()
        $path = $Matches.path
    } else { return $opaque }

    if ($hostName -match '^[-.]|[-.]$|\.\.' -or $hostName -notmatch '^[a-z0-9.-]+$') { return $opaque }
    if ($path -notmatch '^(?<owner>[A-Za-z0-9_.-]+)/(?<repo>[A-Za-z0-9_.-]+?)(?:\.git)?$') { return $opaque }
    if ($hostName -ne 'github.com') {
        return [pscustomobject]@{ Valid = $true; Identity = $null; Display = "$hostName/[path redacted]" }
    }
    $identity = "github.com/$($Matches.owner.ToLowerInvariant())/$($Matches.repo.ToLowerInvariant())"
    return [pscustomobject]@{ Valid = $true; Identity = $identity; Display = $identity }
}

function Normalize-ExpectedOrigin {
    param([string]$Value)
    # Bare identity is permitted only for the caller's expectation, never for a Git remote.
    if ($Value -match '^github\.com/(?<owner>[A-Za-z0-9_.-]+)/(?<repo>[A-Za-z0-9_.-]+?)(?:\.git)?$') {
        return "github.com/$($Matches.owner.ToLowerInvariant())/$($Matches.repo.ToLowerInvariant())"
    }
    $parsed = Parse-RemoteUrl $Value
    if (-not $parsed.Valid -or -not $parsed.Identity) { throw 'ExpectedOrigin has an unsupported identity syntax.' }
    return $parsed.Identity
}

function Is-SuspiciousTarget {
    param([string]$Value)
    return ($Value -match '(?i)aratako|irodori[-_]tts')
}

function Test-PushSnapshot {
    param($Snapshot, [string]$ApprovedIdentity)
    $problems = [System.Collections.Generic.List[string]]::new()
    $warnings = [System.Collections.Generic.List[string]]::new()
    $lines = [System.Collections.Generic.List[string]]::new()
    $known = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    $originFound = $false

    foreach ($remote in @($Snapshot.Remotes)) {
        $name = [string]$remote.Name
        if ($name -notmatch '^[A-Za-z0-9][A-Za-z0-9._/-]*$') {
            $problems.Add('A remote has an unsafe or ambiguous name.')
            $shownName = '[remote name redacted]'
        } else { $shownName = $name }
        [void]$known.Add($name)
        if (Is-SuspiciousTarget $name) { $problems.Add("Remote '$shownName' names a prohibited upstream target.") }
        if ($name -ceq 'origin') { $originFound = $true }
        else { $warnings.Add("Additional remote '$shownName' requires human review.") }

        foreach ($source in @('RawFetch', 'RawPush', 'ResolvedFetch', 'ResolvedPush')) {
            $values = @($remote.$source)
            if ($source -eq 'RawPush' -and $values.Count -eq 0) { continue }
            if ($values.Count -eq 0) {
                $problems.Add("Remote '$shownName' has no $source URL.")
                continue
            }
            $shownUrls = [System.Collections.Generic.List[string]]::new()
            foreach ($url in $values) {
                $parsed = Parse-RemoteUrl ([string]$url)
                $shownUrls.Add($parsed.Display)
                if ((Is-SuspiciousTarget ([string]$url)) -or -not $parsed.Valid -or
                    $parsed.Identity -cne $ApprovedIdentity) {
                    $problems.Add("Untrusted $source destination on '$shownName': $($parsed.Display)")
                }
            }
            $lines.Add("Remote $shownName $source`: $($shownUrls -join ', ')")
        }
    }
    if (-not $originFound) { $problems.Add('Origin remote is missing.') }

    foreach ($entry in @(@('branch.remote', $Snapshot.BranchRemote),
                       @('branch.pushRemote', $Snapshot.BranchPushRemote),
                       @('remote.pushDefault', $Snapshot.RemotePushDefault))) {
        $key = $entry[0]
        $value = [string]$entry[1]
        if ([string]::IsNullOrEmpty($value)) { $lines.Add("Config ${key}: [unset]"); continue }
        if ($value -notmatch '^[A-Za-z0-9][A-Za-z0-9._/-]*$' -or
            -not $known.Contains($value) -or (Is-SuspiciousTarget $value)) {
            $lines.Add("Config ${key}: [untrusted remote name redacted]")
            $problems.Add("$key selects an unknown or ambiguous push remote.")
        } else { $lines.Add("Config ${key}: $value") }
    }

    $mode = [string]$Snapshot.PushDefault
    if ([string]::IsNullOrEmpty($mode)) { $lines.Add('Config push.default: [unset]') }
    elseif ($mode -notin @('nothing', 'matching', 'simple', 'upstream', 'tracking', 'current')) {
        $lines.Add('Config push.default: [unrecognized value redacted]')
        $problems.Add('push.default is unrecognized.')
    } else { $lines.Add("Config push.default: $mode") }

    $merge = [string]$Snapshot.BranchMerge
    if ([string]::IsNullOrEmpty($merge)) { $lines.Add('Config branch.merge: [unset]') }
    elseif ($merge -notmatch '^refs/heads/[A-Za-z0-9._/-]+$') {
        $lines.Add('Config branch.merge: [untrusted ref redacted]')
        $problems.Add('Current branch merge ref is ambiguous.')
    } else { $lines.Add("Config branch.merge: $merge") }

    $upstream = [string]$Snapshot.Upstream
    if ($merge -and -not $Snapshot.BranchRemote) {
        $problems.Add('Current branch merge ref has no configured remote.')
    }
    if ($merge -and -not $upstream) {
        $problems.Add('Current branch tracking configuration cannot be resolved.')
    }
    if ($mode -in @('simple', 'upstream', 'tracking') -and -not $upstream) {
        $problems.Add('push.default requires a resolvable upstream for this branch.')
    }
    if (-not [string]::IsNullOrEmpty($upstream)) {
        $upstreamRemote = @($known | Where-Object { $upstream.StartsWith("$_/", [System.StringComparison]::Ordinal) })
        if ($upstreamRemote.Count -ne 1 -or
            ($Snapshot.BranchRemote -and $upstreamRemote[0] -cne $Snapshot.BranchRemote)) {
            $problems.Add('Current upstream does not resolve to the configured branch remote.')
        }
    }
    return [pscustomobject]@{ Problems = @($problems); Warnings = @($warnings); Lines = @($lines) }
}

function Read-ConfigOne {
    param([string]$Key)
    $values = @(Invoke-GitRead @('config', '--get-all', $Key) -AllowMissing)
    if ($values.Count -gt 1) { throw 'A safety-relevant Git configuration key has multiple values.' }
    if ($values.Count) { return [string]$values[0] }
    return $null
}

try {
    $approvedIdentity = 'github.com/aotogonov15-dotcom/puella-partner'
    $expectedIdentity = Normalize-ExpectedOrigin $ExpectedOrigin
    if ($expectedIdentity -cne $approvedIdentity) {
        throw 'ExpectedOrigin cannot override the approved Puella push identity.'
    }
    $allowSet = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::Ordinal)
    foreach ($path in $AllowedUntrackedPaths) {
        if ([string]::IsNullOrWhiteSpace($path) -or $path -match '[*?\[\]\\]' -or
            $path.StartsWith('/') -or $path.EndsWith('/') -or
            $path -match '(^|/)\.\.?(/|$)' -or $path -match '^[A-Za-z]:') {
            throw "AllowedUntrackedPaths must contain exact repository-relative file paths: $path"
        }
        if (Test-Path -LiteralPath (Join-Path $script:repoPath $path) -PathType Container) {
            throw "Directory allowlists are not accepted: $path"
        }
        [void]$allowSet.Add($path)
    }

    $root = [string]@(Invoke-GitRead @('rev-parse', '--show-toplevel'))[0]
    $rootFull = [System.IO.Path]::GetFullPath($root)
    $branch = [string]@(Invoke-GitRead @('branch', '--show-current'))[0]
    $head = [string]@(Invoke-GitRead @('rev-parse', 'HEAD'))[0]
    $upstream = @(Invoke-GitRead @('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}') -AllowMissing)
    $originMain = @(Invoke-GitRead @('rev-parse', '--verify', 'refs/remotes/origin/main') -AllowMissing)
    $staged = @(Invoke-GitRead @('diff', '--cached', '--name-only', '--no-ext-diff', '--diff-filter=ACDMRTUXB'))
    $unstaged = @(Invoke-GitRead @('diff', '--name-only', '--no-ext-diff', '--diff-filter=ACDMRTUXB'))
    $untracked = @(Invoke-GitRead @('ls-files', '--others', '--exclude-standard', '--full-name'))
    $remotes = @(Invoke-GitRead @('remote'))
    $remoteUrlKeys = @(Invoke-GitRead @('config', '--name-only', '--get-regexp', '^remote\..*\.(url|pushurl)$') -AllowMissing)
    foreach ($key in $remoteUrlKeys) {
        if ($key -match '^remote\.(?<name>.+)\.(?:url|pushurl)$' -and $Matches.name -cnotin $remotes) {
            $remotes += $Matches.name
        }
    }

    Write-Output "Repository root: $rootFull"
    Write-Output "Branch: $branch"
    Write-Output "HEAD: $head"
    Write-Output "Upstream: $(if ($upstream -and $upstream[0] -match '^[A-Za-z0-9._/-]+$') { $upstream[0] } else { '[none or untrusted ref redacted]' })"
    Write-Output "origin/main: $(if ($originMain) { $originMain[0] } else { '[absent]' })"
    Write-Output "Staged tracked: $(if ($staged.Count) { $staged -join ', ' } else { '[none]' })"
    Write-Output "Unstaged tracked: $(if ($unstaged.Count) { $unstaged -join ', ' } else { '[none]' })"
    Write-Output "Untracked: $(if ($untracked.Count) { $untracked -join ', ' } else { '[none]' })"

    if (-not [string]::Equals($rootFull.TrimEnd('\'), $script:repoPath.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase) -or
        (Split-Path $script:repoPath -Leaf) -ne 'Puella-Partner') {
        $script:problems.Add('Wrong repository root for this Puella-Partner helper.')
    }
    if ($ExpectedBranch -and $branch -cne $ExpectedBranch) {
        $script:problems.Add("Expected branch '$ExpectedBranch' but found '$branch'.")
    }
    if ($RequireOriginMainEqualsHead -and (-not $originMain -or $originMain[0] -ne $head)) {
        $script:problems.Add('Required origin/main == HEAD check failed.')
    } elseif ($originMain -and $originMain[0] -ne $head) {
        $script:warnings.Add('origin/main differs from HEAD; equality was not requested.')
    }
    $unexpected = @($untracked | Where-Object { -not $allowSet.Contains($_) })
    if ($unexpected.Count) { $script:problems.Add("Unexpected untracked files: $($unexpected -join ', ')") }
    if ($staged.Count -or $unstaged.Count) {
        if ($AllowTrackedChanges) { $script:warnings.Add('Tracked changes are present and explicitly allowed for this check.') }
        else { $script:problems.Add('Tracked or staged changes are present without -AllowTrackedChanges.') }
    }

    $remoteSnapshots = [System.Collections.Generic.List[object]]::new()
    foreach ($remote in $remotes) {
        $remoteSnapshots.Add([pscustomobject]@{
            Name = $remote
            RawFetch = @(Invoke-GitRead @('config', '--get-all', "remote.$remote.url") -AllowMissing)
            RawPush = @(Invoke-GitRead @('config', '--get-all', "remote.$remote.pushurl") -AllowMissing)
            ResolvedFetch = @(Invoke-GitRead @('remote', 'get-url', '--all', $remote))
            ResolvedPush = @(Invoke-GitRead @('remote', 'get-url', '--push', '--all', $remote))
        })
    }

    $snapshot = [pscustomobject]@{
        Remotes = @($remoteSnapshots)
        BranchRemote = Read-ConfigOne "branch.$branch.remote"
        BranchPushRemote = Read-ConfigOne "branch.$branch.pushRemote"
        RemotePushDefault = Read-ConfigOne 'remote.pushDefault'
        PushDefault = Read-ConfigOne 'push.default'
        BranchMerge = Read-ConfigOne "branch.$branch.merge"
        Upstream = if ($upstream) { [string]$upstream[0] } else { $null }
    }
    $pushCheck = Test-PushSnapshot $snapshot $approvedIdentity
    foreach ($line in $pushCheck.Lines) { Write-Output $line }
    foreach ($warning in $pushCheck.Warnings) { $script:warnings.Add($warning) }
    foreach ($problem in $pushCheck.Problems) { $script:problems.Add($problem) }
    $rewriteConfig = @(Invoke-GitRead @('config', '--get-regexp', '^url\..*\.(insteadOf|pushInsteadOf)$') -AllowMissing)
    foreach ($line in $rewriteConfig) {
        Write-Output 'Config URL rewrite: [redacted; effective remote URLs checked]'
    }

    foreach ($message in $script:warnings) { Write-Output "WARNING: $message" }
    foreach ($message in $script:problems) { Write-Output "FAIL: $message" }
    if ($script:problems.Count) { Write-Output 'Result: FAIL'; exit 2 }
    if ($script:warnings.Count) { Write-Output 'Result: WARNING'; exit 1 }
    Write-Output 'Result: PASS'
    exit 0
} catch {
    Write-Output 'ERROR: Required Git/config check or parameter parsing failed; state cannot be trusted.'
    Write-Output "Diagnostic: $($_.Exception.GetType().Name) at script line $($_.InvocationInfo.ScriptLineNumber)"
    Write-Output 'Result: ERROR'
    exit 3
}
