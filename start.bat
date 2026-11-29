@echo off
rem Launch the console. Works from a local disk and from a VMware/network
rem shared folder (UNC); see _ensure_local.bat for the UNC mirror.
set "WXMACRO_ERR="
call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed

pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
powershell -NoProfile -ExecutionPolicy Bypass -File "%WXMACRO_RUN_DIR%\start.ps1"
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.
if not "%WXMACRO_RC%"=="0" echo Launcher exited with code %WXMACRO_RC%. Run doctor.bat to diagnose.
pause
exit /b %WXMACRO_RC%

:failed
echo.
echo ERROR: could not prepare a local working directory.
echo Copy the whole windows folder to a local disk (for example C:\wxmacro)
echo and run start.bat there.
pause
exit /b 1
