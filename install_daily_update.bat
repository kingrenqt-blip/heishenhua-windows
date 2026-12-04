@echo off
rem Register the daily auto-update task on this Windows machine (2026-12-02).
rem
rem The task runs hourly-update-restart.ps1 once a day at 04:00:
rem   pull the latest code from GitHub -> kill the stale console -> start a fresh one
rem It runs only while this user is logged on, because the console has to drive
rem the WeChat desktop window (a service session has no desktop).
rem
rem Called automatically by the pull script after every update (--quiet), so a
rem schedule change such as hourly -> daily takes effect without a manual
rem re-install. Double-clicking the Chinese-named wrapper still works.
rem
rem Upgrading from the old hourly task: this script deletes the previous
rem "wxmacro-hourly-update" task so the two never run side by side.
setlocal
rem --quiet: no pause, used when invoked by the pull script / scheduled task
if /I "%~1"=="--quiet" set "WXMACRO_QUIET=1"
set "TASK=wxmacro-daily-update"
set "OLD_TASK=wxmacro-hourly-update"
rem Time comes from the console page (Overview > Software auto-update), which
rem writes .wxmacro\auto_update_time.txt. Fall back to 04:00 when absent.
set "AT=04:00"
set "AT_FILE=%~dp0.wxmacro\auto_update_time.txt"
if exist "%AT_FILE%" (
  set /p AT_SAVED=<"%AT_FILE%"
  if defined AT_SAVED set "AT=%AT_SAVED%"
)
set "RUNNER=%~dp0hourly-update-restart.ps1"

if not exist "%RUNNER%" (
  echo ERROR: missing "%RUNNER%".
  echo Keep this .bat next to hourly-update-restart.ps1 and the pull script.
  if not defined WXMACRO_QUIET pause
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
  if not defined WXMACRO_QUIET pause
  exit /b 1
)

echo.
echo Done. "%TASK%" now runs once a day at %AT% while the user is logged on.
echo   Run it now : schtasks /Run /TN "%TASK%"
echo   Log file   : .wxmacro\logs\hourly-update.log
echo   Remove it  : schtasks /Delete /TN "%TASK%" /F
echo.
echo Change the time: open the console page > Overview > Software auto-update,
echo or edit .wxmacro\auto_update_time.txt (HH:MM), then run this file again.
if not defined WXMACRO_QUIET pause
exit /b 0
