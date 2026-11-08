@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem 便携版：运行时和 ffmpeg 都在 runtime\ 里
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" set "PY=python"
if exist "%~dp0runtime\ffmpeg.exe" set "PATH=%~dp0runtime;%PATH%"

"%PY%" -c "" >nul 2>&1
if errorlevel 1 (
  echo 找不到 Python 运行时 runtime\python.exe。
  pause
  exit /b 1
)

rem 上次被强杀留下的 TTS 孤儿：8765 没起、9881 却还在监听
netstat -ano | findstr /C:"127.0.0.1:9881" | findstr /C:"LISTENING" >nul 2>&1
if not errorlevel 1 (
  netstat -ano | findstr /C:"127.0.0.1:8765" | findstr /C:"LISTENING" >nul 2>&1
  if errorlevel 1 (
    echo 清理残留的语音服务 9881 ...
    for /f "tokens=5" %%p in ('netstat -ano ^| findstr /C:"127.0.0.1:9881" ^| findstr /C:"LISTENING"') do (
      taskkill /F /PID %%p >nul 2>&1
    )
  )
)

rem 已经在跑就只开页面
netstat -ano | findstr /C:"127.0.0.1:8765" | findstr /C:"LISTENING" >nul 2>&1
if not errorlevel 1 goto running

echo 启动 空 · Kong ...  http://127.0.0.1:8765
start "Kong web" cmd /k ""%PY%" run.py --no-browser"

rem 配了 QQ 机器人才起机器人
if exist "qqbot\config.json" (
  echo 启动 QQ 机器人 ...
  start "Kong qqbot" cmd /k ""%PY%" qqbot\main.py"
)

ping -n 4 127.0.0.1 >nul
start "" http://127.0.0.1:8765
exit /b

:running
start "" http://127.0.0.1:8765
exit /b
