function Resolve-RadarPython {
    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    $candidates = @($venvPython, $env:RADAR_PYTHON, 'D:\miniconda\envs\dify\python.exe', 'python.exe')
    foreach ($candidate in $candidates) {
        if (-not $candidate) { continue }
        $command = Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue
        if ($command) {
            $resolved = & $command[0].Source -c 'import sys; print(sys.executable) if sys.version_info >= (3, 11) else sys.exit(1)' 2>$null
            if ($LASTEXITCODE -eq 0 -and $resolved) { return $command[0].Source }
        }
    }
    $launcher = Get-Command 'py.exe' -CommandType Application -ErrorAction SilentlyContinue
    if ($launcher) {
        $resolved = & $launcher.Source -3.11 -c 'import sys; print(sys.executable)' 2>$null
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $resolved)) { return $resolved }
    }
    throw 'Python 3.11+ is required. Install it or set RADAR_PYTHON to its executable.'
}
