@echo off
rem Export VM diagnostics into the shared folder so the Mac side can read them.
rem Double-click this file on the VM (from the VMware shared folder or the local
rem copy). No arguments needed. It only READS the local run dir and writes a few
rem small text files into <share>\.wxmacro\diag-vm\ - it never touches state.
rem All text is ASCII on purpose (cmd.exe codepage safe).
setlocal enabledelayedexpansion

call "%~dp0_ensure_local.bat"
if not defined WXMACRO_RUN_DIR goto :fail
if not defined WXMACRO_SRC goto :fail

set "OUT=%WXMACRO_SRC%\.wxmacro\diag-vm"
if not exist "%OUT%" mkdir "%OUT%" 2>nul
if not exist "%OUT%" (
  echo ERROR: cannot write to "%OUT%".
  echo Is the VMware shared folder read-only?
  pause
  exit /b 1
)

set "WX=%WXMACRO_RUN_DIR%\.wxmacro"

echo === wxmacro VM diagnostics ===
echo run dir: %WXMACRO_RUN_DIR%
echo share  : %WXMACRO_SRC%
echo out    : %OUT%
echo.

rem --- 1) state / mission snapshots: sched_error and phase live here ---
if exist "%WX%\state.json" copy /y "%WX%\state.json" "%OUT%\state.json" >nul
if exist "%WX%\mission.json" copy /y "%WX%\mission.json" "%OUT%\mission.json" >nul
if exist "%WX%\mission.log" copy /y "%WX%\mission.log" "%OUT%\mission.log" >nul
if exist "%WX%\webui.port" copy /y "%WX%\webui.port" "%OUT%\webui.port" >nul

rem --- 1b) console service stdout/stderr tails (2026-11-24 crash diagnosis) ---
if exist "%WX%\logs\web-console.err.log" powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -LiteralPath '%WX%\logs\web-console.err.log' -Tail 200 | Set-Content -LiteralPath '%OUT%\web-console-err-tail.txt' -Encoding UTF8"
if exist "%WX%\logs\web-console.out.log" powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -LiteralPath '%WX%\logs\web-console.out.log' -Tail 100 | Set-Content -LiteralPath '%OUT%\web-console-out-tail.txt' -Encoding UTF8"

rem --- 1c) python processes + who owns the console port (stale-process / native-crash diagnosis) ---
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$p = '%OUT%\processes.txt';" ^
  "Set-Content -LiteralPath $p -Encoding UTF8 -Value '=== python processes ===';" ^
  "Get-CimInstance Win32_Process -Filter \"name='python.exe'\" | ForEach-Object { Add-Content -LiteralPath $p -Encoding UTF8 -Value ('pid=' + $_.ProcessId + ' cmd=' + $_.CommandLine) };" ^
  "Add-Content -LiteralPath $p -Encoding UTF8 -Value '=== console port listeners ===';" ^
  "$pf='%WX%\webui.port'; $pn=8765; if(Test-Path -LiteralPath $pf){$t=(Get-Content -LiteralPath $pf -Raw).Trim(); if($t -match '^\d+$'){$pn=[int]$t}}; Add-Content -LiteralPath $p -Encoding UTF8 -Value ('checking port ' + $pn); Get-NetTCPConnection -LocalPort $pn -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $pr = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; Add-Content -LiteralPath $p -Encoding UTF8 -Value ('pid=' + $_.OwningProcess + ' name=' + $(if ($pr) { $pr.ProcessName } else { '?' })) };"

rem --- 1d) consolidated no-send snapshot: status/tasks/WeChat windows/events ---
if exist "%~dp0export_vm_diag.ps1" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0export_vm_diag.ps1" -RunDir "%WXMACRO_RUN_DIR%" -OutDir "%OUT%"
) else (
  echo WARN: export_vm_diag.ps1 missing in "%~dp0" - run sync first.
)

rem --- 1e) auto-update task trigger/result and runner log tail ---
schtasks /Query /TN "wxmacro-daily-update" /V /FO LIST > "%OUT%\auto-update-task.txt" 2>&1
if exist "%WX%\logs\hourly-update.log" powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -LiteralPath '%WX%\logs\hourly-update.log' -Tail 160 | Set-Content -LiteralPath '%OUT%\auto-update-log-tail.txt' -Encoding UTF8"

rem --- 2) newest daily ledger, last 400 lines ---
set "NEWEST="
for /f "delims=" %%F in ('dir /b /o-d "%WX%\logs\*.jsonl" 2^>nul') do (
  if not defined NEWEST set "NEWEST=%%F"
)
if defined NEWEST (
  echo newest log: !NEWEST!
  powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Content -LiteralPath '%WX%\logs\!NEWEST!' -Tail 400 | Set-Content -LiteralPath '%OUT%\log-tail.txt' -Encoding UTF8"
) else (
  echo no ledger found under "%WX%\logs"
)

rem --- 3) environment snapshot (python / packages / os) ---
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$p = '%OUT%\env.txt';" ^
  "$py = '%WXMACRO_RUN_DIR%\.venv\Scripts\python.exe';" ^
  "Set-Content -LiteralPath $p -Encoding UTF8 -Value ('run_dir=' + '%WXMACRO_RUN_DIR%');" ^
  "Add-Content -LiteralPath $p -Encoding UTF8 -Value ('os=' + [Environment]::OSVersion.VersionString);" ^
  "if (Test-Path -LiteralPath $py) { Add-Content -LiteralPath $p -Encoding UTF8 -Value ('python=' + ((& $py -V) 2>&1)); Add-Content -LiteralPath $p -Encoding UTF8 -Value ((& $py -m pip list 2>&1 | Select-String -Pattern 'rapidocr|onnx|pyobjc|pillow|pyyaml|numpy')) } else { Add-Content -LiteralPath $p -Encoding UTF8 -Value 'venv python missing' }"

echo.
echo Files written:
dir /b "%OUT%"
echo.

rem --- 4) running from a local desktop copy? also push the result to the share ---
rem Without this the Mac side never sees the files: the VM keeps state under
rem Desktop\windows\.wxmacro while the Mac only reads the VMware share.
if not "%WXMACRO_SRC:~0,2%"=="\\" (
  set "SHARE_OUT="
  for /d %%D in ("\\vmware-host\Shared Folders\*") do (
    if not defined SHARE_OUT (
      if exist "%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows\wxmacro\scheduler.py" (
        set "SHARE_OUT=%%~D\Qoder\2026-11-18\e1ddaa13\wechat-macro\windows\.wxmacro\diag-vm"
      )
      if not defined SHARE_OUT (
        if exist "%%~D\*\wechat-macro\windows\wxmacro\scheduler.py" (
          for /d %%P in ("%%~D\*\wechat-macro\windows") do set "SHARE_OUT=%%~fP\.wxmacro\diag-vm"
        )
      )
    )
  )
  if defined SHARE_OUT (
    if not exist "!SHARE_OUT!" mkdir "!SHARE_OUT!" 2>nul
    robocopy "%OUT%" "!SHARE_OUT!" /E /NFL /NDL /NJH /NJS /NP >nul
    if errorlevel 8 (
      echo WARN: could not copy to the shared folder: !SHARE_OUT!
    ) else (
      echo Copied to shared folder: !SHARE_OUT!
    )
  ) else (
    echo WARN: no VMware shared folder found; the files stay local to this VM.
  )
) else (
  echo Source is the shared folder itself; nothing to copy.
)

echo.
echo Done. Tell the Mac side: diag-vm is ready.
pause
exit /b 0

:fail
echo ERROR: cannot resolve the local run dir or the shared source.
echo Run this file from the VMware shared folder, the same way you run sync.
pause
exit /b 1
