# Daily database backup. Keeps 45 days in %USERPROFILE%\DineOS-backups.
# Restore into an EMPTY database:
#   pg_restore -h 127.0.0.1 -U <user> -d <new database> <file>
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$dir = Join-Path $env:USERPROFILE "DineOS-backups"
New-Item -ItemType Directory -Force $dir | Out-Null

$pgDump = Get-ChildItem "C:\Program Files\PostgreSQL\*\bin\pg_dump.exe" |
    Sort-Object { [int]$_.Directory.Parent.Name } | Select-Object -Last 1
if (-not $pgDump) { throw "pg_dump.exe not found." }

$line = Get-Content .env | Where-Object { $_ -match '^\s*DATABASE_URL\s*=' } | Select-Object -Last 1
if (-not $line) { throw "DATABASE_URL is not set in .env." }
$url = ($line -replace '^\s*DATABASE_URL\s*=\s*', '').Trim().Trim('"', "'") -replace '\+asyncpg', ''

$file = Join-Path $dir ("dineos-{0}.dump" -f (Get-Date -Format "yyyyMMdd-HHmmss"))
& $pgDump.FullName -Fc -f "$file.part" -d $url
if ($LASTEXITCODE) {
    Remove-Item "$file.part" -ErrorAction SilentlyContinue
    Add-Content (Join-Path $dir "backup.log") "$(Get-Date -Format s) FAILED"
    exit 1
}
Move-Item "$file.part" $file

# Prune only after a good backup.
Get-ChildItem $dir -Filter "dineos-*.dump" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-45) } | Remove-Item
Add-Content (Join-Path $dir "backup.log") "$(Get-Date -Format s) OK $file"
