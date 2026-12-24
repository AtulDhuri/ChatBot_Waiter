[CmdletBinding()]
param(
    [string]$InstallRoot = "D:\DineOS",
    [string]$OutputDir = "D:\DineOS-Transfer",
    [string]$DatabaseUrl = "",
    [string]$PgBin = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Find-PgBin([string]$Requested) {
    if ($Requested) {
        if (-not (Test-Path (Join-Path $Requested "pg_dump.exe"))) {
            throw "pg_dump.exe was not found in $Requested"
        }
        return $Requested
    }
    $command = Get-Command pg_dump.exe -ErrorAction SilentlyContinue
    if ($command) { return (Split-Path $command.Source -Parent) }
    foreach ($version in 18, 17, 16, 15, 14, 13) {
        $candidate = "C:\Program Files\PostgreSQL\$version\bin"
        if (Test-Path (Join-Path $candidate "pg_dump.exe")) { return $candidate }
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

$bin = Find-PgBin $PgBin
$pgDump = Join-Path $bin "pg_dump.exe"
if (-not $DatabaseUrl) {
    $DatabaseUrl = Get-DotEnvValue (Join-Path $InstallRoot ".env") "DATABASE_URL"
}
if (-not $DatabaseUrl) {
    throw "DATABASE_URL was not supplied and was not found in $InstallRoot\.env"
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$backup = Join-Path $OutputDir "dineos-$stamp.dump"

Write-Host "Exporting DineOS database (schema, data and migration history)..."
$dumpArgs = @(
    "--dbname=$DatabaseUrl",
    "--format=custom",
    "--no-owner",
    "--no-privileges",
    "--schema=public",
    "--no-publications",
    "--no-subscriptions",
    "--no-comments",
    "--file=$backup"
)
& $pgDump @dumpArgs
if ($LASTEXITCODE -ne 0) {
    throw "pg_dump failed. The target PostgreSQL major version should match or be newer."
}

$hash = Get-FileHash -Algorithm SHA256 -Path $backup
"$($hash.Hash)  $(Split-Path $backup -Leaf)" | Set-Content -Path "$backup.sha256" -Encoding ASCII
$info = @"
DineOS database export
Created: $(Get-Date -Format "yyyy-MM-dd HH:mm:ss")
Source: $env:COMPUTERNAME
pg_dump: $(& $pgDump --version)
"@
Set-Content -Path "$backup.info.txt" -Value $info -Encoding UTF8

Write-Host ""
Write-Host "Database export complete:"
Write-Host "  $backup"
Write-Host "  $backup.sha256"
Write-Host "  $backup.info.txt"
Write-Host ""
Write-Host "Copy these files to the other device. They contain restaurant data;"
Write-Host "store and transfer them securely."