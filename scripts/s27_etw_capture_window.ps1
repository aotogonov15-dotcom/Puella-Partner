# Fixed shutdown capture window; the coordinator owns the named session.

function Start-S27CaptureCommand([string]$FilePath, [string]$Arguments) {
    $child = [Diagnostics.Process]::new()
    $child.StartInfo.FileName = $FilePath
    $child.StartInfo.Arguments = $Arguments
    $child.StartInfo.UseShellExecute = $false
    $child.StartInfo.CreateNoWindow = $true
    $child.StartInfo.RedirectStandardOutput = $true
    $child.StartInfo.RedirectStandardError = $true
    if (-not $child.Start()) { throw 'S27 capture start command was not launched' }
    $stdout = $null
    $stderr = $null
    try { $stdout = $child.StandardOutput.ReadToEndAsync() } catch {}
    try { $stderr = $child.StandardError.ReadToEndAsync() } catch {}
    return [pscustomobject]@{
        Process = $child
        Stdout = $stdout
        Stderr = $stderr
    }
}

function Get-S27CaptureCommandExit($Process) {
    try {
        if ($Process.HasExited -eq $true) {
            $code = $Process.ExitCode
            if ($code -is [int]) {
                $state = if ($code -eq 0) { 'SUCCEEDED' } else { 'FAILED_NONZERO' }
                return [pscustomobject]@{state=$state; code=$code}
            }
        }
    } catch {
        # A process query failure is not a proven nonzero exit.
    }
    return [pscustomobject]@{state='UNCONFIRMED'; code=$null}
}

function Wait-S27CaptureWindow($Process, [Diagnostics.Stopwatch]$Clock, [scriptblock]$TestReturned,
        [int]$CapMs = 22000, [int]$ReturnGraceMs = 50) {
    $until = [long]$CapMs
    $sawReturn = $false
    $exit = Get-S27CaptureCommandExit $Process
    while ($Clock.ElapsedMilliseconds -lt $until) {
        if ($exit.state -eq 'FAILED_NONZERO') { break }
        if (-not $sawReturn -and (& $TestReturned)) {
            $sawReturn = $true
            $until = [Math]::Min($until, $Clock.ElapsedMilliseconds + $ReturnGraceMs)
        }
        $remaining = $until - $Clock.ElapsedMilliseconds
        if ($remaining -gt 0) { Start-Sleep -Milliseconds ([int][Math]::Min(15, $remaining)) }
        if ($exit.state -eq 'UNCONFIRMED') { $exit = Get-S27CaptureCommandExit $Process }
    }
    return [pscustomobject]@{start=$exit; return_seen=$sawReturn}
}

function Get-S27CaptureDisposition($Start, $StopCode, [bool]$OwnIdle, [bool]$TracePresent) {
    if ($Start.state -eq 'UNCONFIRMED') { return 'START_OUTCOME_UNCONFIRMED' }
    if ($Start.state -eq 'FAILED_NONZERO') { return 'START_FAILED_NONZERO' }
    if ($StopCode -is [int] -and $StopCode -eq 0 -and $OwnIdle -and $TracePresent) { return 'STOPPED' }
    return 'STOP_OUTCOME_UNCONFIRMED'
}
