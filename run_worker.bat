@echo off
REM This PC is a farm WORKER. The master (panel + Telegram bots + gateway)
REM runs on Railway; starting `run.py all` here would fight it for getUpdates.
REM Keep this file in sync with the master's public domain.
cd /d "D:\Unigram\gologin_farm_windows"

set MASTER_URL=https://panel.commandor.my.id
set MASTER_TOKEN=7Ko5zHKFH2PRqYpQqgjVRden8Lo@#9!
set MASTER_NODE_ID=pc-worker
set SOLVER_URL=http://127.0.0.1:6767
set PYTHONIOENCODING=utf-8

set THREADS=%1
if "%THREADS%"=="" set THREADS=1

".venv\Scripts\python.exe" run.py worker %THREADS%
