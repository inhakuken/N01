@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" (
  echo.
  echo 找不到内置运行时 runtime\python.exe。
  echo 这个包可能没有解压完整，或者被安全软件删掉了文件。
  echo.
  pause
  exit /b 1
)

"%PY%" -c "" >nul 2>&1
if errorlevel 1 (
  echo.
  echo 内置 Python 运行时无法启动。
  echo 请把整个文件夹解压到普通目录（不要放在 Program Files），再试一次。
  echo.
  pause
  exit /b 1
)

title AI 伴侣
echo Starting AI Companion...
echo Browser will open automatically. Close this window to stop.
echo.

"%PY%" run.py %*
set "CODE=%ERRORLEVEL%"
echo.
echo Stopped. (exit %CODE%)
pause
exit /b %CODE%
