@echo off
title GoLogin Farm - Master Launcher
echo ========================================================
echo GoLogin Farm - Full Autonomous Master Stack
echo ========================================================
echo.

cd /d "%~dp0"

set "PYTHON_CMD=python"
if exist ".venv\Scripts\python.exe" set "PYTHON_CMD=.venv\Scripts\python.exe"

REM 1. Ensure Turnstile Solver is running on port 6767
echo [*] Checking Turnstile Solver service on port 6767...
powershell -NoProfile -Command "$ErrorActionPreference='SilentlyContinue'; try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:6767/health' -TimeoutSec 2; if ($r.ok) { exit 0 } } catch {}; exit 1"
if errorlevel 1 goto launch_solver
echo [OK] Turnstile Solver is online on port 6767.
goto run_health

:launch_solver
echo [*] Turnstile Solver not detected. Launching solver window...
start "Turnstile-Solver" /min "%~dp0run_solver.bat"
ping 127.0.0.1 -n 4 >nul

:run_health
REM 2. Health probe check before launching
echo [*] Checking local solver and proxy health...
%PYTHON_CMD% run.py health

echo.
echo ========================================================
echo [1] Telegram Admin Bot + Buyer Bot
echo [2] Web Admin Panel (http://localhost:8080/admin)
echo [3] Customer Portal (http://localhost:8080/portal)
echo [4] Proxy Gateway (port 10000)
echo [5] Dynamic Auto-Scaling (Floor: 4 Threads, Scaling to 16)
echo ========================================================
echo.

:loop
echo [%date% %time%] Starting GoLogin Farm Master Stack (run.py all)...
%PYTHON_CMD% run.py all
echo.
echo [%date% %time%] Process exited or interrupted. Restarting in 5 seconds...
echo Press Ctrl+C to stop completely.
ping 127.0.0.1 -n 6 >nul
goto loop
