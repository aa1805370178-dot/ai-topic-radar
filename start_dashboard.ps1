param([switch]$NoBrowser, [switch]$NoScheduler)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'radar-python.ps1')
$trackerUrl = 'http://127.0.0.1:8765'
$trackerCli = Join-Path $PSScriptRoot 'radar_cli.py'

function Test-TrackerDashboard {
    try {
        $trackerResponse = Invoke-RestMethod -Uri "$trackerUrl/ping" -TimeoutSec 2
        return $trackerResponse.ok -and $trackerResponse.service -eq 'ai-topic-radar'
    } catch {
        return $false
    }
}

if (-not (Test-TrackerDashboard)) {
    $trackerPython = Resolve-RadarPython
    $trackerArgs = '"{0}" serve' -f $trackerCli
    if ($NoScheduler) { $trackerArgs += ' --no-scheduler' }
    $trackerProcess = Start-Process -FilePath $trackerPython -ArgumentList $trackerArgs `
        -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
    $trackerReady = $false
    for ($trackerAttempt = 0; $trackerAttempt -lt 40; $trackerAttempt++) {
        if (Test-TrackerDashboard) {
            $trackerReady = $true
            break
        }
        if ($trackerProcess.HasExited) {
            throw "The dashboard process exited with code $($trackerProcess.ExitCode)."
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not $trackerReady) {
        throw 'The local dashboard did not respond at 127.0.0.1:8765.'
    }
}

Write-Host $trackerUrl
if (-not $NoBrowser) { Start-Process $trackerUrl }
