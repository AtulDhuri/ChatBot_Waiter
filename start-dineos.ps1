# Starts DineOS on the local network:
#   powershell -ExecutionPolicy Bypass -File d:\CHATBOT-WAITER\start-dineos.ps1
# Guests (QR codes) use HTTP on 8000. Staff use HTTPS on 8443, because the
# login cookie is only sent over HTTPS. Press Ctrl+C to stop both.
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

# The address this PC uses to reach the network.
$ip = (Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway } |
    Select-Object -First 1).IPv4Address.IPAddress
if (-not $ip) { $ip = "127.0.0.1" }

& $python -c "import sys, ipaddress; from cryptography import x509; c = x509.load_pem_x509_certificate(open('certs/dev-cert.pem','rb').read()); ips = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress); sys.exit(0 if ipaddress.ip_address(sys.argv[1]) in ips else 1)" $ip
if ($LASTEXITCODE) {
    Write-Warning "The HTTPS certificate does not cover this PC's address $ip."
    Write-Warning "Run: .venv\Scripts\python.exe scripts\make_dev_cert.py $ip"
}

Write-Host "Staff:  https://$($ip):8443/login.html"
Write-Host "Guests: http://$($ip):8000  (use this as the Base URL on the QR Codes page)"

$https = Start-Process $python -PassThru -NoNewWindow -ArgumentList `
    "-m uvicorn app.main:app --host 0.0.0.0 --port 8443 --ssl-keyfile certs\dev-key.pem --ssl-certfile certs\dev-cert.pem"
try {
    & $python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
}
finally {
    taskkill /PID $https.Id /T /F 2>$null | Out-Null
}
