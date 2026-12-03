@echo off
rem ============================================
rem  MTT Desktop - open the app in its own window.
rem  Requires the optional pywebview dependency:
rem      python -m pip install pywebview
rem  Without it, use start.bat -- same functionality.
rem
rem  NOTE: keep this file PURE ASCII (see start.bat).
rem ============================================
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

"%PY%" desktop.py
if errorlevel 1 pause
endlocal