[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupFile,
    [string]$DatabaseUrl = "",
    [string]$InstallRoot = "D:\DineOS",
    [string]$PgBin = "",
    [switch]$Replace
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Find-PgBin([string]$Requested) {
    if ($Requested) {
        if (-not (Test-Path (Join-Path $Requested "pg_restore.exe"))) {
            throw "pg_restore.exe was not found in $Requested"
        }
        return $Requested
    }
    $command = Get-Command pg_restore.exe -ErrorAction SilentlyContinue
    if ($command) { return (Split-Path $command.Source -Parent) }
    foreach ($version in 18, 17, 16, 15, 14, 13) {
        $candidate = "C:\Program Files\PostgreSQL\$version\bin"
        if (Test-Path (Join-Path $candidate "pg_restore.exe")) { return $candidate }
    }
    throw "PostgreSQL bin directory not found. Pass -PgBin 'C:\Program Files\PostgreSQL\16\bin'."
}

function Get-DotEnvValue([string]$Path, [string]$Key) {
    if (-not (Test-Path $Path)) { return "" }
    $line = Get-Content $Path | Where-Object {
        $_ -match "^\s*$([regex]::Escape($Key))\s*="
    } | Select-Object -Last 1
    if (-not $line) { return "" }
    $value = $line.Substring($line.IndexOf("=") + 1).Trim()
    if (($value.StartsWith('"') -and $value.EndsWith('"')) -or
        ($value.StartsWith("'") -and $value.EndsWith("'"))) {
        $value = $value.Substring(1, $value.Length - 2)
    }
    return $value
}

if (-not (Test-Path $BackupFile)) {
    throw "Backup file not found: $BackupFile"
}
if (-not $DatabaseUrl) {
    $DatabaseUrl = Get-DotEnvValue (Join-Path $InstallRoot ".env") "DATABASE_URL"
}
if (-not $DatabaseUrl) {
    throw "DATABASE_URL was not supplied and was not found in $InstallRoot\.env"
}

$checksumFile = "$BackupFile.sha256"
if (Test-Path $checksumFile) {
    $expected = (Get-Content $checksumFile -Raw).Trim().Split(" ")[0]
    $actual = (Get-FileHash -Algorithm SHA256 -Path $BackupFile).Hash
    if ($expected -ne $actual) {
        throw "Checksum mismatch. The backup file may be corrupted or incomplete."
    }
    Write-Host "Checksum verified."
}

$bin = Find-PgBin $PgBin
$pgRestore = Join-Path $bin "pg_restore.exe"
$psql = Join-Path $bin "psql.exe"

$countText = (& $psql "--dbname=$DatabaseUrl" "--tuples-only" "--no-align" "--command=SELECT count(*) FROM information_schema.tables WHERE table_schema='public';" | Select-Object -Last 1)
if ($LASTEXITCODE -ne 0) {
    throw "Could not connect to the target database. Create it first and check DATABASE_URL."
}
$tableCount = 0
[void][int]::TryParse($countText.Trim(), [ref]$tableCount)
if ($tableCount -gt 0 -and -not $Replace) {
    throw "Target database already has $tableCount table(s). Use -Replace to overwrite it, or choose an empty database."
}

Write-Host "Restoring DineOS database..."
$restoreArgs = @(
    "--dbname=$DatabaseUrl",
    "--no-owner",
    "--no-privileges",
    "--exit-on-error"
)
if ($Replace) {
    $restoreArgs += @("--clean", "--if-exists")
}
$restoreArgs += $BackupFile
& $pgRestore @restoreArgs
if ($LASTEXITCODE -ne 0) {
    throw "pg_restore failed. Use the same or a newer PostgreSQL major version on this device."
}

Write-Host ""
Write-Host "Restore complete. Applied migration history in the backup:"
& $psql "--dbname=$DatabaseUrl" "--tuples-only" "--no-align" "--command=SELECT version FROM schema_migrations ORDER BY version;"
Write-Host ""
Write-Host "Start DineOS normally. Startup will only apply migrations that are"
Write-Host "newer than the restored schema_migrations history."