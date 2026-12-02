@echo off
rem Shared bootstrap for start.bat / doctor.bat / sync-restart.bat / verify.bat.
rem
rem Two ways to run:
rem   1) Portable copy on a real local disk (C:\, D:\, Desktop, USB) - run IN
rem      PLACE. Copy the whole windows folder anywhere and it starts there with
rem      its own .venv / state / logs. Nothing is mirrored, so several VMs can
rem      each keep an independent copy.
rem   2) VMware shared folder (UNC \\vmware-host\...), a network drive, or a
rem      mapped HGFS drive (Z:\) - MIRROR to a local disk first. HGFS has very
rem      slow IO and unsafe file locks, so state.save() / screenshots / OCR
rem      stall the scheduler and look like a freeze. CMD also cannot cd into a
rem      UNC path.
rem
rem Outputs: WXMACRO_RUN_DIR (always a runnable path), WXMACRO_MIRRORED (1 when
rem          mirrored), WXMACRO_SRC (folder this .bat lives in), WXMACRO_ERR
rem          (set only on failure).
rem Override the mirror location with WXMACRO_MIRROR_DIR, or force mirroring of
rem a local folder with WXMACRO_FORCE_MIRROR=1.
set "WXMACRO_ERR="
set "WXMACRO_MIRRORED="
set "WXMACRO_SRC=%~dp0"
if "%WXMACRO_SRC:~-1%"=="\" set "WXMACRO_SRC=%WXMACRO_SRC:~0,-1%"

rem When launched straight from the VMware share, tell the Python side where that
rem share is: the VM publishes its 6-realm bet into <share>\.wxmacro\liujie_peer.json
rem so the Mac copy can avoid the same faction. Harmless when not on a share.
if "%WXMACRO_SRC:~0,2%"=="\\" set "WXMACRO_PEER_DIR=%WXMACRO_SRC%\.wxmacro"

if not defined LOCALAPPDATA set "LOCALAPPDATA=%USERPROFILE%\AppData\Local"
if defined WXMACRO_MIRROR_DIR (
  set "WXMACRO_LOCAL=%WXMACRO_MIRROR_DIR%"
) else (
  set "WXMACRO_LOCAL=%LOCALAPPDATA%\wxmacro-windows"
)

rem The mirror location itself always runs as-is.
if /I "%WXMACRO_SRC%"=="%WXMACRO_LOCAL%" (
  set "WXMACRO_RUN_DIR=%WXMACRO_SRC%"
  goto :done
)

rem UNC share: CMD cannot use it as a working directory and HGFS locking is
rem unsafe. Always mirror.
if "%WXMACRO_SRC:~0,2%"=="\\" goto :mirror

if defined WXMACRO_MIRROR_DIR goto :mirror
if defined WXMACRO_FORCE_MIRROR goto :mirror

rem A mapped network drive (VMware HGFS usually Z:\) reports DriveType=Network
rem and still needs the mirror; a real fixed/removable disk runs in place.
rem PowerShell prints the enum name, so this check is locale-safe.
set "WXMACRO_DTYPE="
for /f "usebackq delims=" %%T in (`powershell -NoProfile -Command "(Get-Item -LiteralPath '%WXMACRO_SRC%').PSDrive.DriveType"`) do set "WXMACRO_DTYPE=%%T"
if /I "%WXMACRO_DTYPE%"=="Fixed" goto :inplace
if /I "%WXMACRO_DTYPE%"=="Removable" goto :inplace
rem Unknown / empty / Network -> be conservative and mirror.
goto :mirror

:inplace
set "WXMACRO_RUN_DIR=%WXMACRO_SRC%"
rem A portable copy made from an older mirrored install has no .venv (the mirror
rem excluded it). Reuse the mirror's venv through a junction so the first start
rem does not have to rebuild it; fall through to start.ps1 when that fails.
if not exist "%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" (
  if exist "%WXMACRO_LOCAL%\.venv\Scripts\python.exe" (
    mklink /J "%WXMACRO_RUN_DIR%\.venv" "%WXMACRO_LOCAL%\.venv" >nul 2>&1
    if exist "%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe" echo [portable] reusing the venv from %WXMACRO_LOCAL%
  )
)
rem A portable copy still publishes the 6-realm bet to the VMware share when one
rem is mounted, so the Mac copy can avoid the same faction. Silently skipped
rem when no share exists (the VM then simply runs standalone).
if not defined WXMACRO_PEER_DIR (
  if exist "\\vmware-host\Shared Folders" (
    for /d %%D in ("\\vmware-host\Shared Folders\*") do (
      if not defined WXMACRO_PEER_DIR (
        if exist "%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows\wxmacro\scheduler.py" (
          set "WXMACRO_PEER_DIR=%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows\.wxmacro"
        )
      )
      if not defined WXMACRO_PEER_DIR (
        if exist "%%~D\*\wechat-macro\windows\wxmacro\scheduler.py" (
          for /d %%P in ("%%~D\*\wechat-macro\windows") do (
            set "WXMACRO_PEER_DIR=%%~fP\.wxmacro"
          )
        )
      )
    )
  )
)
echo [portable] Source: %WXMACRO_SRC%
echo [portable] Run   : %WXMACRO_RUN_DIR%
echo [portable] venv, state, logs and screenshots stay in this folder.
if defined WXMACRO_PEER_DIR echo [portable] peer bet -^> %WXMACRO_PEER_DIR%
goto :done

:mirror
set "WXMACRO_RUN_DIR=%WXMACRO_LOCAL%"
set "WXMACRO_MIRRORED=1"
echo [local-mirror] Source: %WXMACRO_SRC%
echo [local-mirror] Run   : %WXMACRO_RUN_DIR%
echo [local-mirror] venv, state, logs and screenshots live in the local copy.

if not exist "%WXMACRO_RUN_DIR%" mkdir "%WXMACRO_RUN_DIR%" 2>nul
if not exist "%WXMACRO_RUN_DIR%" goto :fail
rem Mirror everything EXCEPT local runtime state. .git is INCLUDED so that a
rem repo cloned by the pull script survives the mirror and future pulls can do
rem true git fetch + reset (incremental). If the source has no .git yet the
rem destination simply won't have one either - no harm.
robocopy "%WXMACRO_SRC%" "%WXMACRO_RUN_DIR%" /E /XD .venv .wxmacro __pycache__ .pytest_cache /XF *.pyc webui.port /NFL /NDL /NJH /NJS /NP
if errorlevel 8 goto :fail
goto :done

:fail
set "WXMACRO_ERR=1"
:done
