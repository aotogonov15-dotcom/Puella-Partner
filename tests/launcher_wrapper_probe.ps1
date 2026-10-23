# Parse/static verification only. Never execute the real launcher/bootstrap.
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$tokens = $null
$parseErrors = $null
$null = [Management.Automation.Language.Parser]::ParseFile((Join-Path $repo 'scripts/launch_scoped_trial_phase.ps1'), [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Launcher parser failed.' }
$source = Get-Content (Join-Path $repo 'scripts/launch_scoped_trial_phase.ps1') -Raw
$checks = @(
    $source.Contains("'scripts/scoped_trial_bootstrap.py'"),
    $source.Contains('$processInfo.EnvironmentVariables.Clear()'),
    $source.Contains("`$processInfo.EnvironmentVariables['SystemRoot'] = 'C:\Windows'"),
    $source.Contains("`$processInfo.EnvironmentVariables['WINDIR'] = 'C:\Windows'"),
    $source.Contains("`$processInfo.EnvironmentVariables['PATH'] = 'C:\Windows\System32'"),
    ([regex]::Matches($source, "EnvironmentVariables\['").Count -eq 3),
    $source.Contains('Existing process evidence: do not relaunch.'),
    $source.Contains('Existing attempt evidence: do not relaunch.'),
    $source.Contains('$ownedProcess.WaitForExit()'),
    $source.Contains('$ownedProcess.HasExited'),
    $source.Contains('$ownedProcess.Dispose()'),
    (-not ($source -match '(?i)\.Kill\(|Remove-Item|SetEnvironmentVariable'))
)
if ($checks -contains $false) { throw 'Launcher static contract failed.' }
[ordered]@{PASS=$checks.Count+1;FAIL=0;ERROR=0;TIMEOUT=0;SKIP=0;launcher_invocations=0} | ConvertTo-Json
