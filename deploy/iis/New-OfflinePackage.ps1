[CmdletBinding()]
param(
    [string]$OutputRoot = "",
    [string]$PythonExe = "",
    [switch]$SkipDownloads,
    [switch]$SkipTests,
    [switch]$SkipZip
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Copy-Tree([string]$Source, [string]$Destination) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    & robocopy $Source $Destination /E /XD __pycache__ .git /XF *.pyc *.pyo | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "Failed to copy $Source to $Destination (robocopy exit $LASTEXITCODE)."
    }
}

function Invoke-Python([string[]]$PythonArgs) {
    if ($PythonExe) {
        & $PythonExe @PythonArgs
    } else {
        & py -3.13 @PythonArgs
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Python command failed: $($PythonArgs -join ' ')"
    }
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $PythonExe) {
    $venvPython = Join-Path $repo ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) { $PythonExe = $venvPython }
}
if (-not $OutputRoot) {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $OutputRoot = Join-Path (Split-Path $repo -Parent) "DineOS-Offline-$stamp"
}
$payload = Join-Path $OutputRoot "payload"
$wheelhouse = Join-Path $OutputRoot "wheelhouse"

Write-Step "Building frontend bundles"
Push-Location $repo
try {
    & npm ci
    if ($LASTEXITCODE -ne 0) { throw "npm ci failed." }
    & npm run build
    if ($LASTEXITCODE -ne 0) { throw "npm run build failed." }
    if (-not $SkipTests) {
        & npm test
        if ($LASTEXITCODE -ne 0) { throw "Frontend tests failed." }
    }
} finally {
    Pop-Location
}

Write-Step "Checking Python sources"
Invoke-Python @("-m", "compileall", "-q", "app", "scripts")
if (-not $SkipTests) {
    Invoke-Python @("-m", "pytest", "tests/test_kitchen_commands.py", "-q")
}

if (-not $SkipDownloads) {
    Write-Step "Downloading Python wheels for offline installation"
    New-Item -ItemType Directory -Force -Path $wheelhouse | Out-Null
    Invoke-Python @(
        "-m", "pip", "download",
        "-r", (Join-Path $repo "requirements-local.txt"),
        "-d", $wheelhouse
    )
} elseif (-not (Test-Path $wheelhouse)) {
    throw "-SkipDownloads requires an existing wheelhouse at $wheelhouse"
}

Write-Step "Assembling offline payload"
foreach ($dir in @("app", "static", "scripts", "migrations", "deploy")) {
    Copy-Tree (Join-Path $repo $dir) (Join-Path $payload $dir)
}
Copy-Item (Join-Path $repo "requirements-local.txt") (Join-Path $payload "requirements-local.txt") -Force
Copy-Item (Join-Path $repo ".env.example") (Join-Path $payload ".env.example") -Force
Copy-Item (Join-Path $repo "README.md") (Join-Path $payload "README.md") -Force
Copy-Item (Join-Path $repo "deploy\iis\Install-DineOS.ps1") (Join-Path $OutputRoot "Install-DineOS.ps1") -Force
Copy-Item (Join-Path $repo "deploy\iis\New-OfflinePackage.ps1") (Join-Path $OutputRoot "New-OfflinePackage.ps1") -Force
Copy-Item (Join-Path $repo "deploy\iis\Export-DineOSDatabase.ps1") (Join-Path $OutputRoot "Export-DineOSDatabase.ps1") -Force
Copy-Item (Join-Path $repo "deploy\iis\Import-DineOSDatabase.ps1") (Join-Path $OutputRoot "Import-DineOSDatabase.ps1") -Force

$commit = "unknown"
try { $commit = (& git -C $repo rev-parse --short HEAD).Trim() } catch { }
$version = @"
DineOS offline package
Built: $(Get-Date -Format "yyyy-MM-dd HH:mm:ss")
Commit: $commit
Python: 3.13
"@
Set-Content -Path (Join-Path $OutputRoot "VERSION.txt") -Value $version -Encoding UTF8

if (-not $SkipZip) {
    Write-Step "Creating ZIP archive"
    $zipPath = "$OutputRoot.zip"
    if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
    Compress-Archive -Path (Join-Path $OutputRoot "*") -DestinationPath $zipPath
    Write-Host "Package: $zipPath"
} else {
    Write-Host "Package folder: $OutputRoot"
}