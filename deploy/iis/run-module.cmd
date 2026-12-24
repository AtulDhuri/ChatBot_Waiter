@echo off
setlocal

REM IIS HttpPlatformHandler entry point for one DineOS module.
REM Usage from web.config: run-module.cmd customer 8011
set "DINEOS_ROOT=D:\DineOS"
set "MODULE=%~1"
set "DEFAULT_PORT=%~2"

if "%MODULE%"=="" (
    echo Module name is required: customer, kitchen or manager.
    exit /b 2
)
if "%HTTP_PLATFORM_PORT%"=="" set "HTTP_PLATFORM_PORT=%DEFAULT_PORT%"
if "%HTTP_PLATFORM_PORT%"=="" set "HTTP_PLATFORM_PORT=8000"

cd /d "%DINEOS_ROOT%"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONUNBUFFERED=1"

"%DINEOS_ROOT%\.venv\Scripts\python.exe" -m uvicorn "app.modules.%MODULE%.app:app" --app-dir "%DINEOS_ROOT%" --host 127.0.0.1 --port %HTTP_PLATFORM_PORT% --proxy-headers --forwarded-allow-ips=127.0.0.1

endlocal