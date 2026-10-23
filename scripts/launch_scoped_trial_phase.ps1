[CmdletBinding()]
param([Parameter(Mandatory=$true)][ValidateSet('initialize','issue','first','resume')][string]$Phase)
$ErrorActionPreference = 'Stop'
$launchRepo = 'C:\onseiAi\Puella-Partner'
$launchDriver = Join-Path $launchRepo 'scripts/scoped_trial_bootstrap.py'
$phaseEvidence = Join-Path $launchRepo ('outputs/first-real-llm-trial-20261023-stage-c/activation-review/process-' + $Phase + '.json')
if (Test-Path -LiteralPath $phaseEvidence) { throw 'Existing process evidence: do not relaunch.' }
$attemptEvidence = Join-Path $launchRepo ('outputs/first-real-llm-trial-20261023-stage-c/activation-review/attempt-' + $Phase + '.started')
if (Test-Path -LiteralPath $attemptEvidence) { throw 'Existing attempt evidence: do not relaunch.' }
$attemptFile = [System.IO.File]::Open($attemptEvidence, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
$attemptFile.Dispose()
$processInfo = [System.Diagnostics.ProcessStartInfo]::new()
$processInfo.FileName = Join-Path $launchRepo '.venv/Scripts/python.exe'
$processInfo.Arguments = '-I -S -B "' + $launchDriver + '" ' + $Phase
$processInfo.WorkingDirectory = $launchRepo
$processInfo.UseShellExecute = $false
$processInfo.CreateNoWindow = $true
$processInfo.RedirectStandardOutput = $true
$processInfo.RedirectStandardError = $true
$processInfo.EnvironmentVariables.Clear()
$processInfo.EnvironmentVariables['SystemRoot'] = 'C:\Windows'
$processInfo.EnvironmentVariables['WINDIR'] = 'C:\Windows'
$processInfo.EnvironmentVariables['PATH'] = 'C:\Windows\System32'
$ownedProcess = [System.Diagnostics.Process]::new()
$ownedProcess.StartInfo = $processInfo
$startMayHaveEntered = $false
$processReturned = $false
$wrapperFailed = $false
$observedPid = $null
$capturedOutput = $capturedError = $null
try {
    $startMayHaveEntered = $true # before fallible native Start/caller return
    if (-not $ownedProcess.Start()) { $startMayHaveEntered = $false; throw 'Launch did not start.' }
    $observedPid = $ownedProcess.Id
    $capturedOutput = $ownedProcess.StandardOutput.ReadToEndAsync()
    $capturedError = $ownedProcess.StandardError.ReadToEndAsync()
    Write-Output ('Trial phase started: ' + $Phase + '; PID=' + $observedPid)
    $ownedProcess.WaitForExit()
} catch {
    $wrapperFailed = $true # no raw exception, relaunch or replacement Process
} finally {
    # Same exact native Process remains in this frame through every failure.
    # Only WaitForExit + HasExited proves return. No deadline/kill/restart.
    if ($startMayHaveEntered) {
        while (-not $processReturned) {
            try {
                $ownedProcess.WaitForExit()
                if ($ownedProcess.HasExited) { $processReturned = $true }
            } catch {
                $wrapperFailed = $true
                Start-Sleep -Milliseconds 50 # retain UNKNOWN; never re-Start/release
            }
        }
    }
}
if (-not $processReturned) { exit 2 }
$phaseExitCode = $ownedProcess.ExitCode
$outputText = ''
$errorCharacters = $null
try {
    if ($null -eq $capturedOutput -or $null -eq $capturedError) { throw 'Capture incomplete.' }
    $outputText = $capturedOutput.GetAwaiter().GetResult()
    $errorCharacters = $capturedError.GetAwaiter().GetResult().Length
} catch { $wrapperFailed = $true }
$outputCharacters = $outputText.Length
try { $ownedProcess.Dispose() }
catch {
    # Release UNKNOWN is not a normal launcher return and is never retried.
    try { Write-Output 'STOPPED: Process handle release UNKNOWN; custody retained.' }
    finally { while ($true) { Start-Sleep -Milliseconds 50 } }
}
$inputTokenCounts = @([regex]::Matches($outputText, '(?m)^\[ChatTiming\] input_tokens=(\d+)\r?$') | ForEach-Object { [long]$_.Groups[1].Value })
$outputTokenCounts = @([regex]::Matches($outputText, '(?m)^\[ChatTiming\] output_tokens=(\d+)\r?$') | ForEach-Object { [long]$_.Groups[1].Value })
# Only anchored numeric usage fields leave the capture; never print request IDs,
# exception text, credentials, Project values or any conversation body.
$outputText = $null
$phaseFacts = [ordered]@{phase=$Phase; pid=$observedPid; process_returned=$true; exit_code=$phaseExitCode; wrapper_failed=$wrapperFailed; stdout_characters=$outputCharacters; stderr_characters=$errorCharacters; input_tokens=$inputTokenCounts; output_tokens=$outputTokenCounts}
$phaseFacts | ConvertTo-Json -Depth 3 | Set-Content -LiteralPath $phaseEvidence -Encoding utf8
Write-Output ($phaseFacts | ConvertTo-Json -Depth 3 -Compress)
if ($wrapperFailed) { exit 2 }
exit $phaseExitCode
