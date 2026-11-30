@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" -c "import fastapi, uvicorn" >nul 2>nul
if errorlevel 1 (
  echo.
  echo Python with fastapi/uvicorn not found.
  echo Create the env and install dependencies:
  echo   python -m venv .venv
  echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
  echo.
  pause
  exit /b 2
)

title AI Companion
echo Starting AI Companion...
echo Browser will open automatically. Close this window to stop.
echo.

if /i "%~1"=="demo" (
  "%PY%" run.py --demo
) else if /i "%~1"=="mock" (
  "%PY%" run.py --demo --mock
) else (
  "%PY%" run.py
)

echo.
echo Stopped.
pause
