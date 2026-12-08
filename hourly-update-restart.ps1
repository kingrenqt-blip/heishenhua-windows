# Scheduled maintenance for the Windows VM (hourly/daily/weekly/monthly/one-time).
#
# Runs 拉取代码并重启.bat --quiet:
#   1) pull the latest code from GitHub (git fetch + reset, zip fallback)
#   2) stop the stale console process
#   3) start a fresh console without opening a browser tab
#
# Invoked by the "wxmacro-daily-update" scheduled task created by
# 安装每小时更新任务.bat (file name kept for compatibility).
# Log: .wxmacro\logs\hourly-update.log
param([switch]$Quiet)

$root = $PSScriptRoot
$logDir = Join-Path $root '.wxmacro\logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$log = Join-Path $logDir 'hourly-update.log'

function Write-Log([string]$msg) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -LiteralPath $log -Value $line -Encoding UTF8
    if (-not $Quiet) { Write-Host $line }
}

$bat = Join-Path $root '拉取代码并重启.bat'
if (-not (Test-Path -LiteralPath $bat)) {
    Write-Log ('ERROR: not found: ' + $bat)
    exit 1
}

# A manual pull or the previous scheduled run may still be restarting the console;
# killing it again would leave nothing running. Skip when a run is in flight.
$lock = Join-Path $env:TEMP 'wxmacro_hourly_update.lock'
if (Test-Path -LiteralPath $lock) {
    $age = (Get-Date) - (Get-Item -LiteralPath $lock).LastWriteTime
    if ($age.TotalMinutes -lt 10) {
        Write-Log 'previous run still in progress, skip this run'
        exit 0
    }
}
Set-Content -LiteralPath $lock -Value (Get-Date -Format o)

$rc = 1
try {
    Write-Log 'auto update: start'
    & cmd.exe /c "`"$bat`" --quiet" 2>&1 | ForEach-Object { Write-Log $_ }
    $rc = $LASTEXITCODE
} catch {
    Write-Log ('ERROR: ' + $_)
} finally {
    Remove-Item -LiteralPath $lock -Force -ErrorAction SilentlyContinue
}
Write-Log ('auto update: done rc=' + $rc)
exit $rc
