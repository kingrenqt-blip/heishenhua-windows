@echo off
rem Environment self-check; also works from a UNC shared folder.
set "WXMACRO_ERR="
call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed

pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
if not exist "%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" goto :novenv
rem Double-quote the whole command: cmd /c strips the outer pair when the
rem command itself starts with a quoted path (spaces in the run dir are fine).
for /f "usebackq delims=" %%v in (`""%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" -c "import sys; print(sys.version.split()[0])""`) do set "WXMACRO_PYVER=%%v"
echo === window / screenshot / OCR self-check ===
echo venv python: %WXMACRO_PYVER%  (supported: 3.9 - 3.12; 3.13+ cannot install rapidocr)
echo.
rem Print per-step timings and also save them to doctor.txt
set "WXMACRO_TIMING=1"
"%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" -m wxmacro doctor --out "%~dp0doctor.txt"
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.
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
