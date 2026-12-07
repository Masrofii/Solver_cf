@echo off
title GoLogin Farm - Full Stack (Solver + Bot + Panel + Stock)
echo ============================================================
echo  GoLogin Farm - Full Running Stack
echo   - Turnstile solver   : http://127.0.0.1:6767
echo   - Admin bot + stock  : storage/stock bot (@Old_go_proxy_bot)
echo   - Seller panel       : http://localhost:8081/omar
echo   - Proxy gateway      : HTTP :10000 / SOCKS5 :1080
echo   - Auto-farm          : enabled on boot (resi rotation)
echo ============================================================
echo.

if exist ".venv\Scripts\python.exe" (
    set "PYTHON_CMD=.venv\Scripts\python.exe"
) else (
    set "PYTHON_CMD=python"
)

:loop
echo [%date% %time%] Watchdog cycle: ensuring solver + farm are alive...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0keep_alive.ps1"
timeout /t 30 /nobreak >nul
goto loop
