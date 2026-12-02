param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
if ($root.StartsWith('\\')) {
    Write-Host 'ERROR: start.ps1 is running directly from a UNC share.'
    Write-Host 'Use start.bat instead - it mirrors the project to a local disk first.'
    exit 1
}
Set-Location -LiteralPath $root

$venv = Join-Path $root '.venv'
$py   = Join-Path $venv 'Scripts\python.exe'
$req  = Join-Path $root 'requirements.txt'
$mark = Join-Path $venv 'deps-ok.txt'
$bootstrap = $null
# Default is "yes": when no 3.9 - 3.12 interpreter exists, install 3.12 silently
# for the current user (no prompt). Set WXMACRO_NO_PY_INSTALL=1 to opt out;
# WXMACRO_NO_PY_INSTALL=0 keeps the default.
$AutoInstall = $true
if ($env:WXMACRO_NO_PY_INSTALL -and $env:WXMACRO_NO_PY_INSTALL -ne '0') {
    $AutoInstall = $false
}

# rapidocr-onnxruntime only ships wheels up to Python 3.12 (1.3.x: <3.12,
# 1.4.x: <3.13). On 3.13+ pip fails with "No matching distribution".
# Only accept 3.9 - 3.12, and prefer the py launcher so a newer python on
# PATH does not win.
$PyMin = [version]'3.9'
$PyMaxExclusive = [version]'3.13'

function Get-PyVersion([string]$exe, [string[]]$pre) {
    # Returns Major.Minor, or $null when the exe/args do not give a python.
    if (-not $pre) { $pre = @() }
    try {
        $out = & $exe @pre -c "import sys; print(sys.version_info[0], sys.version_info[1], sep='.')" 2>$null
    } catch {
        return $null
    }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $line = ($out | Select-Object -First 1)
    if (-not $line) { return $null }
    try { return [version]$line.ToString().Trim() } catch { return $null }
}

function Test-PySupported($ver) {
    return ($ver -and $ver -ge $PyMin -and $ver -lt $PyMaxExclusive)
}

function Find-SupportedPython {
    # The py launcher is the most reliable: name the version explicitly so a
    # newer python on PATH (3.13+) cannot win. Then try pythonX.Y executables,
    # and only at the end fall back to a bare python / python3.
    $tries = @()
    foreach ($v in @('3.12', '3.11', '3.10', '3.9')) {
        $tries += , @('py', @("-$v"))
        $tries += , @("python$v", @())
    }
    $tries += , @('python', @())
    $tries += , @('python3', @())
    foreach ($t in $tries) {
        $ver = Get-PyVersion $t[0] $t[1]
        if (Test-PySupported $ver) {
            return [pscustomobject]@{ Exe = $t[0]; Pre = $t[1]; Version = $ver }
        }
    }

    # A freshly installed interpreter is not on this process's PATH yet, so also
    # probe the default install locations directly.
    $bases = @()
    if ($env:LOCALAPPDATA) { $bases += (Join-Path $env:LOCALAPPDATA 'Programs\Python') }
    $bases += 'C:\'
    foreach ($base in $bases) {
        if (-not (Test-Path -LiteralPath $base)) { continue }
        $dirs = @()
        foreach ($name in @('Python312', 'Python311', 'Python310', 'Python39')) {
            $dirs += (Join-Path $base $name)
        }
        foreach ($d in @(Get-ChildItem -LiteralPath $base -Filter 'Python3*' -Directory -ErrorAction SilentlyContinue)) {
            $dirs += $d.FullName
        }
        foreach ($d in $dirs) {
            $cand = Join-Path $d 'python.exe'
            if (-not (Test-Path -LiteralPath $cand)) { continue }
            $cver = Get-PyVersion $cand @()
            if (Test-PySupported $cver) {
                return [pscustomobject]@{ Exe = $cand; Pre = @(); Version = $cver }
            }
        }
    }
    return $null
}

function Show-PythonHelp {
    Write-Host ''
    Write-Host 'ERROR: no usable Python found. This project needs Python 3.9 - 3.12.'
    Write-Host '       3.13 and newer have no rapidocr-onnxruntime / onnxruntime wheels,'
    Write-Host '       so pip cannot install the OCR backend there.'
    Write-Host ''
    Write-Host 'The automatic install (python.org, current user) was skipped or failed.'
    Write-Host 'Manual fix: install Python 3.12 (3.12.10 is the last release with a'
    Write-Host 'Windows installer) from https://www.python.org/downloads/windows/'
    Write-Host 'tick "Add python.exe to PATH", then run start.bat again.'
    Write-Host ''
    Write-Host 'Interpreters known to the py launcher (py -0p):'
    try { & py -0p 2>$null } catch { Write-Host '  (py launcher not available)' }
    Write-Host ''
    Write-Host 'Current python on PATH:'
    try { & python -c "import sys; print('  ' + sys.version)" 2>$null } catch { Write-Host '  (none)' }
}

function Install-Python312 {
    # 3.12.10 is the last 3.12 that ships a Windows installer; 3.12.11 and
    # later are security-only releases (source tarballs, no .exe).
    $ver = '3.12.10'
    $url = 'https://www.python.org/ftp/python/' + $ver + '/python-' + $ver + '-amd64.exe'
    $tmp = $env:TEMP
    if (-not $tmp) { $tmp = $env:LOCALAPPDATA }
    if (-not $tmp) { $tmp = $root }
    $exe = Join-Path $tmp ('python-' + $ver + '-amd64.exe')

    Write-Host ''
    Write-Host ("No usable Python 3.9 - 3.12 found. Installing Python {0} automatically." -f $ver)
    Write-Host ("  from  : {0}" -f $url)
    Write-Host '  scope : current user only - no admin prompt, existing 3.13/3.15 untouched'
    Write-Host ''
    try {
        if (Test-Path -LiteralPath $exe) { Remove-Item -LiteralPath $exe -Force }
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Write-Host 'Downloading the installer (about 26 MB)...'
        (New-Object Net.WebClient).DownloadFile($url, $exe)
    } catch {
        Write-Host ('ERROR: download failed - {0}' -f $_.Exception.Message)
        return $false
    }
    if (-not (Test-Path -LiteralPath $exe)) {
        Write-Host 'ERROR: the download produced no file.'
        return $false
    }
    if ((Get-Item -LiteralPath $exe).Length -lt 20000000) {
        Write-Host 'ERROR: the download looks truncated (proxy or antivirus interception?).'
        Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue
        return $false
    }

    Write-Host 'Running the installer (silent, may take a minute)...'
    $proc = $null
    try {
        $proc = Start-Process -FilePath $exe -Wait -PassThru -ArgumentList @(
            '/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_test=0',
            'Include_doc=0', 'Include_launcher=1', 'InstallLauncherAllUsers=0',
            'Shortcuts=0')
    } catch {
        Write-Host ('ERROR: could not run the installer - {0}' -f $_.Exception.Message)
        return $false
    }
    $code = 0
    if ($proc) { $code = $proc.ExitCode }
    if ($code -eq 1602) {
        Write-Host 'ERROR: the installer was cancelled.'
        return $false
    }
    if ($code -eq 1603) {
        Write-Host 'ERROR: the installer failed with code 1603 (fatal).'
        return $false
    }
    Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue

    # The MSI part can finish after the bootstrapper returns: poll instead of
    # checking once.
    for ($i = 0; $i -lt 20; $i++) {
        if (Find-SupportedPython) {
            Write-Host 'Python 3.12 installed.'
            return $true
        }
        Start-Sleep -Seconds 2
    }
    Write-Host 'ERROR: the installer finished but Python 3.12 is still not visible.'
    return $false
}

function Resolve-BootstrapPython {
    # Default is "yes": install Python 3.12 without asking. Set
    # WXMACRO_NO_PY_INSTALL=1 to keep it hands off.
    $found = Find-SupportedPython
    if ($found) { return $found }
    if (-not $AutoInstall) {
        Write-Host 'Python 3.9 - 3.12 not found and auto-install is off (WXMACRO_NO_PY_INSTALL).'
        Show-PythonHelp
        exit 1
    }
    if (-not (Install-Python312)) {
        Show-PythonHelp
        exit 1
    }
    $found = Find-SupportedPython
    if (-not $found) {
        Show-PythonHelp
        exit 1
    }
    return $found
}

# An existing venv built with 3.13+ can never install the OCR backend, and it
# would be reused forever. Detect the mismatch and rebuild it.
if (Test-Path -LiteralPath $py) {
    $venvVer = Get-PyVersion $py @()
    if (-not (Test-PySupported $venvVer)) {
        $shown = 'unknown'
        if ($venvVer) { $shown = $venvVer.ToString() }
        Write-Host ("This .venv uses Python {0}; rebuilding it (need 3.9 - 3.12 for OCR)." -f $shown)
        # Only throw the old venv away once a supported interpreter is actually
        # available - Resolve-BootstrapPython installs 3.12 when missing.
        $bootstrap = Resolve-BootstrapPython
        try {
            Remove-Item -LiteralPath $venv -Recurse -Force
        } catch {
            Write-Host 'ERROR: could not delete the old .venv.'
            Write-Host 'Close any running console window (or .venv\Scripts\python.exe) and retry.'
            Write-Host $_.Exception.Message
            exit 1
        }
    }
}

# 2026-11-24: a .venv copied from another VM can pass the version check above
# yet carry native DLLs (numpy / onnxruntime .pyd) that fail to load here -
# different VC++ runtime, Python patch level or CPU AVX support. OCR imports are
# lazy, so the web page still opens and only a few seconds later does every
# /api/status start failing and the page cry "service died". Probe the actual
# imports now: keep a healthy copied venv, rebuild a broken one on the spot
# instead of letting it fail mysteriously later.
function Test-VenvImports {
    if (-not (Test-Path -LiteralPath $py)) { return $false }
    $expr = 'import yaml, PIL, numpy, rapidocr_onnxruntime'
    try {
        & $py -c $expr 2>$null > $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}
# 2026-11-24: a fresh VM had an EMPTY web-console.err.log and no listener after
# the page opened - a native DLL abort, not a Python traceback. The usual cause
# is a missing Microsoft Visual C++ 2015-2022 Redistributable (x64), which the
# numpy / onnxruntime .pyd files need. Install it automatically (silent, no
# reboot) and re-probe before deciding the venv itself is broken.
function Install-VcRedist {
    $url = 'https://aka.ms/vs/17/release/vc_redist.x64.exe'
    $tmp = $env:TEMP
    if (-not $tmp) { $tmp = $env:LOCALAPPDATA }
    if (-not $tmp) { $tmp = $root }
    $exe = Join-Path $tmp 'vc_redist.x64.exe'
    Write-Host ''
    Write-Host 'Installing Microsoft Visual C++ 2015-2022 Redistributable (x64)...'
    Write-Host '  (silent, may take a minute; no reboot needed)'
    try {
        if (Test-Path -LiteralPath $exe) { Remove-Item -LiteralPath $exe -Force }
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        (New-Object Net.WebClient).DownloadFile($url, $exe)
    } catch {
        Write-Host ('  download failed: ' + $_.Exception.Message)
        Write-Host '  install it manually from https://aka.ms/vs/17/release/vc_redist.x64.exe'
        return $false
    }
    if (-not (Test-Path -LiteralPath $exe)) {
        Write-Host '  download produced no file.'
        return $false
    }
    if ((Get-Item -LiteralPath $exe).Length -lt 10000000) {
        Write-Host '  download looks truncated (proxy or antivirus?).'
        Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue
        return $false
    }
    $proc = $null
    try {
        # Admin rights are needed. start.bat can be run elevated; if not, the
        # redist exits non-zero and we tell the user what to do.
        $proc = Start-Process -FilePath $exe -Wait -PassThru -ArgumentList @(
            '/install', '/quiet', '/norestart')
    } catch {
        Write-Host ('  installer failed to launch: ' + $_.Exception.Message)
        return $false
    }
    $code = 0
    if ($proc) { $code = $proc.ExitCode }
    Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue
    # 0 = installed, 3010 = installed but reboot suggested,
    # 1638 = a newer version is already installed (all fine).
    if ($code -in @(0, 3010, 1638)) {
        Write-Host ('  VC++ runtime ready (installer exit ' + $code + ').')
        return $true
    }
    Write-Host ('  installer exit ' + $code + ' - if this is an access error,')
    Write-Host '  right-click start.bat -> Run as administrator, then try again.'
    return $false
}

if ((Test-Path -LiteralPath $py) -and -not (Test-VenvImports)) {
    Write-Host 'OCR import probe failed - checking the VC++ runtime first...'
    $vcOk = Install-VcRedist
    if ($vcOk -and (Test-VenvImports)) {
        Write-Host 'OCR imports OK after installing the VC++ runtime - keeping this .venv.'
    } else {
        Write-Host 'The copied .venv is still broken; rebuilding it on this machine...'
        try {
            Remove-Item -LiteralPath $venv -Recurse -Force
        } catch {
            Write-Host 'ERROR: could not delete the broken .venv.'
            Write-Host $_.Exception.Message
            exit 1
        }
    }
}

# Re-install if the marker is missing or requirements.txt changed after it.
# A half-finished install must not be mistaken for a ready venv.
$needDeps = -not (Test-Path -LiteralPath $mark)
if (-not $needDeps) {
    $needDeps = (Get-Item -LiteralPath $req).LastWriteTime -gt (Get-Item -LiteralPath $mark).LastWriteTime
}

if ($needDeps) {
    Write-Host 'Preparing venv and dependencies (first run only)...'
    if (-not (Test-Path -LiteralPath $py)) {
        if (-not $bootstrap) { $bootstrap = Resolve-BootstrapPython }
        $label = (@($bootstrap.Exe) + @($bootstrap.Pre)) -join ' '
        Write-Host ("Using Python {0} ({1})" -f $bootstrap.Version, $label)
        $preArgs = @($bootstrap.Pre)
        & $bootstrap.Exe @preArgs -m venv $venv
        if (-not (Test-Path -LiteralPath $py)) {
            Write-Host "ERROR: venv creation failed in $venv."
            Write-Host 'Make sure the run directory is on a local disk and writable.'
            exit 1
        }
    }
    & $py -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: pip upgrade failed (code $LASTEXITCODE)."
        exit 1
    }
    & $py -m pip install -r $req
    if ($LASTEXITCODE -ne 0) {
        $usedVer = Get-PyVersion $py @()
        Write-Host ''
        Write-Host ("ERROR: dependency install failed (code {0}) - python {1}." -f $LASTEXITCODE, $usedVer)
        Write-Host 'If the log says "Requires-Python" or "No matching distribution" for'
        Write-Host 'rapidocr-onnxruntime / onnxruntime, the interpreter is too new:'
        Write-Host 'install Python 3.12, delete the .venv folder, run start.bat again.'
        Write-Host 'Only if the log shows timeouts / TLS errors, check network access.'
        exit 1
    }
    Set-Content -LiteralPath $mark -Value (Get-Date -Format o)
    Write-Host 'Dependencies ready.'
}

$portFile = Join-Path $root '.wxmacro\webui.port'
# 2026-11-24: a copied VM used to die a few seconds after the page opened and
# left no trace at all (Start-Process had no stderr capture, the minimized
# window just vanished). Route both streams to disk so the crash is visible,
# and let the VM diagnostics bat ship the tails back to the Mac side.
$logDir = Join-Path $root '.wxmacro\logs'
$outLog = Join-Path $logDir 'web-console.out.log'
$errLog = Join-Path $logDir 'web-console.err.log'
$freshStart = $false
$api = $null

if (Test-Path $portFile) {
    $p = (Get-Content $portFile -Raw).Trim()
    try {
        Invoke-RestMethod -Uri "http://127.0.0.1:$p/api/status" -TimeoutSec 2 | Out-Null
        $api = "http://127.0.0.1:$p"
        Write-Host "Reusing running console: $api"
    } catch {}
}

if (-not $api) {
    Write-Host 'Starting console service...'
    $freshStart = $true
    # A folder copied from another VM can carry a stale webui.port. Only trust a
    # port written by the process we start here, otherwise the readiness loop
    # keeps probing a dead port and the browser opens the wrong address.
    if (Test-Path -LiteralPath $portFile) {
        Remove-Item -LiteralPath $portFile -Force -ErrorAction SilentlyContinue
    }
    if (-not (Test-Path -LiteralPath $logDir)) {
        New-Item -ItemType Directory -Path $logDir -Force | Out-Null
    }
    # PS 5.1: -WindowStyle and -RedirectStandard* are in MUTUALLY EXCLUSIVE
    # parameter sets. Combining them throws "Parameter set cannot be resolved"
    # and the process never starts. Let cmd.exe do the stream redirection, and
    # keep the launching process minimized so its console never covers WeChat.
    # Both streams go to DIFFERENT files (Start-Process / cmd refuse one file).
    $launch = '/c ""' + $py + '" -m wxmacro web --no-browser > "' + $outLog + '" 2> "' + $errLog + '""'
    Start-Process -FilePath $env:ComSpec -ArgumentList $launch -WorkingDirectory $root -WindowStyle Minimized
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $portFile) {
            $p = (Get-Content $portFile -Raw).Trim()
            try {
                Invoke-RestMethod -Uri "http://127.0.0.1:$p/api/status" -TimeoutSec 1 | Out-Null
                $api = "http://127.0.0.1:$p"
                break
            } catch {}
        }
    }
}

if (-not $api) {
    Write-Host 'Console failed to start. Run doctor.bat to check the environment.'
    exit 1
}

Write-Host "Console: $api/"
# 2026-12-02: the hourly update task restarts the console every hour; opening a
# browser tab each time would pile up 20+ tabs a day, so -NoBrowser skips it.
if (-not $NoBrowser) { Start-Process "$api/" }

try {
    Invoke-RestMethod -Method Post -Uri "$api/api/scheduler/start" -TimeoutSec 5 | Out-Null
    Write-Host 'scheduler started (mission auto-started with it)'
} catch { Write-Host "scheduler start failed: $_" }

Invoke-RestMethod -Uri "$api/api/status" -TimeoutSec 5 | ConvertTo-Json -Depth 6

# 2026-11-24: "page opens, then a few seconds later it says the service is
# down" is exactly 3 failed 2s /api/status polls. autostart_scheduler kicks off
# the mission, first OCR lazy-imports rapidocr-onnxruntime, and a copied or
# broken .venv can abort the whole interpreter there. Probe after that window
# and print the captured traceback instead of leaving the user guessing.
Write-Host 'Waiting 8s for the alive check (scheduler / OCR load in this window)...'
Start-Sleep -Seconds 8
# 2026-11-24: a single 3s /api/status timeout was reported as "service died" even
# though the process was alive - first OCR load + first stats ledger scan can make
# one status call slow. Retry 3x, and check the listener separately so we can tell
# "slow status" apart from "process really gone" instead of scaring the user into
# deleting a healthy .venv.
$alive = $false
$lastErr = ''
for ($probe = 0; $probe -lt 3; $probe++) {
    try {
        Invoke-RestMethod -Uri "$api/api/status" -TimeoutSec 3 | Out-Null
        $alive = $true
        break
    } catch {
        $lastErr = $_.Exception.Message
        if ($probe -lt 2) { Start-Sleep -Seconds 1 }
    }
}
if ($alive) {
    Write-Host 'Alive check (8s): OK - console is still serving.'
} else {
    # Does anything still LISTEN on the port? If yes, the process is alive but
    # the HTTP worker is busy; do NOT call it a crash.
    $listening = $false
    try {
        $portNum = $api -replace '^.*:(\d+).*$', '$1'
        $listening = [bool](Get-NetTCPConnection -LocalPort $portNum -State Listen -ErrorAction SilentlyContinue)
    } catch {}
    Write-Host ''
    if ($listening) {
        Write-Host 'WARNING: /api/status was slow on 3 tries, but the console is still listening.'
        Write-Host 'This is a busy HTTP worker (OCR load / first ledger scan), NOT a crash.'
        Write-Host 'The page will answer in a few seconds. Do NOT delete .venv for this.'
        exit 0
    }
    Write-Host 'WARNING: console process is gone (no listener, 3x status failed).'
    if (-not $freshStart) {
        Write-Host 'NOTE: an existing service was reused; the logs below may be from an earlier run.'
    }
    foreach ($f in @($errLog, $outLog)) {
        if (Test-Path -LiteralPath $f) {
            Write-Host ('--- ' + $f + ' (tail 40) ---')
            Get-Content -LiteralPath $f -Tail 40 -ErrorAction SilentlyContinue
        }
    }
    Write-Host ''
    Write-Host 'Last probe error: ' + $lastErr
    Write-Host 'An EMPTY web-console.err.log + no listener means a native crash'
    Write-Host '(OCR / onnxruntime DLL), not a Python traceback. Try, in order:'
    Write-Host '  1) install Microsoft Visual C++ 2015-2022 Redistributable (x64)'
    Write-Host '  2) delete the copied .venv and run start.bat again (rebuild deps)'
    Write-Host '  3) use Python 3.12 (3.13 has no onnxruntime wheel), then doctor.bat'
    Write-Host 'Then run the VM diagnostics bat to ship these logs back.'
    exit 1
}
