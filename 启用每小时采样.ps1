$ErrorActionPreference = 'Stop'
$name = 'Lux-AI-Topic-Radar-Hourly'
$script = Join-Path $PSScriptRoot 'radar.py'
$arguments = '-X utf8 "' + $script + '" pulse'
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing) {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions.Arguments -notin @($arguments, ('-X utf8 "' + $script + '" tick'))) {
        throw "同名任务指向其他程序，请检查 $name"
    }
    $python = $existing.Actions.Execute
} else {
    $python = (Get-Command pythonw.exe -ErrorAction Stop).Source
}
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $PSScriptRoot
$next = (Get-Date).AddMinutes(1)
$next = $next.AddSeconds(-$next.Second)
$trigger = New-ScheduledTaskTrigger -Once -At $next -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 50)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
if ($existing) {
    Set-ScheduledTask -TaskName $name -Action $action -Trigger $trigger | Out-Null
} else {
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
}
Get-ScheduledTaskInfo -TaskName $name | Select-Object TaskName,NextRunTime
