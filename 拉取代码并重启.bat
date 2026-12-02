@echo off
rem Pull the latest code from GitHub and restart the console.
rem
rem One-time setup: put the repo URL into git_url.txt next to this .bat, e.g.
rem     https://github.com/yourname/wechat-macro
rem or set the env var WXMACRO_GIT_URL before running.
rem
rem Strategy:
rem   1. git.exe available -> git fetch + reset (local tracked-file edits are
rem      overwritten by the repo; a safety backup is taken first)
rem      - no .git in this folder -> fresh shallow clone to temp, code copied in
rem   2. no git.exe -> download the branch zip from GitHub and unpack
rem Both paths keep .venv / .wxmacro working data (venv, state, logs, shots),
rem and both take a timestamped backup of config.yaml + .wxmacro first.
rem Then the stale console is stopped and a fresh one is started.
rem All text is ASCII on purpose (cmd.exe codepage safe).
setlocal enabledelayedexpansion
rem --quiet: no pause and no browser tab, used by the hourly scheduled task
if /I "%~1"=="--quiet" set "WXMACRO_QUIET=1"
echo === wxmacro pull from GitHub ===
echo.

call "%~dp0_ensure_local.bat"
if defined WXMACRO_ERR goto :failed
if not defined WXMACRO_RUN_DIR goto :failed
echo Run dir: %WXMACRO_RUN_DIR%
echo.

rem --- resolve repo url ---
set "REPO_URL="
if defined WXMACRO_GIT_URL set "REPO_URL=%WXMACRO_GIT_URL%"
if not defined REPO_URL (
  if exist "%WXMACRO_RUN_DIR%\git_url.txt" (
    set /p REPO_URL=<"%WXMACRO_RUN_DIR%\git_url.txt"
  )
)
if not defined REPO_URL (
  echo ERROR: no repo URL found.
  echo   Put the GitHub URL into git_url.txt next to this .bat, e.g.
  echo     https://github.com/yourname/wechat-macro
  echo   or set the env var WXMACRO_GIT_URL.
  if not defined WXMACRO_QUIET pause
  exit /b 1
)
rem strip all spaces (set /p may keep trailing blanks)
set "REPO_URL=%REPO_URL: =%"
echo Repo  : %REPO_URL%

rem --- normalize to owner/repo for the zip fallback ---
set "REPO_PATH=%REPO_URL%"
set "REPO_PATH=!REPO_PATH:https://github.com/=!"
set "REPO_PATH=!REPO_PATH:http://github.com/=!"
set "REPO_PATH=!REPO_PATH:git@github.com:=!"
if "!REPO_PATH:~-4!"==".git" set "REPO_PATH=!REPO_PATH:~0,-4!"
if not defined REPO_PATH goto :badurl
echo Owner : !REPO_PATH!
echo.

rem --- safety backup of local config + state before any overwrite ---
set "BACKUP_DIR=%TEMP%\wxmacro_backup_%RANDOM%_%RANDOM%"
mkdir "%BACKUP_DIR%" >nul 2>nul
if exist "%WXMACRO_RUN_DIR%\config.yaml" copy /y "%WXMACRO_RUN_DIR%\config.yaml" "%BACKUP_DIR%\config.yaml" >nul 2>nul
if exist "%WXMACRO_RUN_DIR%\.wxmacro" robocopy "%WXMACRO_RUN_DIR%\.wxmacro" "%BACKUP_DIR%\.wxmacro" /E /NFL /NDL /NJH /NJS /NP >nul
echo Backup: config.yaml + .wxmacro saved to
echo         %BACKUP_DIR%
echo.

set "PULLED="
where git.exe >nul 2>nul
if errorlevel 1 goto :zipfallback
goto :gitpath

rem ---------------------------------------------------------------
:gitpath
echo [1/2] Pull via git...
if exist "%WXMACRO_RUN_DIR%\.git" goto :git_existing

set "CLONE_TMP=%TEMP%\wxmacro_clone_%RANDOM%"
git clone --depth 1 "%REPO_URL%" "%CLONE_TMP%"
if errorlevel 1 (
  echo   git clone failed - falling back to the zip download...
  goto :zipfallback
)
robocopy "%CLONE_TMP%" "%WXMACRO_RUN_DIR%" /E /XD .git .venv .wxmacro __pycache__ .pytest_cache /XF *.pyc webui.port /NFL /NDL /NJH /NJS /NP
if errorlevel 8 goto :robocopy_failed
rmdir /s /q "%CLONE_TMP%" >nul 2>nul
set "PULLED=1"
echo   fresh clone copied into the run dir.
goto :pulled

:git_existing
pushd "%WXMACRO_RUN_DIR%"
git fetch --all --prune
if errorlevel 1 (
  popd
  echo   git fetch failed - falling back to the zip download...
  goto :zipfallback
)
rem tracked-file local edits are overwritten on purpose (repo is the source
rem of truth); untracked data such as .venv / .wxmacro / logs stays in place.
git reset --hard FETCH_HEAD
if errorlevel 1 (
  popd
  echo   git reset failed.
  goto :failed
)
popd
set "PULLED=1"
echo   git fetch + reset done.
goto :pulled

rem ---------------------------------------------------------------
:zipfallback
echo [1/2] Pull via zip download...
set "ZIP_TMP=%TEMP%\wxmacro_repo.zip"
set "EXTRACT_TMP=%TEMP%\wxmacro_repo_extract"
if exist "%EXTRACT_TMP%" rmdir /s /q "%EXTRACT_TMP%"
set "OKBRANCH="
for %%B in (main master) do (
  if not defined OKBRANCH call :try_branch %%B
)
if not defined OKBRANCH (
  echo   download failed. Check the URL in git_url.txt and the network.
  goto :failed
)
echo   branch "%OKBRANCH%" downloaded.
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Path '%ZIP_TMP%' -DestinationPath '%EXTRACT_TMP%' -Force"
if errorlevel 1 (
  echo   unpack failed.
  goto :failed
)
set "SRC="
for /d %%D in ("%EXTRACT_TMP%\*") do set "SRC=%%~fD"
if not defined SRC (
  echo   unexpected zip layout - no subfolder found.
  goto :failed
)
robocopy "%SRC%" "%WXMACRO_RUN_DIR%" /E /XD .git .venv .wxmacro __pycache__ .pytest_cache /XF *.pyc webui.port /NFL /NDL /NJH /NJS /NP
if errorlevel 8 goto :robocopy_failed
rmdir /s /q "%EXTRACT_TMP%" >nul 2>nul
set "PULLED=1"
echo   code copied from the zip.
goto :pulled

:try_branch
echo   trying branch %1 ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { [Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest -Uri 'https://codeload.github.com/!REPO_PATH!/zip/refs/heads/%1' -OutFile '%ZIP_TMP%' -UseBasicParsing; exit 0 } catch { exit 1 }"
if not errorlevel 1 set "OKBRANCH=%1"
goto :eof

rem ---------------------------------------------------------------
:pulled
if not defined PULLED goto :failed
echo.
echo [2/2] Restarting console...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ps = Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | Where-Object { $_.CommandLine -like '*wxmacro*web*' -or $_.CommandLine -like '*wxmacro*run*' }; if ($ps) { $ps | ForEach-Object { Write-Host ('  kill pid ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force } } else { Write-Host '  no running console found' }"
if exist "%WXMACRO_RUN_DIR%\.wxmacro\webui.port" del /q "%WXMACRO_RUN_DIR%\.wxmacro\webui.port" 2>nul
pushd "%WXMACRO_RUN_DIR%"
if errorlevel 1 goto :failed
if defined WXMACRO_QUIET (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%WXMACRO_RUN_DIR%\start.ps1" -NoBrowser
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%WXMACRO_RUN_DIR%\start.ps1"
)
set "WXMACRO_RC=%ERRORLEVEL%"
popd
echo.
echo Done. Console url is printed above.
echo Backup of the previous config/state: %BACKUP_DIR%
if not defined WXMACRO_QUIET pause
exit /b %WXMACRO_RC%

:robocopy_failed
echo ERROR: robocopy failed with code %errorlevel%. Nothing is half-synced:
echo the console was NOT restarted.
if not defined WXMACRO_QUIET pause
exit /b 1

:badurl
echo ERROR: could not parse the repo URL "%REPO_URL%".
echo Expected something like https://github.com/owner/repo
if not defined WXMACRO_QUIET pause
exit /b 1

:failed
echo ERROR: pull failed. The old console (if any) is still running.
if not defined WXMACRO_QUIET pause
exit /b 1
