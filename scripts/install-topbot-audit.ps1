# One-time, explicit peteamdpc storage maintenance AFTER a verified compatible release.
# Never called by normal publication. Use the current release, not a working tree.
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Commit)
. "$PSScriptRoot\release-host.ps1" -FunctionsOnly
. "$PSScriptRoot\install-windows-startup-task.ps1" -FunctionsOnly

$release = Split-Path -Parent $PSScriptRoot
$homeDir = 'C:\ProgramData\TopSignal'
$staging = Join-Path $homeDir 'staging'
$original = Join-Path $staging (Split-Path -Leaf $release)
$runtime = Join-Path $homeDir 'runtime'
$store = Join-Path $runtime 'topbot-audit-v1'
$tools = Join-Path $homeDir 'audit-tools-v1'
$cache = 'D:\TopSignal\data\databento'
$logs = Join-Path $cache 'topbot-audit'
$backups = Join-Path $cache 'topbot-audit-backups-v1'
$name = 'TopSignal Action Log Backup'
$python = Join-Path $release 'backend\.venv\Scripts\python.exe'
$basePython = 'C:\Program Files\TopSignalPython312\python.exe'
$check = Join-Path $original 'release-host.py'
$work = Join-Path $staging ('audit-' + [guid]::NewGuid().ToString())
function Log([string]$Message) {
    ([DateTimeOffset]::UtcNow.ToString('o') + ' ' + $Message) | Tee-Object -FilePath "$work\maintenance.log" -Append
}
$guard = [IO.File]::Open("$staging\publish.lock", 'OpenOrCreate', 'ReadWrite', 'None')
try {
    $task = Get-ScheduledTask -TaskName $TaskName
    $cfg = Get-Content -LiteralPath "$original\host.json" -Raw | ConvertFrom-Json
    if ($Commit -cnotmatch '^[a-f0-9]{40}$' -or $cfg.git_commit -cne $Commit -or
        $release -ine (Join-Path $cfg.releases_root $cfg.release_id) -or
        [IO.Path]::GetFullPath($cfg.runtime_root) -ine $runtime -or $task.State -ne 'Running' -or
        $task.Actions.WorkingDirectory -ine $release -or $task.Settings.Priority -ne 4 -or
        (Get-TimeZone).Id -ne 'Eastern Standard Time' -or (Test-Path "$runtime\STOP") -or
        (Test-Path $store) -or (Test-Path "$logs\active-ssd-v1.json") -or
        (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) { throw 'Unexpected host or already installed' }
    $identity = Resolve-LocalServiceUser $task.Principal.UserId
    New-Item -Path $work -ItemType Directory | Out-Null
    Copy-Item -LiteralPath "$original\host.json" -Destination $work
    Log "Maintenance evidence at $work"
    Invoke-ReleaseTool $python $check verify $original
    Invoke-ReleaseTool $python $check health $work
    $envCheck = @'
import sys, os
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(sys.argv[1], override=True)
if Path(os.environ['TOPSIGNAL_DATABENTO_CACHE_DIR']).resolve() != Path(sys.argv[2]) or os.getenv('TOPSIGNAL_TOPBOT_AUDIT_DIR'):
    raise ValueError('Unexpected action log configuration')
'@
    & $python -B -c $envCheck "$release\backend\.env" $cache
    if ($LASTEXITCODE) { throw 'Cache check failed' }
    $credential = & $cfg.credential_script
    if ($credential -isnot [Management.Automation.PSCredential] -or $credential.UserName -ine $identity.CanonicalName) {
        throw 'Invalid service credential'
    }
    # Install a small, versioned, read-only helper independent of cold release cleanup.
    foreach ($file in @('tools\topbot_audit_backup.py', 'app\services\topbot_storage.py')) {
        $target = Join-Path $tools $file
        if (-not (Test-Path -LiteralPath $target)) {
            New-Item -Path (Split-Path $target) -ItemType Directory -Force | Out-Null
            Copy-Item -LiteralPath "$release\backend\$file" -Destination $target
        }
        if ((Get-FileHash $target).Hash -ne (Get-FileHash "$release\backend\$file").Hash) { throw 'Helper mismatch' }
    }
    Set-ReleaseAcl $tools $identity.Sid
    $helper = Join-Path $tools 'tools\topbot_audit_backup.py'
    $before = & $basePython -I -B $helper $logs $backups --before
    if ($LASTEXITCODE -or -not (Test-Path "$before\verified.json")) { throw 'Preflight snapshot failed' }
    Log "Verified preflight snapshot $before"
    $action = New-ScheduledTaskAction -Execute $basePython -WorkingDirectory $tools -Argument (
        '-I -B "{0}" "{1}" "{2}"' -f $helper, $logs, $backups)
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '17:05'
    # A floating local boundary follows Eastern daylight saving time.
    $trigger.StartBoundary = (Get-Date).Date.AddHours(17).AddMinutes(5).ToString('s')
    $settings = New-ScheduledTaskSettingsSet -Priority 7 -StartWhenAvailable -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $marker = 'TopSignal audit ' + [guid]::NewGuid().ToString()
    [IO.File]::WriteAllText("$work\owned-stop.txt", $marker)
    Invoke-ReleaseTool $python $check gate $work @('--record')
    Log 'Broker flat and recorder checked. Requesting graceful stop.'
    Request-GracefulStop $runtime $marker $TaskName
    Assert-OwnedStop $runtime $marker
    Invoke-ReleaseTool $python $check gate $work
    $move = @'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from tools.topbot_audit_backup import migrate
migrate(*map(Path, sys.argv[2:]))
'@
    try {
        Assert-OwnedStop $runtime $marker
        & $basePython -I -B -c $move $tools $logs $store $before
        if ($LASTEXITCODE) { throw 'Action log migration failed' }
        # Freeze the pre-cutover log and the routing file for the limited service.
        Set-ReleaseAcl $logs $identity.Sid
        Log 'Verified SSD copy and protected original.'
    } finally {
        # No pointer is published until every owner verifies. Never reverse a committed switch.
        Remove-OwnedStop $runtime $marker
        Enable-ScheduledTask -TaskName $TaskName | Out-Null
        Start-ScheduledTask -TaskName $TaskName
        Log 'Original application task started.'
        Wait-ReleaseHealth { Invoke-ReleaseTool $python $check health $work }
        Invoke-ReleaseTool $python $check gate $work @('--allow-exposure', '--allow-restart-disarm')
        Invoke-ReleaseTool $python $check recording $work
        Invoke-ReleaseTool $python $check health $work
    }
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
        -User $credential.UserName -Password $credential.GetNetworkCredential().Password -RunLevel Limited | Out-Null
    Start-ScheduledTask -TaskName $name
    Log 'Started first scheduled-task backup. Verify result and new receipt.'
} finally { $credential = $null; $guard.Dispose() }
