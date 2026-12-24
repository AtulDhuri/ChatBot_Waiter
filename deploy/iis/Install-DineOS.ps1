[CmdletBinding()]
param(
    [string]$InstallRoot = "D:\DineOS",
    [string]$PackageRoot = $PSScriptRoot,
    [Parameter(Mandatory = $true)]
    [string]$DatabaseUrl,
    [string]$CustomerHost = "customer.dineos.local",
    [string]$KitchenHost = "kitchen.dineos.local",
    [string]$ManagerHost = "manager.dineos.local",
    [string]$WaiterHost = "waiter.dineos.local",
    [switch]$UseHttps,
    [string]$CertificateThumbprint = "",
    [switch]$SkipIis,
    [switch]$SkipMigrations,
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function New-Secret {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return [Convert]::ToBase64String($bytes)
}

function Copy-Tree([string]$Source, [string]$Destination) {
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    & robocopy $Source $Destination /E /XD __pycache__ .git /XF *.pyc *.pyo | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "Failed to copy $Source to $Destination (robocopy exit $LASTEXITCODE)."
    }
}

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

$payload = Join-Path $PackageRoot "payload"
$wheelhouse = Join-Path $PackageRoot "wheelhouse"

if (-not (Test-Path (Join-Path $payload "app"))) {
    throw "Package payload not found at $payload. Run New-OfflinePackage.ps1 first."
}
if (-not $SkipIis -and -not (Test-Administrator)) {
    throw "Run this installer as Administrator to create IIS sites." 
}
if ($UseHttps -and -not $SkipIis -and -not $CertificateThumbprint) {
    throw "-CertificateThumbprint is required when -UseHttps is used with IIS."
}

Write-Step "Copying application files to $InstallRoot"
New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
Copy-Tree $payload $InstallRoot
Copy-Item (Join-Path $InstallRoot "deploy\iis\run-module.cmd") (Join-Path $InstallRoot "run-module.cmd") -Force
$runModulePath = Join-Path $InstallRoot "run-module.cmd"
(Get-Content $runModulePath -Raw).Replace(
    'set "DINEOS_ROOT=D:\DineOS"',
    "set `"DINEOS_ROOT=$InstallRoot`""
) | Set-Content $runModulePath -Encoding ASCII

$venvPython = Join-Path $InstallRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Step "Creating Python 3.13 virtual environment"
    & py -3.13 -m venv (Join-Path $InstallRoot ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Could not create the Python 3.13 virtual environment." }
}

Write-Step "Installing Python dependencies from the offline wheelhouse"
& $venvPython -m pip install --no-index --find-links=$wheelhouse -r (Join-Path $InstallRoot "requirements-local.txt")
if ($LASTEXITCODE -ne 0) { throw "Offline Python dependency installation failed." }

$envPath = Join-Path $InstallRoot ".env"
if ((Test-Path $envPath) -and -not $Force) {
    Write-Step "Keeping existing $envPath"
} else {
    Write-Step "Writing production .env"
    $scheme = "http"
    $secure = "false"
    if ($UseHttps) {
        $scheme = "https"
        $secure = "true"
    }
    $cors = "${scheme}://${CustomerHost},${scheme}://${KitchenHost},${scheme}://${ManagerHost},${scheme}://${WaiterHost}"
    $envContent = @"
APP_ENV=production
APP_NAME=DineOS
RESTAURANT_NAME=Your Restaurant
CURRENCY=INR
DATABASE_URL=$DatabaseUrl
DB_AUTO_MIGRATE=true
DB_STARTUP_CHECK=true
SESSION_SECRET=$(New-Secret)
AUTH_JWT_SECRET=$(New-Secret)
AUTH_COOKIE_SECURE=$secure
AUTH_TOKEN_TTL_SECONDS=3600
CORS_ORIGINS=$cors
REALTIME_MODE=postgres
SUPABASE_URL=
SUPABASE_ANON_KEY=
SUPABASE_JWT_SECRET=
OPENAI_API_KEY=
ONLINE_PAYMENTS_ENABLED=false
RAZORPAY_KEY_ID=
RAZORPAY_KEY_SECRET=
RAZORPAY_WEBHOOK_SECRET=
UPI_VPA=
UPI_PAYEE_NAME=
UPI_CURRENCY=INR
LOG_LEVEL=INFO
LOG_JSON=true
SUBSCRIPTION_TRIAL_DAYS=0
SUBSCRIPTION_GRACE_DAYS=3
SUBSCRIPTION_TIMEZONE=Asia/Kolkata
SUBSCRIPTION_ADMIN_KEY=$(New-Secret)
SUBSCRIPTION_ADMIN_LOGIN_WHEN_EXPIRED=true
TAX_STATE=MH
MH_FOOD=5
MH_BEVERAGE=18
MH_ALCOHOL=18
TAX_EXEMPT=false
TAX_EXEMPT_KINDS=
"@
    Set-Content -Path $envPath -Value $envContent -Encoding UTF8
}

$modules = @(
    @{ Name = "customer"; Host = $CustomerHost; Site = "DineOS-Customer"; Pool = "DineOS-Customer" },
    @{ Name = "kitchen";  Host = $KitchenHost;  Site = "DineOS-Kitchen";  Pool = "DineOS-Kitchen" },
    @{ Name = "manager";  Host = $ManagerHost;  Site = "DineOS-Manager";  Pool = "DineOS-Manager" },
    @{ Name = "waiter";   Host = $WaiterHost;   Site = "DineOS-Waiter";   Pool = "DineOS-Waiter" }
)

Write-Step "Preparing module site and log directories"
foreach ($module in $modules) {
    $siteDir = Join-Path $InstallRoot "sites\$($module.Name)"
    $logDir = Join-Path $InstallRoot "logs\$($module.Name)"
    New-Item -ItemType Directory -Force -Path $siteDir, $logDir | Out-Null
    Copy-Item (Join-Path $InstallRoot "deploy\iis\$($module.Name)\web.config") (Join-Path $siteDir "web.config") -Force
    Copy-Item (Join-Path $InstallRoot "deploy\iis\app_offline.htm.sample") (Join-Path $siteDir "app_offline.htm.sample") -Force
    $escapedRoot = [System.Security.SecurityElement]::Escape($InstallRoot)
    $siteConfig = Join-Path $siteDir "web.config"
    (Get-Content $siteConfig -Raw).Replace("D:\DineOS", $escapedRoot) | Set-Content $siteConfig -Encoding UTF8
}

if (-not $SkipMigrations) {
    Write-Step "Applying versioned database migrations"
    Push-Location $InstallRoot
    try {
        $env:DATABASE_URL = $DatabaseUrl
        & $venvPython -m scripts.migrate up
        if ($LASTEXITCODE -ne 0) { throw "Database migration failed." }
    } finally {
        Pop-Location
    }
}

if (-not $SkipIis) {
    Import-Module WebAdministration -ErrorAction Stop

    foreach ($module in $modules) {
        if ((Test-Path "IIS:\AppPools\$($module.Pool)") -or (Test-Path "IIS:\Sites\$($module.Site)")) {
            throw "IIS site or app pool $($module.Site) already exists. Remove it manually or use different names."
        }
    }

    if ($UseHttps) {
        if (-not (Test-Path "Cert:\LocalMachine\My\$CertificateThumbprint")) {
            throw "Certificate $CertificateThumbprint was not found in LocalMachine\My."
        }
    }

    foreach ($module in $modules) {
        Write-Step "Creating IIS site $($module.Site)"
        $siteDir = Join-Path $InstallRoot "sites\$($module.Name)"
        $logDir = Join-Path $InstallRoot "logs\$($module.Name)"
        $pool = $module.Pool

        New-WebAppPool -Name $pool | Out-Null
        Set-ItemProperty "IIS:\AppPools\$pool" -Name managedRuntimeVersion -Value ""
        Set-ItemProperty "IIS:\AppPools\$pool" -Name startMode -Value "AlwaysRunning"
        Set-ItemProperty "IIS:\AppPools\$pool" -Name processModel.idleTimeout -Value ([TimeSpan]::Zero)
        Set-ItemProperty "IIS:\AppPools\$pool" -Name recycling.periodicRestart.time -Value ([TimeSpan]::Zero)

        New-Website -Name $module.Site -PhysicalPath $siteDir -ApplicationPool $pool -HostHeader $module.Host -Port 80 | Out-Null

        if ($UseHttps) {
            New-WebBinding -Name $module.Site -Protocol https -Port 443 -HostHeader $module.Host -SslFlags 1 | Out-Null
            $sslPath = "IIS:\SslBindings\0.0.0.0!443!$($module.Host)"
            if (-not (Test-Path $sslPath)) {
                New-Item -Path $sslPath -Thumbprint $CertificateThumbprint -SSLFlags 1 | Out-Null
            }
        }

        # Each app pool can read the application and write only its own logs.
        & icacls $InstallRoot /grant "IIS AppPool\${pool}:(OI)(CI)RX" /T | Out-Null
        & icacls $logDir /grant "IIS AppPool\${pool}:(OI)(CI)M" | Out-Null

        Start-Website -Name $module.Site | Out-Null
    }
}

Write-Step "DineOS offline IIS installation complete"
$scheme = "http"
if ($UseHttps) { $scheme = "https" }
Write-Host ""
Write-Host "Customer: ${scheme}://${CustomerHost}/"
Write-Host "Kitchen:  ${scheme}://${KitchenHost}/kitchen.html"
Write-Host "Manager:  ${scheme}://${ManagerHost}/manager.html"
Write-Host "Waiter:   ${scheme}://${WaiterHost}/waiter.html"
Write-Host ""
Write-Host "Readiness checks:"
Write-Host "  ${scheme}://${CustomerHost}/health/ready"
Write-Host "  ${scheme}://${KitchenHost}/health/ready"
Write-Host "  ${scheme}://${ManagerHost}/health/ready"
Write-Host "  ${scheme}://${WaiterHost}/health/ready"