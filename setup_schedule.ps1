param([switch]$RunNow, [switch]$Status)
$ErrorActionPreference = 'Stop'
$taskName = 'Lux-AI-Topic-Radar-Tracker'
$taskPath = '\'

if (-not $Status) {
    . (Join-Path $PSScriptRoot 'radar-python.ps1')
    $python = Resolve-RadarPython
    $pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
    if (Test-Path -LiteralPath $pythonw) { $python = $pythonw }
    $cli = Join-Path $PSScriptRoot 'radar_cli.py'
    $action = New-ScheduledTaskAction -Execute $python -Argument ('-X utf8 "{0}" run-once --due' -f $cli) `
        -WorkingDirectory $PSScriptRoot
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Hours 1)
    $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
        -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Force | Out-Null
    if ($RunNow) { Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath }
}

$task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
if ($task) {
    $task | Get-ScheduledTaskInfo | Select-Object TaskName, LastRunTime, NextRunTime, LastTaskResult
} else {
    Write-Host "Scheduled task $taskName has not been installed."
}
