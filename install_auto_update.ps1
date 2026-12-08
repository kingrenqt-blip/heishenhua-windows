param([string]$TaskName = 'wxmacro-daily-update')

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$stateDir = Join-Path $root '.wxmacro'
$scheduleFile = Join-Path $stateDir 'auto_update_schedule.json'
$legacyTimeFile = Join-Path $stateDir 'auto_update_time.txt'
$runner = Join-Path $root 'hourly-update-restart.ps1'

function Read-UpdateSchedule {
    $schedule = [ordered]@{
        frequency = 'daily'
        time = '04:00'
        minute = 0
        weekday = 1
        month_day = 1
        once_at = ''
    }
    if (Test-Path -LiteralPath $legacyTimeFile) {
        $legacy = (Get-Content -LiteralPath $legacyTimeFile -Raw).Trim()
        $legacyMatch = [regex]::Match($legacy, '^(\d{1,2}):(\d{1,2})$')
        if ($legacyMatch.Success) {
            $schedule.time = $legacy
            $schedule.minute = [int]$legacyMatch.Groups[2].Value
        }
    }
    if (Test-Path -LiteralPath $scheduleFile) {
        try {
            $saved = Get-Content -LiteralPath $scheduleFile -Raw | ConvertFrom-Json
            foreach ($key in @($schedule.Keys)) {
                if ($saved.PSObject.Properties.Name -contains $key) {
                    $schedule[$key] = $saved.$key
                }
            }
            # Legacy schedule has no minute field: fall back to the minute of time.
            if (-not ($saved.PSObject.Properties.Name -contains 'minute')) {
                $timeMatch = [regex]::Match(([string]$schedule.time).Trim(), '^(\d{1,2}):(\d{1,2})$')
                if ($timeMatch.Success) { $schedule.minute = [int]$timeMatch.Groups[2].Value }
            }
        } catch {
            Write-Warning ('Invalid auto_update_schedule.json; using defaults/legacy time: ' + $_.Exception.Message)
        }
    }
    return $schedule
}

function Get-NextDaily([datetime]$now, [timespan]$at) {
    $candidate = $now.Date.Add($at)
    if ($candidate -le $now) { $candidate = $candidate.AddDays(1) }
    return $candidate
}

function Get-NextHourly([datetime]$now, [int]$minute) {
    $candidate = $now.Date.AddHours($now.Hour).AddMinutes($minute)
    if ($candidate -le $now) { $candidate = $candidate.AddHours(1) }
    return $candidate
}

function Get-NextWeekly([datetime]$now, [timespan]$at, [int]$weekday) {
    $targetDay = $weekday % 7
    $days = ($targetDay - [int]$now.DayOfWeek + 7) % 7
    $candidate = $now.Date.AddDays($days).Add($at)
    if ($candidate -le $now) { $candidate = $candidate.AddDays(7) }
    return $candidate
}

function Get-NextMonthly([datetime]$now, [timespan]$at, [int]$monthDay) {
    $first = $now.Date.AddDays(1 - $now.Day)
    for ($i = 0; $i -lt 14; $i++) {
        $month = $first.AddMonths($i)
        if ($monthDay -le [datetime]::DaysInMonth($month.Year, $month.Month)) {
            $candidate = $month.AddDays($monthDay - 1).Add($at)
            if ($candidate -gt $now) { return $candidate }
        }
    }
    throw 'Could not find the next monthly run date.'
}

try {
    if (-not (Test-Path -LiteralPath $runner)) { throw ('Missing runner: ' + $runner) }
    $schedule = Read-UpdateSchedule
    $frequency = ([string]$schedule.frequency).ToLowerInvariant()
    if (@('hourly', 'daily', 'weekly', 'monthly', 'once') -notcontains $frequency) {
        throw ('Unsupported frequency: ' + $frequency)
    }
    $timeMatch = [regex]::Match(([string]$schedule.time).Trim(), '^(\d{1,2}):(\d{1,2})$')
    if (-not $timeMatch.Success) { throw 'Time must be HH:MM.' }
    $hour = [int]$timeMatch.Groups[1].Value
    $minute = [int]$timeMatch.Groups[2].Value
    if ($hour -gt 23 -or $minute -gt 59) { throw 'Time must be HH:MM (00:00-23:59).' }
    $at = New-TimeSpan -Hours $hour -Minutes $minute
    $weekday = [int]$schedule.weekday
    $monthDay = [int]$schedule.month_day
    $minute = [int]$schedule.minute
    if ($weekday -lt 1 -or $weekday -gt 7) { throw 'Weekday must be 1-7 (Monday-Sunday).' }
    if ($monthDay -lt 1 -or $monthDay -gt 31) { throw 'Month day must be 1-31.' }
    if ($minute -lt 0 -or $minute -gt 59) { throw 'Minute must be 0-59.' }

    $now = Get-Date
    $onceAt = $null
    if ($frequency -eq 'once') {
        $onceText = ([string]$schedule.once_at).Trim().Replace(' ', 'T')
        $onceAt = [datetime]::ParseExact($onceText, 'yyyy-MM-ddTHH:mm',
            [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None)
        if ($onceAt -le $now) {
            $old = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            if ($old) { Disable-ScheduledTask -TaskName $TaskName | Out-Null }
            Write-Output 'One-time schedule is in the past; task disabled and not re-armed.'
            exit 0
        }
        $start = $onceAt
    } elseif ($frequency -eq 'hourly') {
        $start = Get-NextHourly $now $minute
    } elseif ($frequency -eq 'weekly') {
        $start = Get-NextWeekly $now $at $weekday
    } elseif ($frequency -eq 'monthly') {
        $start = Get-NextMonthly $now $at $monthDay
    } else {
        $start = Get-NextDaily $now $at
    }
    $startBoundary = $start.ToString('yyyy-MM-ddTHH:mm:ss')

    $monthElements = '<January /><February /><March /><April /><May /><June /><July /><August /><September /><October /><November /><December />'
    if ($frequency -eq 'once') {
        $triggerXml = '<TimeTrigger><StartBoundary>' + $startBoundary + '</StartBoundary><Enabled>true</Enabled></TimeTrigger>'
    } elseif ($frequency -eq 'hourly') {
        $triggerXml = '<TimeTrigger><Repetition><Interval>PT1H</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>' + $startBoundary + '</StartBoundary><Enabled>true</Enabled></TimeTrigger>'
    } elseif ($frequency -eq 'daily') {
        $triggerXml = '<CalendarTrigger><StartBoundary>' + $startBoundary + '</StartBoundary><Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>'
    } elseif ($frequency -eq 'weekly') {
        $dayNames = @('Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')
        $dayElement = $dayNames[$weekday % 7]
        $triggerXml = '<CalendarTrigger><StartBoundary>' + $startBoundary + '</StartBoundary><Enabled>true</Enabled><ScheduleByWeek><DaysOfWeek><' + $dayElement + ' /></DaysOfWeek><WeeksInterval>1</WeeksInterval></ScheduleByWeek></CalendarTrigger>'
    } else {
        $triggerXml = '<CalendarTrigger><StartBoundary>' + $startBoundary + '</StartBoundary><Enabled>true</Enabled><ScheduleByMonth><DaysOfMonth><Day>' + $monthDay + '</Day></DaysOfMonth><Months>' + $monthElements + '</Months></ScheduleByMonth></CalendarTrigger>'
    }

    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -Quiet' -f $runner
    $identityXml = [Security.SecurityElement]::Escape($identity)
    $argumentsXml = [Security.SecurityElement]::Escape($arguments)
    $rootXml = [Security.SecurityElement]::Escape($root)
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>wxmacro scheduled code pull and console restart</Description></RegistrationInfo>
  <Triggers>$triggerXml</Triggers>
  <Principals><Principal id="Author"><UserId>$identityXml</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>powershell.exe</Command><Arguments>$argumentsXml</Arguments><WorkingDirectory>$rootXml</WorkingDirectory></Exec></Actions>
</Task>
"@
    Register-ScheduledTask -TaskName $TaskName -Xml $xml -Force | Out-Null
    $oldHourly = Get-ScheduledTask -TaskName 'wxmacro-hourly-update' -ErrorAction SilentlyContinue
    if ($oldHourly) { Unregister-ScheduledTask -TaskName 'wxmacro-hourly-update' -Confirm:$false }

    $task = Get-ScheduledTask -TaskName $TaskName
    if (-not $task -or $task.State -eq 'Disabled') { throw 'Task verification failed: task is missing or disabled.' }
    $actionCount = @($task.Actions | Where-Object { $_.Execute -ieq 'powershell.exe' }).Count
    if ($actionCount -lt 1) { throw 'Task verification failed: PowerShell action is missing.' }
    $info = $task | Get-ScheduledTaskInfo
    Write-Output ('TaskName=' + $TaskName)
    Write-Output ('Frequency=' + $frequency)
    Write-Output ('State=' + $task.State)
    Write-Output ('NextRunTime=' + $info.NextRunTime)
    Write-Output ('LastRunTime=' + $info.LastRunTime)
    Write-Output ('LastTaskResult=' + $info.LastTaskResult)
    Write-Output ('WorkingDirectory=' + $root)
    exit 0
} catch {
    Write-Output ('ERROR: ' + $_.Exception.Message)
    exit 1
}
