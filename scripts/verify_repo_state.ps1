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
    if ($code -ne 0) { return $null }
    return @($result)
}

function Sanitize-Url {
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) { return '[none]' }
    $value = $Value.Trim()
    # Do not echo userinfo, query, fragment, or opaque local paths.
    if ($value -match '^(?:https?|ssh)://(?:[^/@]+@)?([^/:?#]+)(?::[0-9]+)?([^?#]*)') {
        $hostName = $Matches[1].ToLowerInvariant()
        if ($hostName -eq 'github.com') {
            $path = $Matches[2].Trim('/')
            if ($path -match '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$') {
                return "github.com/$path"
            }
        }
        return "$hostName/[path redacted]"
    }
    if ($value -match '^(?:[^@/:]+@)?([^/:]+):([^?#]+)$') {
        $hostName = $Matches[1].ToLowerInvariant()
        $path = $Matches[2].Trim('/')
        if ($hostName -eq 'github.com' -and $path -match '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$') {
            return "github.com/$path"
        }
        return "$hostName/[path redacted]"
    }
    return '[local or opaque target redacted]'
}

function Normalize-Origin {
    param([string]$Value)
    if ($Value -match '^github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$') {
        return "github.com/$($Matches[1].ToLowerInvariant())/$($Matches[2].ToLowerInvariant())"
    }
    $safe = Sanitize-Url $Value
    if ($safe -match '^github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$') {
        return "github.com/$($Matches[1].ToLowerInvariant())/$($Matches[2].ToLowerInvariant())"
    }
    return $safe.ToLowerInvariant()
}

function Is-SuspiciousTarget {
    param([string]$Value)
    return ($Value -match '(?i)aratako|irodori[-_]tts')
}

try {
    $approvedIdentity = 'github.com/aotogonov15-dotcom/puella-partner'
    $expectedIdentity = Normalize-Origin $ExpectedOrigin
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

    Write-Output "Repository root: $rootFull"
    Write-Output "Branch: $branch"
    Write-Output "HEAD: $head"
    Write-Output "Upstream: $(if ($upstream) { $upstream[0] } else { '[none]' })"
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

    $originFound = $false
    foreach ($remote in $remotes) {
        $fetchUrls = @(Invoke-GitRead @('remote', 'get-url', '--all', $remote))
        $pushUrls = @(Invoke-GitRead @('remote', 'get-url', '--push', '--all', $remote))
        Write-Output "Remote $remote fetch: $(($fetchUrls | ForEach-Object { Sanitize-Url $_ }) -join ', ')"
        Write-Output "Remote $remote push: $(($pushUrls | ForEach-Object { Sanitize-Url $_ }) -join ', ')"
        if ($remote -eq 'origin') {
            $originFound = $true
            if (@($fetchUrls | Where-Object { (Normalize-Origin $_) -ne $expectedIdentity }).Count -or
                @($pushUrls | Where-Object { (Normalize-Origin $_) -ne $expectedIdentity }).Count) {
                $script:problems.Add('Origin fetch or push URL differs from ExpectedOrigin.')
            }
        } else {
            $script:warnings.Add("Additional remote '$remote' requires human review.")
        }
        foreach ($url in $pushUrls) {
            if ((Is-SuspiciousTarget $url) -or (Normalize-Origin $url) -ne $approvedIdentity) {
                $script:problems.Add("Suspicious or unintended push destination on '$remote': $(Sanitize-Url $url)")
            }
        }
    }
    if (-not $originFound) { $script:problems.Add('Origin remote is missing.') }

    $configKeys = @('push.default', 'remote.pushDefault', "branch.$branch.remote", "branch.$branch.merge", "branch.$branch.pushRemote")
    foreach ($key in $configKeys) {
        $value = @(Invoke-GitRead @('config', '--get', $key) -AllowMissing)
        if ($value) {
            $shown = [string]$value[0]
            if ($shown -match '://|@|(?i)token|(?i)password') { $shown = Sanitize-Url $shown }
            Write-Output "Config ${key}: $shown"
            if ($key -in @('remote.pushDefault', "branch.$branch.pushRemote") -and $value[0] -notin $remotes) {
                $script:problems.Add("$key references an unknown remote.")
            }
        } else { Write-Output "Config ${key}: [unset]" }
    }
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
