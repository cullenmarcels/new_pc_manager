@echo off
setlocal
rem PC Monitor Workbench · start LAN service (direct sensor collection)
rem Runs as administrator (prompts UAC) so PawnIO can read CPU temperature and package power;
rem Default port is 188; keep the window open.
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
  echo Requesting administrator rights via UAC...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

set PORT=188

rem If port 188 is occupied by an old monitor service (e.g. a previous non-elevated instance), stop it first
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%PORT% .*LISTENING"') do (
  echo Stopping old monitor instance on port %PORT% ^(PID %%p^)...
  taskkill /f /pid %%p >nul 2>&1
)
timeout /t 1 /nobreak >nul

echo Starting PC monitor on http://0.0.0.0:%PORT% ...
"C:\Users\Marce\AppData\Local\Programs\Python\Python312\python.exe" -u server.py %PORT%
pause
