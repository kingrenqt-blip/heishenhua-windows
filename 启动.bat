@echo off
rem Portable launcher.
rem Copy the WHOLE windows folder anywhere on a local disk (Desktop, D:\wxmacro,
rem USB stick) and double-click this file. It runs in place with its own .venv,
rem state, logs and screenshots, independent of any other VM.
rem Running it from the VMware shared folder still works - then a local mirror
rem is used automatically (see _ensure_local.bat).
set "WXMACRO_ERR="
call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed

pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
if not exist "%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" echo No .venv yet - start.ps1 will create it ^(needs Python 3.9-3.12^).
powershell -NoProfile -ExecutionPolicy Bypass -File "%WXMACRO_RUN_DIR%\start.ps1"
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.
if not "%WXMACRO_RC%"=="0" echo Launcher exited with code %WXMACRO_RC%. Run doctor.bat to diagnose.
pause
exit /b %WXMACRO_RC%

:failed
echo.
echo ERROR: could not prepare a working directory.
echo Copy the whole windows folder to a local disk and run this file there.
pause
exit /b 1
