@echo off
rem Double-click entry point for the daily auto-update task (file name kept so
rem existing shortcuts/instructions still work).
rem
rem The real logic lives in install_daily_update.bat, which the pull script also
rem calls automatically after every update, so the task definition always
rem matches the scripts that were just downloaded.
call "%~dp0install_daily_update.bat" %*
exit /b %ERRORLEVEL%
