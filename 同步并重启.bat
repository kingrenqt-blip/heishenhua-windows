@echo off
rem One-click: pull the latest code (when a VMware shared folder is reachable),
rem stop the stale console and start a fresh one.
rem Works both ways:
rem   - from the shared windows folder -> the code is mirrored to a local disk
rem   - from a portable local copy    -> it runs in place, and if the share is
rem     reachable the code is refreshed from it (state/venv/logs are kept)
rem All text is ASCII on purpose (cmd.exe codepage safe).
setlocal enabledelayedexpansion
echo === wxmacro start / restart ===
echo.

call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed
echo Run dir: %WXMACRO_RUN_DIR%
if defined WXMACRO_MIRRORED (
  echo Mode   : mirrored from a share to a local disk
) else (
  echo Mode   : running in place ^(this folder is the working copy^)
)
echo.

rem --- locate the shared source without hard-coded Chinese share names ---
set "SHARE_SRC="
if defined WXMACRO_SHARE_SRC (
  if exist "%WXMACRO_SHARE_SRC%\wxmacro\scheduler.py" set "SHARE_SRC=%WXMACRO_SHARE_SRC%"
)
if not defined SHARE_SRC (
  if defined WXMACRO_MIRRORED (
    if exist "%WXMACRO_SRC%\wxmacro\scheduler.py" set "SHARE_SRC=%WXMACRO_SRC%"
  )
)
if not defined SHARE_SRC (
  for /d %%D in ("\\vmware-host\Shared Folders\*") do (
    if not defined SHARE_SRC (
      if exist "%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows\wxmacro\scheduler.py" (
        set "SHARE_SRC=%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows"
      )
    )
    rem Project renamed / two VMs: match any single parent folder containing wechat-macro
    if not defined SHARE_SRC (
      if exist "%%~D\*\wechat-macro\windows\wxmacro\scheduler.py" (
        for /d %%P in ("%%~D\*\wechat-macro\windows") do set "SHARE_SRC=%%~fP"
      )
    )
  )
)

echo [1/3] Sync latest code...
if not defined SHARE_SRC goto :nosource
if /I "%SHARE_SRC%"=="%WXMACRO_RUN_DIR%" goto :nosource
echo   source: %SHARE_SRC%
rem Publish target for the 6-realm bet ledger (Mac reads it to pick another faction).
set "WXMACRO_PEER_DIR=%SHARE_SRC%\.wxmacro"
robocopy "%SHARE_SRC%" "%WXMACRO_RUN_DIR%" /E /XD .venv .wxmacro __pycache__ .pytest_cache /XF *.pyc webui.port /NFL /NDL /NJH /NJS /NP
if errorlevel 8 (
  echo ERROR: robocopy failed with code %errorlevel%.
  echo The console was NOT restarted; nothing is half-synced.
  pause
  exit /b 1
)
echo   code synced.
goto :synced

:nosource
rem A portable copy without a reachable share is a supported setup, not an error.
echo   [INFO] no shared source found - using the files in this folder as-is.
echo   Expected for a portable copy. To pull the Mac's latest code, start this
echo   .bat from the VMware shared folder, or set WXMACRO_SHARE_SRC to it.

:synced
echo.

rem --- stop stale console process (old python still holds old code) ---
echo [2/3] Stopping old console process...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ps = Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | Where-Object { $_.CommandLine -like '*wxmacro*web*' -or $_.CommandLine -like '*wxmacro*run*' }; if ($ps) { $ps | ForEach-Object { Write-Host ('  kill pid ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force } } else { Write-Host '  no running console found' }"
if exist "%WXMACRO_RUN_DIR%\.wxmacro\webui.port" del /q "%WXMACRO_RUN_DIR%\.wxmacro\webui.port" 2>nul
echo.

rem --- start fresh console (start.ps1 also starts the scheduler) ---
echo [3/3] Starting fresh console...
pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
powershell -NoProfile -ExecutionPolicy Bypass -File "%WXMACRO_RUN_DIR%\start.ps1"
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.

echo Done. Console url is printed above.
if not "%WXMACRO_RC%"=="0" (
  echo The launcher failed. Run the VM diagnostics exporter and tell the Mac side.
)
pause
exit /b %WXMACRO_RC%

:failed
echo ERROR: could not enter the working directory: %WXMACRO_RUN_DIR%
echo Run the VM diagnostics exporter and tell the Mac side.
pause
exit /b 1
