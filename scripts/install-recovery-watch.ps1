[CmdletBinding()]
param(
    [Parameter(Mandatory)][PSCredential]$Credential,
    [Parameter(Mandatory)][string]$Email
)
$ErrorActionPreference='Stop'
$name='TopSignal Recovery Watch'
$root='C:\ProgramData\TopSignal\tools\recovery-watch'
$service=Get-ScheduledTask -TaskName 'TopSignal Personal Device'
$backup=Get-ScheduledTask -TaskName 'TopSignal Execution Backup'
$identity=$service.Principal.UserId
$acct=Get-LocalUser -Name $identity.Split('\')[-1]
if (!$acct.Enabled -or $acct.Name -ine 'TopSignalSvc' -or
    $Credential.UserName.Split('\')[-1] -ine $acct.Name -or
    $backup.Principal.UserId -ine $identity) {throw 'Expected limited TopSignal service identity'}
if (Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object {$_.SID -eq $acct.SID}) {throw 'Administrator refused'}
if ($Email -cnotmatch '^[a-zA-Z0-9._+-]+@gmail\.com$') {throw 'One Gmail recipient required'}
if ((Test-Path -LiteralPath $root) -or (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) {
    throw 'Monitor already installed or incomplete. Inspect before proceeding.'
}
$release=$service.Actions[0].WorkingDirectory
if ((Split-Path $PSScriptRoot) -ine $release) {throw 'Run the verified serving release installer'}
$python=$backup.Actions[0].Execute
$cfg=Join-Path (Split-Path $backup.Actions[0].WorkingDirectory) 'execution-backup.json'
$protected=Get-Content -Raw -LiteralPath $cfg | ConvertFrom-Json
$config=@{
    cache='D:\TopSignal\data\databento'
    recorder_status='C:\ProgramData\TopSignal\runtime\depth-recorder\status.json'
    execution_status=$protected.status_file
    database_env_file=$protected.database_env_file
    email=$Email
}
foreach ($path in @($python,$config.cache,$config.recorder_status,$config.database_env_file)) {
    if (!(Test-Path -LiteralPath $path)) {throw 'Missing monitor prerequisite'}
}
$null=New-Item -ItemType Directory -Path $root
$sid='*'+$acct.SID.Value
& icacls.exe $root /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' ($sid+':(OI)(CI)RX') | Out-Null
if ($LASTEXITCODE) {throw 'Monitor root ACL failed'}
$state=Join-Path $root 'state'
$null=New-Item -Path $state -ItemType Directory
& icacls.exe $state /grant:r ($sid+':(OI)(CI)M') | Out-Null
if ($LASTEXITCODE) {throw 'Monitor state ACL failed'}
foreach ($file in @('tools/recovery_watch.py','tools/recovery_host.py','tools/storage_backup_crypto.py',
                    'tools/backup_execution_database.py','app/database_security.py','app/services/trading_day.py')) {
    $src=Join-Path $release "backend/$file"
    $dst=Join-Path $root "backend/$file"
    $null=New-Item -ItemType Directory -Path (Split-Path $dst) -Force
    [IO.File]::Copy($src,$dst)
    if ((Get-FileHash -LiteralPath $src).Hash -ne (Get-FileHash -LiteralPath $dst).Hash) {throw 'Copy verification failed'}
}
$config | ConvertTo-Json | Set-Content -LiteralPath "$root\host.json" -Encoding Ascii
if (![Diagnostics.EventLog]::SourceExists($name)) {New-EventLog -LogName Application -Source $name}
$runner=Join-Path $root 'backend\tools\recovery_host.py'
$action=New-ScheduledTaskAction -Execute $python -Argument ('-I -B "{0}" run' -f $runner) -WorkingDirectory $root
$boot=New-ScheduledTaskTrigger -AtStartup
$boot.Delay='PT30S'
$watch=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings=New-ScheduledTaskSettingsSet -Priority 7 -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
$principal=New-ScheduledTaskPrincipal -UserId $identity -LogonType Password -RunLevel Limited
$task=New-ScheduledTask -Action $action -Trigger @($boot,$watch) -Settings $settings -Principal $principal -Description 'Read-only TopSignal host health and incident delivery'
Register-ScheduledTask -TaskName $name -InputObject $task -User $identity -Password $Credential.GetNetworkCredential().Password | Out-Null
$installed=Get-ScheduledTask -TaskName $name
if ($installed.Settings.Priority -ne 7 -or $installed.Principal.RunLevel.ToString() -ne 'Limited') {throw 'Monitor identity or priority mismatch'}
Start-ScheduledTask -TaskName $name
