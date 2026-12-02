[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$RemoteTarget,
    [Parameter(Mandatory = $true)][string]$KeyPath,
    [string]$InstallDirectory = (Join-Path ([Environment]::GetFolderPath('UserProfile')) '.ssh'),
    [string]$TaskName = 'TopSignal Host Connection',
    [ValidateRange(1,65535)][int]$FrontendPort = 4173,
    [ValidateRange(1,65535)][int]$ApiPort = 8000,
    [ValidateRange(1,65535)][int]$RemoteFrontendPort = 4173,
    [ValidateRange(1,65535)][int]$RemoteApiPort = 8000,
    [switch]$DoNotStart
)

$ErrorActionPreference = 'Stop'
function New-HostConnectionAction($InstallPath, $RemoteTarget, $KeyPath, $FrontendPort, $ApiPort, $RemoteFrontendPort, $RemoteApiPort) {
    $pythonw = Get-Command pythonw.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1 -ExpandProperty Path
    # A Windows PowerShell child can inherit a newer shell's module search path.
    Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1')
    if ((Get-AuthenticodeSignature -LiteralPath $pythonw).Status -ne 'Valid') {
        throw "The viewing-PC connection requires a signed installation of Python for Windows. Check $pythonw."
    }
    $launcherPath = Join-Path $InstallPath 'host-connection-launcher.py'
    $logPath = Join-Path $InstallPath 'peteamdpc-host-connection.log'
    $arguments = '-I -S "{0}" -RemoteTarget "{1}" -KeyPath "{2}" -LogPath "{3}"' -f $launcherPath, $RemoteTarget, $KeyPath, $logPath
    $arguments += " -FrontendPort $FrontendPort -ApiPort $ApiPort -RemoteFrontendPort $RemoteFrontendPort -RemoteApiPort $RemoteApiPort"
    New-ScheduledTaskAction -Execute $pythonw -Argument $arguments
}

$resolvedKey = (Resolve-Path -LiteralPath $KeyPath).Path
New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
$installPath = (Resolve-Path -LiteralPath $InstallDirectory).Path
$action = New-HostConnectionAction $installPath $RemoteTarget $resolvedKey $FrontendPort $ApiPort $RemoteFrontendPort $RemoteApiPort
foreach ($file in 'host-connection-launcher.py', 'maintain-host-connection.ps1', 'host-connection-job.ps1') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $installPath -Force
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# Independent fallback for a stopped task, including successful/control exits.
# IgnoreNew makes this a watchdog for a stopped task, never a periodic restart.
$watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($trigger, $watchdog) -Principal $principal -Settings $settings -Description 'Maintain the private connection to the hosted TopSignal backend and dashboard. Disable this task to keep it stopped.' -Force | Out-Null
if (-not $DoNotStart) { Start-ScheduledTask -TaskName $TaskName }
Write-Output "Private dashboard connection installed for this Windows user. Dashboard: http://127.0.0.1:$FrontendPort"
