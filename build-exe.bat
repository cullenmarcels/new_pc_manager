@echo off
setlocal
rem Rebuild PC-Monitor.exe (PyInstaller one-file windowed + admin manifest + embedded page/icons/PawnIO modules)
rem Desktop entry is app.py (tkinter window + pystray tray + embedded server.py)
cd /d "%~dp0"
set "PY=C:/Users/Marce/AppData/Local/Programs/Python/Python312/python.exe"
"%PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --uac-admin --name PC-Monitor ^
  --icon "%~dp0assets\pcmon.ico" ^
  --hidden-import pystray._win32 --hidden-import PIL._tkinter_finder ^
  --hidden-import tkinter --hidden-import tkinter.font ^
  --exclude-module pydoc ^
  --add-data "%~dp0pc-monitor-workbench.html;." ^
  --add-data "%~dp0i18n.json;." ^
  --add-data "%~dp0assets;assets" ^
  --add-data "%~dp0vendor\pawnio\modules\AMDFamily17.bin;vendor\pawnio\modules" ^
  --add-data "%~dp0vendor\pawnio\modules\IntelMSR.bin;vendor\pawnio\modules" ^
  --add-data "%~dp0vendor\pawnio\modules\LpcIO.bin;vendor\pawnio\modules" ^
  --add-data "%~dp0vendor\pawnio\PawnIO_setup.exe;vendor\pawnio" ^
  --distpath "%~dp0dist" --workpath "%~dp0build\work" --specpath "%~dp0build" "%~dp0app.py"
if exist "%~dp0build" rmdir /s /q "%~dp0build"
echo.
echo Done. Output: %~dp0dist\PC-Monitor.exe
pause
