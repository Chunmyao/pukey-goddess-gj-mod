@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=python"
if exist "..\gamejack-protocol\.venv\Scripts\python.exe" set "PY=..\gamejack-protocol\.venv\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
"%PY%" "mod_manager.py" uninstall
pause
