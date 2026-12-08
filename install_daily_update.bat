@echo off
rem Register or refresh the scheduled auto-update task (2026-12-06).
rem Supports hourly, daily, weekly, monthly and one-time schedules. The PowerShell
rem installer reads .wxmacro\auto_update_schedule.json, migrates the legacy
rem auto_update_time.txt, enables StartWhenAvailable, and verifies the task.
setlocal
if /I "%~1"=="--quiet" set "WXMACRO_QUIET=1"
set "INSTALLER=%~dp0install_auto_update.ps1"
if not exist "%INSTALLER%" (
  echo ERROR: missing "%INSTALLER%".
  if not defined WXMACRO_QUIET pause
  exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%INSTALLER%"
set "WXMACRO_RC=%ERRORLEVEL%"
if not "%WXMACRO_RC%"=="0" (
  echo ERROR: could not register and verify the scheduled task.
  echo Right-click this file, choose "Run as administrator", then retry.
)
if not defined WXMACRO_QUIET pause
exit /b %WXMACRO_RC%
