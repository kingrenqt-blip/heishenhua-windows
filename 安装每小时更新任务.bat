@echo off
rem Register the hourly auto-update task on this Windows machine (2026-12-02).
rem
rem The task runs hourly-update-restart.ps1 every hour:
rem   pull the latest code from GitHub -> kill the stale console -> start a fresh one
rem It runs only while this user is logged on, because the console has to drive
rem the WeChat desktop window (a service session has no desktop).
rem
rem Double-click once to install. If Windows refuses, right-click and choose
rem "Run as administrator".
setlocal
set "TASK=wxmacro-hourly-update"
set "RUNNER=%~dp0hourly-update-restart.ps1"

if not exist "%RUNNER%" (
  echo ERROR: missing "%RUNNER%".
  echo Keep this .bat next to hourly-update-restart.ps1 and the pull script.
  pause
  exit /b 1
)

schtasks /Query /TN "%TASK%" >nul 2>nul
if not errorlevel 1 (
  echo Removing the existing "%TASK%" ...
  schtasks /Delete /TN "%TASK%" /F >nul 2>nul
)

echo Registering "%TASK%" to run every 1 hour ...
schtasks /Create /TN "%TASK%" /SC HOURLY /MO 1 /F ^
  /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%RUNNER%\""
if errorlevel 1 (
  echo.
  echo ERROR: could not create the scheduled task.
  echo Right-click this file, choose "Run as administrator", then retry.
  pause
  exit /b 1
)

echo.
echo Done. "%TASK%" now runs every hour while the current user is logged on.
echo   Run it now : schtasks /Run /TN "%TASK%"
echo   Log file   : .wxmacro\logs\hourly-update.log
echo   Remove it  : schtasks /Delete /TN "%TASK%" /F
pause
exit /b 0
