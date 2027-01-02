@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PY=python"
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else if exist "..\gamejack-protocol\.venv\Scripts\python.exe" (
    set "PY=..\gamejack-protocol\.venv\Scripts\python.exe"
)
"%PY%" -X utf8 pukey_gj_server.py --auto-install %*
if errorlevel 1 (
    pause
    exit /b 1
)
