@echo off
chcp 65001 >nul
title Hermes Agent

echo.
echo ============================================================
echo   Hermes Agent - Windows Portable Edition
echo ============================================================
echo.

cd /d "%~dp0"

set "HERMES_HOME=%cd%\data"
set "HERMES_WEBUI_STATE_DIR=%cd%\data\webui"
set "HERMES_WEBUI_AGENT_DIR=%cd%\hermes-agent"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem Prefer a fully portable runtime bundled in ./python/
if exist "python\python.exe" (
    set "HERMES_WEBUI_PYTHON=%cd%\python\python.exe"
    echo Starting Hermes Agent - portable python...
    echo.
    python\python.exe launcher.py
    goto :eof
)

rem Fallback: legacy venv layout (created by setup-hermes.ps1)
if exist "venv\Scripts\python.exe" (
    set "HERMES_WEBUI_PYTHON=%cd%\venv\Scripts\python.exe"
    echo Starting Hermes Agent - venv...
    echo.
    venv\Scripts\python.exe launcher.py
) else (
    echo ERROR: Python runtime not found!
    echo.
    echo Expected one of:
    echo   - python\python.exe   - recommended for zip distribution
    echo   - venv\Scripts\python.exe
    echo.
    echo Please run setup-hermes.ps1 first on the build machine to prepare the runtime.
    echo.
    echo     powershell -ExecutionPolicy Bypass -File setup-hermes.ps1
    echo.
    pause
)
