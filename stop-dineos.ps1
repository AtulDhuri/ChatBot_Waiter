# Stops the app started by start-dineos.ps1 or the "DineOS App" task.
# (Ending the task alone leaves the server processes running.)
Stop-ScheduledTask -TaskName "DineOS App" -ErrorAction SilentlyContinue
$servers = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match 'uvicorn app\.main:app .*--port (8000|8443)\b' }
foreach ($server in $servers) {
    Stop-Process -Id $server.ProcessId -Force -ErrorAction SilentlyContinue
}
Write-Host "DineOS stopped."
