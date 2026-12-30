[CmdletBinding()]
param(
    [ValidateSet('Prepare', 'Activate', 'Verify', 'ResumePractice')][string]$Phase = 'Prepare',
    [string]$Stage,
    [string]$CIReceiptHash,
    [string]$BundleHash,
    [switch]$FunctionsOnly
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version Latest

function Assert-ChildPath([string]$Root, [string]$Child) {
    $resolvedRoot = [IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    $resolvedChild = [IO.Path]::GetFullPath($Child)
    if (-not $resolvedChild.StartsWith($resolvedRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Release path escaped the configured root'
    }
    return $resolvedChild
}

function Assert-OwnedStop([string]$Runtime, [string]$Marker) {
    $path = Join-Path $Runtime 'STOP'
    if (-not (Test-Path -LiteralPath $path) -or (Get-Content -LiteralPath $path -Raw) -ne $Marker) {
        throw 'STOP ownership changed; refusing to remove an operator marker'
    }
}

function Remove-OwnedStop([string]$Runtime, [string]$Marker) {
    Assert-OwnedStop $Runtime $Marker
    Remove-Item -LiteralPath (Join-Path $Runtime 'STOP')
}

function Assert-ReleasePortsFree([int[]]$Ports = @(8000, 4173)) {
    # Take a fresh OS listener snapshot after the supervisor releases its lock.
    # Include wildcard and non-loopback bindings on both IP families. Errors
    # must reach the shutdown retry loop, never count as proof of a free port.
    $network = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties()
    $listeners = $network.GetActiveTcpListeners()
    if ($null -eq $listeners) { throw 'Listener inventory unavailable' }
    foreach ($endpoint in $listeners) {
        if ($endpoint.Port -in $Ports) { throw 'Unexpected listeners remain' }
    }
}

function Request-GracefulStop([string]$Runtime, [string]$Marker, [string]$TaskName) {
    $handle = [IO.File]::Open((Join-Path $Runtime 'STOP'), 'CreateNew', 'Write', 'None')
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($Marker)
        $handle.Write($bytes, 0, $bytes.Length)
    } finally { $handle.Dispose() }
    [IO.File]::WriteAllText((Join-Path $Runtime 'shutdown.request'), $Marker)
    Disable-ScheduledTask -TaskName $TaskName | Out-Null
    $deadline = [DateTimeOffset]::UtcNow.AddSeconds(90)
    do {
        try {
            $lock = [IO.File]::Open((Join-Path $Runtime 'supervisor.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
            $lock.Dispose()
            Assert-ReleasePortsFree
            return
        } catch { Start-Sleep -Milliseconds 500 }
    } while ([DateTimeOffset]::UtcNow -lt $deadline)
    throw 'Graceful stop deadline exceeded; STOP retained, no process was force-killed'
}

function Set-ReleaseAcl([string]$Release, [string]$ServiceSid) {
    # Set a complete, explicit ACL on release-owned files only. There are no
    # junctions, so this cannot traverse into the currently running environment.
    $items = @(Get-Item -LiteralPath $Release; Get-ChildItem -LiteralPath $Release -Force -Recurse)
    foreach ($item in $items) {
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Reparse point in candidate' }
    }
    # Construct the four complete descriptors once. Do not read the old ACL
    # just to discard it; every candidate item still receives an explicit ACL.
    $descriptors = @{}
    foreach ($kind in @('directory', 'file', 'private-directory', 'private-file')) {
        $directory = $kind -like '*directory'
        $acl = if ($directory) { New-Object Security.AccessControl.DirectorySecurity } else { New-Object Security.AccessControl.FileSecurity }
        $acl.SetAccessRuleProtection($true, $false)
        $acl.SetOwner([Security.Principal.SecurityIdentifier]'S-1-5-32-544')
        $inheritance = if ($directory) { [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit' } else { [Security.AccessControl.InheritanceFlags]::None }
        foreach ($sid in @('S-1-5-18', 'S-1-5-32-544', $ServiceSid)) {
            $rights = if ($sid -eq $ServiceSid) {
                if ($kind -like 'private-*') { [Security.AccessControl.FileSystemRights]::Read }
                else { [Security.AccessControl.FileSystemRights]::ReadAndExecute }
            } else { [Security.AccessControl.FileSystemRights]::FullControl }
            $rule = New-Object Security.AccessControl.FileSystemAccessRule(
                ([Security.Principal.SecurityIdentifier]$sid), $rights, $inheritance,
                [Security.AccessControl.PropagationFlags]::None, [Security.AccessControl.AccessControlType]::Allow)
            $acl.AddAccessRule($rule)
        }
        $descriptors[$kind] = $acl.GetSecurityDescriptorSddlForm([Security.AccessControl.AccessControlSections]'Access,Owner')
    }
    # Protect descendants before their parents so Windows does not repeatedly
    # propagate each ancestor's inherited ACL through the same subtree.
    foreach ($item in ($items | Sort-Object { $_.FullName.Length } -Descending)) {
        $kind = if ($item.PSIsContainer) { 'directory' } else { 'file' }
        if (Test-PrivateEnvironmentFile $item.Name) { $kind = 'private-' + $kind }
        # Persisting a descriptor can clear its modified flags. Use a fresh
        # object for every item, including consecutive files of the same kind.
        $acl = if ($item.PSIsContainer) { [Security.AccessControl.DirectorySecurity]::new() } else { [Security.AccessControl.FileSecurity]::new() }
        $acl.SetSecurityDescriptorSddlForm($descriptors[$kind])
        Set-Acl -LiteralPath $item.FullName -AclObject $acl
    }
}

function Invoke-ReleaseTool([string]$Python, [string]$Tool, [string]$Command, [string]$StagePath, [string[]]$Extra = @()) {
    Invoke-TimedReleaseStep $Command {
        & $Python -B --check-hash-based-pycs always $Tool $Command --stage $StagePath @Extra
        if ($LASTEXITCODE -ne 0) { throw "Release $Command check failed ($LASTEXITCODE)" }
    }
}

function Invoke-TimedReleaseStep([string]$Name, [scriptblock]$Action) {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    try { & $Action }
    finally { Log ("Step {0}: {1:N3}s" -f $Name, $watch.Elapsed.TotalSeconds) }
}

function Wait-ReleaseHealth([scriptblock]$Probe, [int]$Seconds = 180) {
    $deadline = [DateTimeOffset]::UtcNow.AddSeconds($Seconds)
    do {
        try { & $Probe; return } catch { Start-Sleep -Seconds 2 }
    } while ([DateTimeOffset]::UtcNow -lt $deadline)
    throw 'Frontend/API/worker readiness deadline exceeded'
}

function Invoke-ReleaseSwitch(
    [scriptblock]$Preflight, [scriptblock]$Stop, [scriptblock]$PostStop,
    [scriptblock]$StartCandidate, [scriptblock]$VerifyCandidate,
    [scriptblock]$CanRollback, [scriptblock]$StopCandidate,
    [scriptblock]$RestorePrevious, [scriptblock]$VerifyPrevious,
    [string]$WatchRoot, [string]$Revision
) {
    & $Preflight
    # Only a gated full switch under publish.lock can announce a restart.
    # The monitor is optional. On notice failure keep normal email delivery.
    $noticePath = $null
    try {
        if ($WatchRoot -and [IO.Directory]::Exists($WatchRoot)) {
            try {
                $path = Join-Path $WatchRoot 'release-switch.json'
                $notice = @{commit=$Revision; started=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()} | ConvertTo-Json -Compress
                [IO.File]::WriteAllText($path, $notice)
                $noticePath = $path
            } catch { Write-Warning 'Recovery Watch could not be notified of the planned switch.' }
        }
        & $Stop
        $candidateStarted = $false
        try {
            & $PostStop
            # Mark before starting: a start command can partially succeed then throw.
            $candidateStarted = $true
            & $StartCandidate
            & $VerifyCandidate
        } catch {
            $activationError = $_
            if ($candidateStarted) {
                # Never interrupt a newly opened position just to roll code back.
                & $CanRollback
                & $StopCandidate
            }
            & $RestorePrevious
            & $VerifyPrevious
            throw "Candidate activation failed; previous release restored: $activationError"
        }
    } finally {
        if ($noticePath) {
            try {
                if ([IO.File]::ReadAllText($noticePath) -ceq $notice) { [IO.File]::Delete($noticePath) }
            } catch { Write-Warning 'Recovery Watch switch notice could not be cleared. It expires automatically.' }
        }
    }
}

if ($FunctionsOnly) { return }
if (-not $Stage) { throw 'Stage is required' }
$Stage = (Resolve-Path -LiteralPath $Stage).Path
# Shared with the dashboard publisher. An interrupted process releases the
# handle automatically. Test task identity and both baselines under this lock.
$guard = [IO.File]::Open((Join-Path (Split-Path $Stage) 'publish.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
try {
$config = Get-Content -LiteralPath (Join-Path $Stage 'host.json') -Raw | ConvertFrom-Json
$previous = (Resolve-Path -LiteralPath $config.previous_release).Path
$release = Assert-ChildPath $config.releases_root (Join-Path $config.releases_root $config.release_id)
[void](Assert-ChildPath $config.releases_root $previous)
if ($release -ieq $previous) { throw 'Candidate cannot be the running release' }
$runtime = (Resolve-Path -LiteralPath $config.runtime_root).Path
$tool = Join-Path $Stage 'release-host.py'
$previousPython = Join-Path $previous 'backend\.venv\Scripts\python.exe'
$python = Join-Path $release 'backend\.venv\Scripts\python.exe'
$taskName = 'TopSignal Personal Device'
$task = Get-ScheduledTask -TaskName $taskName
$expectedTaskRelease = if ($Phase -in @('Verify','ResumePractice')) { $release } else { $previous }
if ($task.Actions.Count -ne 1 -or -not $task.Actions[0].Arguments.Contains((Join-Path $expectedTaskRelease 'scripts\run-production.ps1'))) {
    throw 'Scheduled task no longer points to the expected previous release'
}
if ($Phase -in @('Prepare','Activate') -and $config.PSObject.Properties['expected_dashboard']) {
    $pointer = Join-Path $previous 'frontend\dashboard.json'
    $active = if (Test-Path $pointer) { (Get-Content -Raw -LiteralPath $pointer | ConvertFrom-Json).active }
    if ($active -ne $config.expected_dashboard) { throw 'Dashboard changed since full release classification' }
}
$currentManifestHash = (Get-FileHash -LiteralPath (Join-Path $Stage 'manifest.json')).Hash.ToLowerInvariant()
if ($currentManifestHash -ne $config.manifest_sha256) { throw 'Manifest checksum mismatch' }
$manifest = Get-Content -LiteralPath (Join-Path $Stage 'manifest.json') -Raw | ConvertFrom-Json
foreach ($name in @('release-host.ps1', 'release-host.py', 'release_lib.py')) {
    if ((Get-FileHash -LiteralPath (Join-Path $Stage $name)).Hash.ToLowerInvariant() -ne $manifest.source_sha256.("scripts/$name")) {
        throw 'Bootstrap source does not match the validated release'
    }
}
function Log([string]$Message) {
    ([DateTimeOffset]::UtcNow.ToString('o') + ' ' + $Message) | Tee-Object -FilePath (Join-Path $Stage 'activation.log') -Append
}
if ($Phase -eq 'Prepare') {
    Log 'Preparing candidate while current release remains running.'
    Invoke-ReleaseTool $previousPython $tool 'prepare' $Stage
    . (Join-Path $release 'scripts\install-windows-startup-task.ps1') -FunctionsOnly
    $identity = Resolve-LocalServiceUser $task.Principal.UserId
    Invoke-TimedReleaseStep 'set-acl' { Set-ReleaseAcl $release $identity.Sid }
    Invoke-TimedReleaseStep 'validate-acl' { Assert-HardenedDeployment $release $runtime (Join-Path $release 'backend\.env') $python $identity.Sid }
    Invoke-ReleaseTool $python $tool 'verify' $Stage
    # --check never applies a database migration. Existing checked startup is
    # preserved; pending migrations require the migration-specific runbook.
    Invoke-ReleaseTool $python $tool 'migration-check' $Stage
    @{manifest_sha256=$config.manifest_sha256;config_sha256=(Get-FileHash -LiteralPath (Join-Path $Stage 'host.json')).Hash.ToLowerInvariant()} |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $Stage 'ready.json')
    Log 'Candidate prepared, ACL-checked and checksum-verified.'
    return
}
if ($Phase -eq 'Verify') {
    Invoke-ReleaseTool $python $tool 'verify' $Stage
    Invoke-ReleaseTool $python $tool 'health' $Stage
    return
}
if ($task.State -ne 'Running' -or (Test-Path -LiteralPath (Join-Path $runtime 'STOP'))) {
    throw 'Runtime not running or operator STOP exists; activation blocked'
}
if ($BundleHash -ne $config.manifest_sha256) { throw 'Requested bundle does not match the staged candidate' }
$ready = Get-Content -LiteralPath (Join-Path $Stage 'ready.json') -Raw | ConvertFrom-Json
if ($ready.manifest_sha256 -ne $BundleHash -or $ready.config_sha256 -ne (Get-FileHash -LiteralPath (Join-Path $Stage 'host.json')).Hash.ToLowerInvariant()) {
    throw 'Candidate has not completed preparation for this configuration'
}
if (-not $CIReceiptHash -or (Get-FileHash -LiteralPath (Join-Path $Stage 'ci.json')).Hash.ToLowerInvariant() -ne $CIReceiptHash) {
    throw 'Exact-commit CI receipt required for activation'
}
$ci = Get-Content -LiteralPath (Join-Path $Stage 'ci.json') -Raw | ConvertFrom-Json
$age = ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$ci.verified_at)
if ($ci.commit -ne $config.git_commit -or $age -lt -30 -or $age -gt 900) { throw 'CI receipt is stale or belongs to another commit' }
if ($Phase -eq 'ResumePractice') {
    # Called only after ship verifies the new dashboard through the viewing PC.
    # Never roll back a running release in response to an uncertain start.
    $saved = Join-Path $Stage 'practice-stopped.json'
    if (!(Test-Path -LiteralPath $saved) -or !(Get-Content -Raw -LiteralPath $saved | ConvertFrom-Json)) {
        '{"status":"no eligible handoff"}'
        return
    }
    if ((Test-Path -LiteralPath (Join-Path $Stage 'practice-attempt.json')) -or
        (Test-Path -LiteralPath (Join-Path $release 'frontend\dashboard.json')) -or
        $task.Actions[0].WorkingDirectory -ine $release -or $task.Settings.Priority -ne 4) {
        throw 'Practice continuation already attempted or serving task changed'
    }
    Invoke-ReleaseTool $python $tool 'verify' $Stage
    Invoke-ReleaseTool $python $tool 'health' $Stage
    $parent = Split-Path $runtime
    $pin = Join-Path $parent 'practice-scope.sha256'
    $nonce = [guid]::NewGuid().ToString('N')
    $handoff = Join-Path $parent "practice-deployment-$nonce.json"
    # The service can read the pin but cannot create or replace files in its
    # parent. Keep the independent admin receipts out of the writable runtime.
    [IO.File]::Copy($saved, $handoff, $false)
    try {
        Set-Acl -LiteralPath $handoff -AclObject (Get-Acl -LiteralPath $pin)
        & $python -B $tool resume-practice --stage $Stage --nonce $nonce
        if ($LASTEXITCODE -ne 0) { throw 'Practice continuation unconfirmed. Inspect the active run before any action.' }
    } finally { Remove-Item -LiteralPath $handoff }
    return
}
$preflightArgs = @('--previous', '--record')
$recoverMarket = [bool]$ci.PSObject.Properties['market_session_recovery_commit']
if ($recoverMarket) {
    if ($ci.market_session_recovery_commit -cne $config.git_commit) { throw 'Market-session recovery belongs to another commit' }
    $preflightArgs += '--recover-market-session'
}
if ($ci.PSObject.Properties['research_gap_commit']) {
    if ($ci.research_gap_commit -cne $config.git_commit) { throw 'Research approval does not match the candidate' }
    $preflightArgs += @('--research-gap-commit', $config.git_commit)
}
Invoke-ReleaseTool $python $tool 'verify' $Stage
. (Join-Path $release 'scripts\install-windows-startup-task.ps1') -FunctionsOnly
$identity = Resolve-LocalServiceUser $task.Principal.UserId
Invoke-TimedReleaseStep 'validate-acl' { Assert-HardenedDeployment $release $runtime (Join-Path $release 'backend\.env') $python $identity.Sid }
$sidecars = @{}
foreach ($sidecar in @(Get-ScheduledTask | Where-Object { $_.TaskName -like 'TopSignal *' -and $_.TaskName -ne $taskName })) {
    $sidecars[$sidecar.TaskName] = Export-ScheduledTask -TaskName $sidecar.TaskName
}
$recorders = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'record_market_depth.py' } | Select-Object ProcessId,CreationDate)
if (-not $recorders.Count) { throw 'Independent recorder is not running' }
$credential = & $config.credential_script
if ($credential -isnot [Management.Automation.PSCredential] -or $credential.UserName -ine $identity.CanonicalName) {
    throw 'Credential helper must return only the expected limited service credential'
}
$oldAction = $task.Actions[0]
$newAction = New-ScheduledTaskAction -Execute $oldAction.Execute -Argument $oldAction.Arguments.Replace($previous, $release) -WorkingDirectory $release
Export-ScheduledTask -TaskName $taskName | Set-Content -LiteralPath (Join-Path $Stage 'task-before.xml')
$marker = 'TopSignal release ' + $config.release_id + ' ' + [guid]::NewGuid().ToString()
[IO.File]::WriteAllText((Join-Path $Stage 'owned-stop.txt'), $marker)
function Start-Action($Action, [string]$Name) {
    Assert-OwnedStop $runtime $marker
    Set-ScheduledTask -TaskName $taskName -Action $Action -User $credential.UserName -Password $credential.GetNetworkCredential().Password | Out-Null
    Remove-OwnedStop $runtime $marker
    Enable-ScheduledTask -TaskName $taskName | Out-Null
    Start-ScheduledTask -TaskName $taskName
    Log "$Name started."
}
function Assert-Sidecars {
    foreach ($name in $sidecars.Keys) {
        if ((Export-ScheduledTask -TaskName $name) -ne $sidecars[$name]) { throw "Sidecar changed: $name" }
    }
    $after = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'record_market_depth.py' } | Select-Object ProcessId,CreationDate)
    if (Compare-Object $recorders $after -Property ProcessId,CreationDate) { throw 'Independent recorder changed' }
}
try {
    $watchRoot = Join-Path (Split-Path $runtime) 'tools\recovery-watch'
    Invoke-ReleaseSwitch -WatchRoot $watchRoot -Revision $config.git_commit -Preflight {
        Invoke-ReleaseTool $python $tool 'check-app' $Stage
        Invoke-ReleaseTool $previousPython $tool 'gate' $Stage $preflightArgs
        Log 'Broker flat, runner configuration recorded; requesting graceful switch.'
    } -Stop {
        Invoke-TimedReleaseStep 'graceful-stop' { Request-GracefulStop $runtime $marker $taskName }
    } -PostStop {
        Invoke-ReleaseTool $python $tool 'gate' $Stage
        if ($recoverMarket) {
            Invoke-ReleaseTool $python $tool 'recover-market' $Stage
            Invoke-ReleaseTool $python $tool 'gate' $Stage
        }
        Invoke-ReleaseTool $python $tool 'verify' $Stage
    } -StartCandidate {
        Start-Action $newAction 'Candidate'
    } -VerifyCandidate {
        Wait-ReleaseHealth { Invoke-ReleaseTool $python $tool 'health' $Stage }
        Invoke-ReleaseTool $python $tool 'gate' $Stage @('--allow-exposure', '--allow-restart-disarm')
        Assert-Sidecars
        Invoke-ReleaseTool $python $tool 'verify-recording' $Stage
        Assert-Sidecars
        Invoke-ReleaseTool $python $tool 'health' $Stage
        Log 'Candidate frontend, API, worker, broker configuration and sidecars verified.'
    } -CanRollback {
        Invoke-ReleaseTool $python $tool 'verify' $Stage
        Invoke-ReleaseTool $python $tool 'gate' $Stage @('--allow-restart-disarm')
    } -StopCandidate {
        if (-not (Test-Path -LiteralPath (Join-Path $runtime 'STOP'))) { Request-GracefulStop $runtime $marker $taskName }
        else { Assert-OwnedStop $runtime $marker }
    } -RestorePrevious {
        Start-Action $oldAction 'Previous release'
    } -VerifyPrevious {
        Wait-ReleaseHealth { Invoke-ReleaseTool $previousPython $tool 'health' $Stage @('--previous') }
        Invoke-ReleaseTool $previousPython $tool 'gate' $Stage @('--previous', '--allow-exposure', '--allow-restart-disarm')
        Assert-Sidecars
    }
    Export-ScheduledTask -TaskName $taskName | Set-Content -LiteralPath (Join-Path $Stage 'task-after.xml')
    Log 'Release complete.'
} finally { $credential = $null }
} finally { $guard.Dispose() }
