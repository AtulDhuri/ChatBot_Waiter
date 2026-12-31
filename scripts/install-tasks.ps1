# Registers two scheduled tasks for the current Windows user (no admin needed):
#   DineOS App     starts the app at sign-in, restarting it if it fails
#   DineOS Backup  backs up the database daily at 15:00, or as soon as possible
#                  afterwards if the PC was off
# Remove them with:  Unregister-ScheduledTask -TaskName "DineOS *" -Confirm:$false
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$user = "$env:USERDOMAIN\$env:USERNAME"
$logs = Join-Path $env:USERPROFILE "DineOS-logs"
New-Item -ItemType Directory -Force $logs | Out-Null
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive

$app = New-ScheduledTaskAction -Execute "cmd.exe" -WorkingDirectory $root -Argument `
    "/c powershell -NoProfile -ExecutionPolicy Bypass -File `"$root\start-dineos.ps1`" >> `"$logs\dineos.log`" 2>&1"
$appSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
# The delay gives PostgreSQL and the network time to come up.
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger.Delay = "PT30S"
Register-ScheduledTask -TaskName "DineOS App" -Action $app -Trigger $trigger `
    -Settings $appSettings -Principal $principal -Force | Out-Null

$backup = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $root -Argument `
    "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\scripts\backup-dineos.ps1`""
$backupSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "DineOS Backup" -Action $backup `
    -Trigger (New-ScheduledTaskTrigger -Daily -At "15:00") `
    -Settings $backupSettings -Principal $principal -Force | Out-Null

Get-ScheduledTask -TaskName "DineOS *" | Select-Object TaskName, State
