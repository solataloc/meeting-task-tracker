@echo off
rem ============================================
rem  MTT Meeting Task Tracker - local launcher
rem  Local only (127.0.0.1). Not exposed publicly.
rem  Close this window to stop the server.
rem
rem  NOTE: keep this file PURE ASCII. cmd.exe parses .bat with the OEM
rem  code page; UTF-8 content in a .bat corrupts parsing.
rem ============================================
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"

"%PY%" run_local.py
if errorlevel 1 (
    echo.
    echo [MTT] failed to start. Check that dependencies are installed:
    echo        %PY% -m pip install -r requirements.txt
    echo.
    pause
)
endlocal