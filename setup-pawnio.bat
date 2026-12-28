@echo off
setlocal
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
  echo Requesting administrator rights via UAC...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

set "PKG=%~dp0vendor\pawnio\PawnIO_setup.exe"
set "EXPECTED=3410960"

if not exist "%PKG%" (
  echo [ERROR] Missing %PKG%
  pause
  exit /b 1
)

for %%A in ("%PKG%") do set "ACTUAL=%%~zA"
if not "%ACTUAL%"=="%EXPECTED%" (
  echo [ERROR] PawnIO_setup.exe is incomplete: %ACTUAL% of %EXPECTED% bytes.
  echo         Re-download from https://github.com/namazso/PawnIO.Setup/releases/download/2.2.0/PawnIO_setup.exe
  pause
  exit /b 1
)

powershell -NoProfile -Command "if((Get-AuthenticodeSignature '%PKG%').Status -ne 'Valid'){ Write-Host '[ERROR] PawnIO_setup.exe signature is not valid.'; exit 1 }"
if errorlevel 1 (
  pause
  exit /b 1
)

echo [1/2] Installing PawnIO signed driver (silent)...
"%PKG%" -install -silent
echo       exit code: %errorlevel%

echo [2/2] Running hardware probe...
set "PY=C:\Users\Marce\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0probe_pawnio.py"

echo.
echo Done. Report: %~dp0probe_report.txt
pause
