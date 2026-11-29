param(
    [Parameter(Mandatory = $true)][string]$RunDir,
    [Parameter(Mandatory = $true)][string]$OutDir
)

$ErrorActionPreference = 'SilentlyContinue'

if (-not (Test-Path -LiteralPath $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
}

$wx = Join-Path $RunDir '.wxmacro'
$portFile = Join-Path $wx 'webui.port'
$apiBase = $null
$portRaw = ''

if (Test-Path -LiteralPath $portFile) {
    $portRaw = (Get-Content -LiteralPath $portFile -Raw).Trim()
    if ($portRaw -match '^\d+$') {
        $apiBase = "http://127.0.0.1:$portRaw"
    }
}

# --- 1) HTTP snapshots: status / tasks / recent logs -------------------------
"port_file=$portRaw" | Set-Content -LiteralPath (Join-Path $OutDir 'api.txt') -Encoding UTF8
"api_base=$apiBase" | Add-Content -LiteralPath (Join-Path $OutDir 'api.txt') -Encoding UTF8

foreach ($endpoint in @('status', 'tasks', 'logs')) {
    $outFile = Join-Path $OutDir ("api-$endpoint.json")
    try {
        if (-not $apiBase) { throw 'no valid webui.port' }
        $payload = Invoke-RestMethod -Uri "$apiBase/api/$endpoint" -TimeoutSec 6
        $payload | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $outFile -Encoding UTF8
        "OK /api/$endpoint" | Add-Content -LiteralPath (Join-Path $OutDir 'api.txt') -Encoding UTF8
    } catch {
        ("ERROR /api/$endpoint : " + $_.Exception.Message) | Add-Content -LiteralPath (Join-Path $OutDir 'api.txt') -Encoding UTF8
        ("ERROR /api/$endpoint : " + $_.Exception.Message) | Set-Content -LiteralPath $outFile -Encoding UTF8
    }
}

# --- 2) WeChat processes and top-level windows ------------------------------
$procFile = Join-Path $OutDir 'wechat-windows.txt'
'=== WeChat-like processes ===' | Set-Content -LiteralPath $procFile -Encoding UTF8
Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'WeChat|Weixin' } | ForEach-Object {
    Add-Content -LiteralPath $procFile -Encoding UTF8 -Value ("pid=" + $_.ProcessId + " name=" + $_.Name + " cmd=" + $_.CommandLine)
}
'=== python processes ===' | Add-Content -LiteralPath $procFile -Encoding UTF8
Get-CimInstance Win32_Process -Filter "name='python.exe'" | ForEach-Object {
    Add-Content -LiteralPath $procFile -Encoding UTF8 -Value ("pid=" + $_.ProcessId + " cmd=" + $_.CommandLine)
}
'=== top-level windows with WeChat class/title ===' | Add-Content -LiteralPath $procFile -Encoding UTF8

$winCode = @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public class WxWinEnum {
  public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr lParam);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr hWnd, StringBuilder buf, int max);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hWnd, StringBuilder buf, int max);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
}
'@
try {
    Add-Type -TypeDefinition $winCode -ErrorAction Stop
    $script:WxWinRows = New-Object System.Collections.ArrayList
    $script:WxTitlePattern = 'WeChat|Weixin|' + [string][char]0x5Fae + [string][char]0x4FE1
    $callback = [WxWinEnum+EnumWindowsProc] {
        param($hwnd, $lparam)
        $clsBuf = New-Object System.Text.StringBuilder 256
        $txtBuf = New-Object System.Text.StringBuilder 512
        [void][WxWinEnum]::GetClassName($hwnd, $clsBuf, 256)
        [void][WxWinEnum]::GetWindowText($hwnd, $txtBuf, 512)
        $cls = $clsBuf.ToString()
        $txt = $txtBuf.ToString()
        if ($cls -match 'WeChat|Weixin' -or $txt -match $script:WxTitlePattern) {
            $pidOut = [uint32]0
            [void][WxWinEnum]::GetWindowThreadProcessId($hwnd, [ref]$pidOut)
            $row = "hwnd=$hwnd pid=$pidOut visible=" + [WxWinEnum]::IsWindowVisible($hwnd) + " minimized=" + [WxWinEnum]::IsIconic($hwnd) + " class=$cls title=$txt"
            [void]$script:WxWinRows.Add($row)
        }
        return $true
    }
    [void][WxWinEnum]::EnumWindows($callback, [IntPtr]::Zero)
    if ($script:WxWinRows.Count -eq 0) {
        Add-Content -LiteralPath $procFile -Encoding UTF8 -Value 'NO WeChat-like top-level window found'
    } else {
        $script:WxWinRows | ForEach-Object { Add-Content -LiteralPath $procFile -Encoding UTF8 -Value $_ }
    }
} catch {
    Add-Content -LiteralPath $procFile -Encoding UTF8 -Value ("WINDOW_ENUM_ERROR: " + $_.Exception.Message)
}

# --- 3) Event counts and matching tails -------------------------------------
$logDir = Join-Path $wx 'logs'
$logFiles = @()
$missionLog = Join-Path $wx 'mission.log'
if (Test-Path -LiteralPath $missionLog) { $logFiles += $missionLog }
$newestLedger = Get-ChildItem -LiteralPath $logDir -Filter '*.jsonl' -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($newestLedger) { $logFiles += $newestLedger.FullName }
foreach ($f in @((Join-Path $logDir 'web-console.err.log'), (Join-Path $logDir 'web-console.out.log'))) {
    if (Test-Path -LiteralPath $f) { $logFiles += $f }
}

$patterns = @(
    'waiting-window', 'sched_crash', 'task_error', 'layout_changed', 'task_fire',
    'sent', 'routine', 'skipped_quiet', 'halted_limit', 'guard_wrong_chat',
    'act_failed', 'worldboss_not_in_group', 'zhengba_halt', 'scheduler',
    'mission', 'cfg_reload_failed', 'scheduler_autostart_failed'
)

$countFile = Join-Path $OutDir 'event-counts.txt'
'=== event counts across mission.log + newest ledger + console logs ===' | Set-Content -LiteralPath $countFile -Encoding UTF8
foreach ($pattern in $patterns) {
    $n = 0
    foreach ($f in $logFiles) {
        $n += @(Select-String -LiteralPath $f -Pattern $pattern -SimpleMatch -ErrorAction SilentlyContinue).Count
    }
    Add-Content -LiteralPath $countFile -Encoding UTF8 -Value ("$pattern=$n")
}

$tailFile = Join-Path $OutDir 'event-tail.txt'
'=== last 150 matching lines ===' | Set-Content -LiteralPath $tailFile -Encoding UTF8
$matchesAll = @()
foreach ($f in $logFiles) {
    $matchesAll += @(Select-String -LiteralPath $f -Pattern $patterns -SimpleMatch -ErrorAction SilentlyContinue)
}
$matchesAll | Sort-Object { $_.Path + ':' + $_.LineNumber } | Select-Object -Last 150 | ForEach-Object {
    Add-Content -LiteralPath $tailFile -Encoding UTF8 -Value ($_.Path + ':' + $_.LineNumber + ': ' + $_.Line)
}

# --- 4) Raw config lines that control auto-start / target selection ---------
$cfgFile = Join-Path $RunDir 'config.yaml'
$cfgOut = Join-Path $OutDir 'config-keys.txt'
'=== config keys relevant to no-send diagnosis ===' | Set-Content -LiteralPath $cfgOut -Encoding UTF8
if (Test-Path -LiteralPath $cfgFile) {
    Select-String -LiteralPath $cfgFile -Pattern 'autostart_scheduler|follow_scheduler|owner:|title_hint:|max_explores_per_location|daily_budget' |
        ForEach-Object { Add-Content -LiteralPath $cfgOut -Encoding UTF8 -Value ($_.LineNumber.ToString() + ': ' + $_.Line.Trim()) }
} else {
    Add-Content -LiteralPath $cfgOut -Encoding UTF8 -Value 'config.yaml not found'
}

# --- 5) Human-readable summary ---------------------------------------------
$summaryFile = Join-Path $OutDir 'SUMMARY-no-send.txt'
$summary = New-Object System.Collections.ArrayList
[void]$summary.Add('=== no-send diagnosis summary ===')
[void]$summary.Add("run_dir=$RunDir")
[void]$summary.Add("api_base=$apiBase")

$statusFile = Join-Path $OutDir 'api-status.json'
if (Test-Path -LiteralPath $statusFile) {
    $raw = Get-Content -LiteralPath $statusFile -Raw
    if ($raw -match '^\s*\{') {
        try {
            $st = $raw | ConvertFrom-Json
            [void]$summary.Add("scheduler_running=" + [bool]$st.scheduler.running)
            if ($st.scheduler.error) {
                [void]$summary.Add("scheduler_error=" + ($st.scheduler.error | ConvertTo-Json -Compress -Depth 6))
            } else {
                [void]$summary.Add('scheduler_error=none')
            }
            [void]$summary.Add("mission_running=" + [bool]$st.mission.running + " phase=" + $st.mission.phase)
            [void]$summary.Add("mission_error=" + ($st.mission.error | ConvertTo-Json -Compress -Depth 6))
            [void]$summary.Add("sent_today=" + ($st.sent_today | ConvertTo-Json -Compress -Depth 6))
        } catch {
            [void]$summary.Add('status_json_parse_error=' + $_.Exception.Message)
        }
    } else {
        [void]$summary.Add('status_unreachable=' + $raw.Trim())
    }
}

$tasksFile = Join-Path $OutDir 'api-tasks.json'
if (Test-Path -LiteralPath $tasksFile) {
    $raw = Get-Content -LiteralPath $tasksFile -Raw
    if ($raw -match '^\s*\{') {
        try {
            $td = $raw | ConvertFrom-Json
            $rows = @($td.tasks)
            $enabled = @($rows | Where-Object { $_.enabled })
            $dueRows = @($rows | Where-Object { $_.due })
            [void]$summary.Add("tasks_total=" + $rows.Count + " enabled=" + $enabled.Count + " due_now=" + $dueRows.Count)
            foreach ($r in ($dueRows | Select-Object -First 30)) {
                [void]$summary.Add("DUE " + $r.name + " label=" + $r.label + " today=" + $r.today + "/" + $r.cap + " why=" + $r.due_why)
            }
            $notDue = @($enabled | Where-Object { -not $_.due } | Select-Object -First 20)
            foreach ($r in $notDue) {
                [void]$summary.Add("WAIT " + $r.name + " why=" + $r.due_why + " last=" + $r.last + " today=" + $r.today + "/" + $r.cap)
            }
        } catch {
            [void]$summary.Add('tasks_json_parse_error=' + $_.Exception.Message)
        }
    } else {
        [void]$summary.Add('tasks_unreachable=' + $raw.Trim())
    }
}

if (Test-Path -LiteralPath $procFile) {
    $winRows = @(Get-Content -LiteralPath $procFile | Where-Object { $_ -like 'hwnd=*' -or $_ -like 'NO WeChat*' -or $_ -like 'WINDOW_ENUM_ERROR:*' })
    [void]$summary.Add("wechat_window_rows=" + $winRows.Count)
    $winRows | Select-Object -First 10 | ForEach-Object { [void]$summary.Add("WIN " + $_) }
}
if (Test-Path -LiteralPath $countFile) {
    Get-Content -LiteralPath $countFile | Select-Object -Skip 1 | ForEach-Object { [void]$summary.Add("COUNT " + $_) }
}

$summary | Set-Content -LiteralPath $summaryFile -Encoding UTF8
Write-Host "No-send diagnostics written to $OutDir"
