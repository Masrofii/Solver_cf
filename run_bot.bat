@echo off
title GoLogin Farm Telegram Bot & Panel
echo ========================================================
echo GoLogin Farm: Multi-Thread Bot & Seller Web Panel
echo Admin Dashboard: http://localhost:8080/admin
echo Customer Portal: http://localhost:8080/portal
echo ========================================================
echo.

if exist ".venv\Scripts\python.exe" (
    set "PYTHON_CMD=.venv\Scripts\python.exe"
) else (
    set "PYTHON_CMD=python"
)

:loop
echo [%date% %time%] Launching GoLogin Farm (Bot + Panel)...
%PYTHON_CMD% run.py all
echo.
echo [%date% %time%] Process stopped. Restarting in 5 seconds...
echo Press Ctrl+C to terminate.
timeout /t 5 /nobreak >nul
goto loop
