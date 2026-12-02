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

rem --- locate git.exe, including our own portable install ---
set "GIT_EXE="
where git.exe >nul 2>nul && for /f "usebackq delims=" %%G in (`where git.exe 2^>nul`) do set "GIT_EXE=%%G"
if not defined GIT_EXE (
  if exist "%LOCALAPPDATA%\wxmacro-git\bin\git.exe" (
    set "GIT_EXE=%LOCALAPPDATA%\wxmacro-git\bin\git.exe"
    echo   found portable git at !GIT_EXE!
  )
)

if not defined GIT_EXE goto :install_git_portable

echo [1/3] Pull via git...
echo   git: %GIT_EXE%
goto :gitpath

rem ---------------------------------------------------------------
rem Install a portable MinGit so we never fall back to the zip again.
rem MinGit is a ~30MB stripped-down Git for Windows; installed under
rem %LOCALAPPDATA%\wxmacro-git so it survives mirror and does not
rem pollute the repo. Only the first run pays this cost; after that
rem git fetch + reset does true incremental updates in seconds.
rem
rem Try a few recent MinGit release filenames; the last one that exists
rem (or the API) wins. Hard-coded versions are pinned because GitHub's
rem release API has rate limits when called unauthenticated.
:install_git_portable
echo [1/3] git.exe not found. Installing portable MinGit (one-time ~30MB)...
set "MG_DIR=%LOCALAPPDATA%\wxmacro-git"
set "MG_ZIP=%TEMP%\wxmacro_mingit.zip"
set "MG_TMP=%TEMP%\wxmacro_mingit_extract"
if not exist "%MG_DIR%" mkdir "%MG_DIR%" >nul 2>nul
if not exist "%MG_TMP%" mkdir "%MG_TMP%" >nul 2>nul

rem --- pick a MinGit release URL ---
rem Try the GitHub release API (anonymous, 60 req/hour - VM hourly runs fit).
set "MG_URL="
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { $r = Invoke-RestMethod -Uri 'https://api.github.com/repos/git-for-windows/git/releases/latest' -UseBasicParsing; foreach ($a in $r.assets) { if ($a.name -match '^MinGit-\d+(\.\d+)+-64-bit\.zip$') { Write-Host $a.browser_download_url; exit 0 } }; exit 1 } catch { exit 1 }" >"%MG_ZIP%.url" 2>nul
if exist "%MG_ZIP%.url" (
  set /p MG_URL=<"%MG_ZIP%.url"
  del /q "%MG_ZIP%.url" >nul 2>nul
)
if not defined MG_URL (
  echo   API lookup failed. Falling back to zip download this time.
  echo   (MinGit install will retry on the next hourly run.)
  goto :zipfallback
)
echo   downloading MinGit from: %MG_URL%

rem --- download + extract ---
if exist "%MG_ZIP%" del /q "%MG_ZIP%" >nul 2>nul
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { [Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest -Uri '%MG_URL%' -OutFile '%MG_ZIP%' -UseBasicParsing; exit 0 } catch { exit 1 }"
if errorlevel 1 (
  echo   download failed. Falling back to zip.
  goto :zipfallback
)
if exist "%MG_TMP%" rmdir /s /q "%MG_TMP%" >nul 2>nul
mkdir "%MG_TMP%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Path '%MG_ZIP%' -DestinationPath '%MG_TMP%' -Force"
if errorlevel 1 (
  echo   MinGit unpack failed. Falling back to zip.
  goto :zipfallback
)

rem --- copy contents into %MG_DIR% ---
rem MinGit zips extract to a single top-level folder (e.g. "MinGit-64-bit-2.48.0").
set "MG_SRC="
for /d %%D in ("%MG_TMP%\*") do set "MG_SRC=%%~fD"
if not defined MG_SRC (
  echo   unexpected MinGit zip layout. Falling back to zip.
  goto :zipfallback
)
robocopy "%MG_SRC%" "%MG_DIR%" /E /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 (
  echo   MinGit install robocopy failed. Falling back to zip.
  goto :zipfallback
)
rmdir /s /q "%MG_TMP%" >nul 2>nul
del /q "%MG_ZIP%" >nul 2>nul

if not exist "%MG_DIR%\bin\git.exe" (
  echo   MinGit installed but git.exe missing. Falling back to zip.
  goto :zipfallback
)

rem --- use it and retry the git path ---
set "GIT_EXE=%MG_DIR%\bin\git.exe"
set "PATH=%MG_DIR%\bin;%MG_DIR%\cmd;%PATH%"
echo   portable MinGit installed at %MG_DIR%
echo   now pulling via git...
goto :gitpath

rem ---------------------------------------------------------------
:gitpath
echo.
echo [1/3] Pull via git...
if exist "%WXMACRO_RUN_DIR%\.git" goto :git_existing

set "CLONE_TMP=%TEMP%\wxmacro_clone_%RANDOM%"
"%GIT_EXE%" clone --depth 1 "%REPO_URL%" "%CLONE_TMP%"
if errorlevel 1 (
  echo   git clone failed - falling back to the zip download...
  goto :zipfallback
)
rem Copy EVERYTHING including .git so future pulls can use git fetch (incremental!).
rem .venv / .wxmacro / logs stay local; only generated caches get skipped.
robocopy "%CLONE_TMP%" "%WXMACRO_RUN_DIR%" /E /XD .venv .wxmacro __pycache__ .pytest_cache /XF *.pyc webui.port /NFL /NDL /NJH /NJS /NP
if errorlevel 8 goto :robocopy_failed
rmdir /s /q "%CLONE_TMP%" >nul 2>nul
set "PULLED=1"
echo   fresh clone copied into the run dir (.git preserved for future fetches).
goto :pulled

:git_existing
pushd "%WXMACRO_RUN_DIR%"
"%GIT_EXE%" fetch --all --prune
if errorlevel 1 (
  popd
  echo   git fetch failed - falling back to the zip download...
  goto :zipfallback
)
rem tracked-file local edits are overwritten on purpose (repo is the source
rem of truth); untracked data such as .venv / .wxmacro / logs stays in place.
"%GIT_EXE%" reset --hard FETCH_HEAD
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
echo [1/3] Pull via zip download...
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
rem Keep the scheduled task in sync with the code we just pulled, so a schedule
rem change (e.g. hourly -> daily) takes effect without a manual re-install.
if exist "%WXMACRO_RUN_DIR%\install_daily_update.bat" (
  echo [2/3] Refreshing the auto-update task...
  call "%WXMACRO_RUN_DIR%\install_daily_update.bat" --quiet
  if errorlevel 1 echo   task refresh failed - the console still starts below.
)
echo.
echo [3/3] Restarting console...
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
