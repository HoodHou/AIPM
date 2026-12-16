<#
.SYNOPSIS
  Show, register or remove the two scheduled tasks a Windows team server needs (see docs/deployment.md):
    AIPM-HUB         starts the platform when this account signs in, and again within 5 minutes whenever it stops
    AIPM-HUB backup  backs the platform up every day
  Without -Apply or -Remove nothing is changed: it only shows what would be registered.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\windows-tasks.ps1
  powershell -ExecutionPolicy Bypass -File deploy\windows-tasks.ps1 -Apply
  powershell -ExecutionPolicy Bypass -File deploy\windows-tasks.ps1 -Remove

.NOTES
  Both tasks run as the account that registers them, only while it is signed in, because Docker Desktop
  (which runs the database) only runs in a signed-in session. Keep this account signed in on the server.
#>
param(
    [switch]$Apply,
    [switch]$Remove,
    [string]$BackupAt = '03:30'
)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
$user = "$env:USERDOMAIN\$env:USERNAME"
$platformName = 'AIPM-HUB'
$backupName = 'AIPM-HUB backup'

if ($Remove) {
    foreach ($name in @($platformName, $backupName)) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $name
            Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Write-Output "Removed: $name"
        }
    }
    return
}

if (-not (Test-Path $pythonw)) {
    throw "Not found: $pythonw (create the virtual environment first, see docs/deployment.md)"
}

$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

# Sign-in starts the platform; repeating every 5 minutes starts it again if it has stopped. While it runs,
# IgnoreNew makes the repetitions do nothing.
$signIn = New-ScheduledTaskTrigger -AtLogOn -User $user
$signIn.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)).Repetition
$platform = @{
    TaskName    = $platformName
    Description = 'AIPM Hub platform (python -m hub.local). Log: .local\logs\platform.log'
    Action      = New-ScheduledTaskAction -Execute $pythonw -Argument '-m hub.local --log-file .local\logs\platform.log' -WorkingDirectory $root
    Trigger     = $signIn
    Principal   = $principal
    Settings    = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
}

$backup = @{
    TaskName    = $backupName
    Description = 'Daily backup of the AIPM Hub platform (python -m scripts.backup). Log: .local\logs\backup.log'
    Action      = New-ScheduledTaskAction -Execute $pythonw -Argument '-m scripts.backup --log-file .local\logs\backup.log' -WorkingDirectory $root
    Trigger     = New-ScheduledTaskTrigger -Daily -At $BackupAt
    Principal   = $principal
    Settings    = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
}

foreach ($task in @($platform, $backup)) {
    $trigger = $task.Trigger
    $when = if ($trigger.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger') {
        "at sign-in of $user, repeating every $($trigger.Repetition.Interval)"
    } else {
        "daily at $BackupAt"
    }
    Write-Output "$($task.TaskName): $($task.Action.Execute) $($task.Action.Arguments)"
    Write-Output "    in $($task.Action.WorkingDirectory), $when, as $user"
}

if (-not $Apply) {
    Write-Output 'Nothing registered. Run again with -Apply to register these tasks.'
    return
}
Register-ScheduledTask @platform -Force | Out-Null
Register-ScheduledTask @backup -Force | Out-Null
Write-Output "Registered. Start the platform now with: Start-ScheduledTask -TaskName '$platformName'"
