@echo off
setlocal enabledelayedexpansion
title GoLogin Farm - Windows Setup

echo ========================================================
echo         GoLogin Farm - Automated Windows Setup
echo ========================================================
echo.

where python >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Python is not found in your PATH!
    echo Please install Python 3.10, 3.11, or 3.12 from https://python.org
    echo Make sure to check "Add Python to PATH" during installation.
    echo.
    pause
    exit /b 1
)

echo [*] Python detected:
python --version

echo.
echo [*] Setting up virtual environment (.venv)...
if not exist ".venv" (
    python -m venv .venv
    if %ERRORLEVEL% NEQ 0 (
        echo [ERROR] Failed to create virtual environment!
        pause
        exit /b 1
    )
)

echo [*] Upgrading pip...
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip

echo.
echo [*] Installing dependencies from requirements.txt...
pip install -r requirements.txt
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Failed to install requirements!
    pause
    exit /b 1
)

echo.
echo [*] Installing Chromium browser engine for Patchright...
patchright install chromium
if %ERRORLEVEL% NEQ 0 (
    echo [WARNING] Patchright browser install note.
    echo You may need to run: .venv\Scripts\patchright.exe install chromium manually if needed.
)

echo.
echo [*] Initializing storage directories...
if not exist "storage" mkdir storage
if not exist "storage\proxies.txt" type nul > storage\proxies.txt
if not exist "storage\extracted_proxies.txt" type nul > storage\extracted_proxies.txt
if not exist "storage\accounts.json" echo [] > storage\accounts.json
if not exist "storage\customers.json" echo {} > storage\customers.json
if not exist "storage\inventory.json" echo {} > storage\inventory.json
if not exist "storage\nodes.json" echo [] > storage\nodes.json
if not exist "storage\retail_users.json" echo {} > storage\retail_users.json

echo.
echo ========================================================
echo               Setup Completed Successfully!
echo ========================================================
echo.
echo You can now run:
echo   - run_bot.bat       : Starts Telegram Bot + Web Panel
echo   - run_worker.bat    : Starts Remote Worker Node
echo   - run_health.bat    : Runs System Health Probe
echo.
pause
