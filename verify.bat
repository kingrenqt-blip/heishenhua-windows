@echo off
rem Only check whether the chat that is open right now is the target group.
rem No message is sent. Use it after switching WeChat to the target group.
set "WXMACRO_ERR="
call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed

pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
if not exist "%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" goto :novenv
echo === open chat vs target.title_contains ===
echo.
"%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" -m wxmacro verify
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.
echo ok=true means the open chat is the target group; ok=false prints what OCR saw.
pause
exit /b %WXMACRO_RC%

:novenv
popd
echo.
echo No venv in the run directory yet. Run start.bat once first.
pause
exit /b 1

:failed
echo.
echo ERROR: could not prepare a local working directory.
pause
exit /b 1
