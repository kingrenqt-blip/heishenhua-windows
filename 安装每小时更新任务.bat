@echo off
rem Register the daily auto-update task on this Windows machine (2026-12-02).
rem
rem The task runs hourly-update-restart.ps1 once a day at 04:00:
rem   pull the latest code from GitHub -> kill the stale console -> start a fresh one
rem It runs only while this user is logged on, because the console has to drive
rem the WeChat desktop window (a service session has no desktop).
rem
rem Double-click once to install. If Windows refuses, right-click and choose
rem "Run as administrator".
rem
rem Upgrading from the old hourly task: this script also deletes the previous
rem "wxmacro-hourly-update" task so the two never run side by side.
setlocal
set "TASK=wxmacro-daily-update"
set "OLD_TASK=wxmacro-hourly-update"
set "AT=04:00"
set "RUNNER=%~dp0hourly-update-restart.ps1"

if not exist "%RUNNER%" (
  echo ERROR: missing "%RUNNER%".
  echo Keep this .bat next to hourly-update-restart.ps1 and the pull script.
  pause
  exit /b 1
)

for %%T in ("%TASK%" "%OLD_TASK%") do (
  schtasks /Query /TN %%T >nul 2>nul
  if not errorlevel 1 (
    echo Removing the existing %%T ...
    schtasks /Delete /TN %%T /F >nul 2>nul
  )
)

echo Registering "%TASK%" to run every 1 day at %AT% ...
schtasks /Create /TN "%TASK%" /SC DAILY /MO 1 /ST %AT% /F ^
  /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"%RUNNER%\""
if errorlevel 1 (
  echo.
  echo ERROR: could not create the scheduled task.
  echo Right-click this file, choose "Run as administrator", then retry.
  pause
  exit /b 1
)

echo.
echo Done. "%TASK%" now runs once a day at %AT% while the user is logged on.
echo   Run it now : schtasks /Run /TN "%TASK%"
echo   Log file   : .wxmacro\logs\hourly-update.log
echo   Remove it  : schtasks /Delete /TN "%TASK%" /F
echo.
echo Change the time: edit the AT= line near the top of this file, then run it again.
pause
exit /b 0
