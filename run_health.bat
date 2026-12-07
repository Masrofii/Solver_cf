@echo off
title GoLogin Farm - Health Probe
echo ========================================================
echo GoLogin Farm: System & Solver Health Probe
echo ========================================================
echo.

if exist ".venv\Scripts\python.exe" (
    set "PYTHON_CMD=.venv\Scripts\python.exe"
) else (
    set "PYTHON_CMD=python"
)

%PYTHON_CMD% run.py health
echo.
pause
