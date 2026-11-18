param([string]$Repo, [string]$Scratch, [string]$Python)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -ne 5) { throw 'Use Windows PowerShell 5.1' }
$source = [IO.File]::ReadAllText("$Repo/scripts/s27_etw_capture_window.ps1")
. ([scriptblock]::Create($source))
function Check($condition, [string]$reason) { if (-not $condition) { throw $reason } }
function Receipt([string]$Path) {
    try { return [IO.File]::ReadAllText($Path) | ConvertFrom-Json } catch { return $null }
}

$short = @()
foreach ($expected in @(0,7)) {
    $launch = Start-S27CaptureCommand 'C:\Windows\System32\cmd.exe' "/d /c exit /b $expected"
    try {
        Check ($launch.Process.WaitForExit(2000)) 'Harmless exit probe did not return'
        $result = Get-S27CaptureCommandExit $launch.Process
        $wanted = if ($expected -eq 0) { 'SUCCEEDED' } else { 'FAILED_NONZERO' }
        Check ($result.state -ceq $wanted -and $result.code -eq $expected) 'Numeric exit misclassified'
        if ($expected -ne 0) {
            $waiting = Wait-S27CaptureWindow $launch.Process ([Diagnostics.Stopwatch]::StartNew()) { throw 'Nonzero must terminate wait' } 500
            Check ($waiting.start.code -eq $expected) 'Nonzero lost'
        }
        $short += $result
    } finally { $launch.Process.Dispose() }
}
$clock = [Diagnostics.Stopwatch]::StartNew()
$unknown = Wait-S27CaptureWindow ([pscustomobject]@{HasExited=$true; ExitCode=$null}) $clock { $false } 120
Check ($unknown.start.state -ceq 'UNCONFIRMED' -and $null -eq $unknown.start.code -and $clock.ElapsedMilliseconds -ge 120) 'Missing code ended capture early'
Check ((Get-S27CaptureDisposition $unknown.start 0 $true $true) -ceq 'START_OUTCOME_UNCONFIRMED') 'Stop receipt hid unknown start'
$clock = [Diagnostics.Stopwatch]::StartNew()
$pending = Wait-S27CaptureWindow ([pscustomobject]@{HasExited=$false; ExitCode=0}) $clock { $clock.ElapsedMilliseconds -ge 100 } 1000 50
Check ($pending.start.state -ceq 'UNCONFIRMED' -and $pending.return_seen -and $clock.ElapsedMilliseconds -ge 150 -and $clock.ElapsedMilliseconds -lt 600) 'Pending start suppressed return cutoff'
Check ((Get-S27CaptureDisposition $short[0] $null $true $true) -ceq 'STOP_OUTCOME_UNCONFIRMED') 'Missing stop code adopted'

$template = [IO.File]::ReadAllText("$Repo/scripts/s27_etw_control.ps1.in")
$rendered = $template.Replace('#@CAPTURE_WINDOW_FUNCTIONS@',$source).Replace('PREP_ROOT',"$Repo/outputs/preparation-placeholder").Replace('TRACE_ROOT',"$Repo/outputs/trace-placeholder").Replace('TRIAL_ROOT',"$Repo/outputs/trial-placeholder").Replace('INSTANCE_NAME','PuellaS27-0a1b2c3d4e5f').Replace('PROFILE_SHA',('A'*64)).Replace('PLAN_SHA256',('b'*64)).Replace('EXECUTION_SHA',('c'*40)).Replace('APPROVAL_DAY',(Get-Date -Format yyyy-MM-dd))
$compact = (($rendered -split '\r?\n') | ForEach-Object { $_.Trim() }) -join "`n"
$null = [scriptblock]::Create($compact)
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($compact))
Check ($encoded.Length -lt 32000) 'Rendered EncodedCommand exceeds transport budget'

$consumed = Join-Path $Scratch 'consumed-trace'
$null = New-Item -ItemType Directory -Path $consumed
$sentinel = Join-Path $consumed 'wpr-complete.json'
[IO.File]::WriteAllText($sentinel, 'preserve this old receipt')
$guardProbe = [scriptblock]::Create($compact.Replace("$Repo/outputs/trace-placeholder",$consumed))
$rejected = $false
try { & $guardProbe } catch { $rejected = $_.Exception.Message -eq 'Capture root already used' }
Check ($rejected -and [IO.File]::ReadAllText($sentinel) -ceq 'preserve this old receipt') 'Repeated candidate changed completed trace'

$env:PUELLA_S27_NATIVE_FAKE = '1'
$env:QT_QPA_PLATFORM = 'offscreen'
$fixture = "$Repo/tests/fixtures/s27_etw_capture_fake.py"
$windows = @()
foreach ($name in @('finalization_normal-3-True','finalization_tail_wait-3-False')) {
    $lane = Join-Path $Scratch $name
    $null = New-Item -ItemType Directory -Path $lane
    $native = Start-S27CaptureCommand $Python ('-I -B "{0}" native "{1}" {2}' -f $fixture,$lane,$name)
    $recorder = $null
    try {
        $ready = [Diagnostics.Stopwatch]::StartNew()
        while (-not (Receipt "$lane/native-started.json") -and -not $native.Process.HasExited -and $ready.ElapsedMilliseconds -lt 8000) {
            Start-Sleep -Milliseconds 10
        }
        Check ($null -ne (Receipt "$lane/native-started.json")) 'Native Fake did not reach close'
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $recorder = Start-S27CaptureCommand $Python ('-I -S -B "{0}" open "{1}"' -f $fixture,$lane)
        $window = Wait-S27CaptureWindow $recorder.Process $clock { (Receipt "$lane/native-returned.json").returned -eq $true }
        $stopAt = ([DateTime]::UtcNow.ToFileTimeUtc() - 116444736000000000L)*100L
        Check ($native.Process.WaitForExit(8000)) 'Native Fake test did not return'
        Check ($native.Process.ExitCode -eq 0) ($native.Stdout.Result + $native.Stderr.Result)
        $opened = Receipt "$lane/capture-open.json"
        $ack = Receipt "$lane/native-shutdown_ack.json"
        $returned = Receipt "$lane/native-returned.json"
        Check ($window.start.state -ceq 'SUCCEEDED' -and $window.return_seen) 'Record window did not reach Native return'
        Check ($null -ne $opened -and $null -ne $ack -and $returned.returned -eq $true) 'Capture window receipt missing'
        Check ($opened.unix_ns -le $ack.unix_ns -and $ack.unix_ns -le $returned.unix_ns -and $returned.unix_ns -le $stopAt) 'ACK-to-return fell outside fake capture'
        $windows += @{case=$name; start=$window.start.state; captures_ack_to_exact_return=$true;
            ack_to_return_ms=($returned.unix_ns-$ack.unix_ns)/1000000; exit=$native.Process.ExitCode}
    } finally {
        if ($null -ne $recorder) { $recorder.Process.Dispose() }
        $native.Process.Dispose()
    }
}
[ordered]@{engine=$PSVersionTable.PSVersion.ToString(); numeric_exits=$short; missing_exit=$unknown.start;
    pending_exit=$pending.start; encoded_length=$encoded.Length; consumed_receipt_preserved=$rejected;
    native_fake_windows=$windows; actual_wpr_started=$false} | ConvertTo-Json -Depth 6
