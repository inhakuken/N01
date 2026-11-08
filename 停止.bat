@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo Stopping Kong ...

rem 8765 = 网页服务，9881 = 本地 TTS
rem 正常退出时 server.py 的 finally 会关掉 TTS；这里兜底，防止强杀之后的残留
for %%P in (8765 9881) do (
  for /f "tokens=5" %%p in ('netstat -ano ^| findstr /C:"127.0.0.1:%%P" ^| findstr /C:"LISTENING"') do (
    taskkill /F /PID %%p >nul 2>&1 && echo   port %%P  pid %%p  killed
  )
)

echo Done.
echo.
echo   QQ 机器人不占端口，关掉它那个黑色窗口就行。
ping -n 3 127.0.0.1 >nul
