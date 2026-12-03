$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'radar-python.ps1')

$venv = Join-Path $PSScriptRoot '.venv'
$python = Resolve-RadarPython
$venvPython = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    & $python -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create .venv.' }
}

Push-Location -LiteralPath $PSScriptRoot
try {
    & $venvPython -m pip install -r requirements.txt -e .
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    & $venvPython radar_cli.py migrate
    if ($LASTEXITCODE -ne 0) { throw 'Database migration failed.' }
} finally {
    Pop-Location
}

Write-Host 'Dashboard: .\start_dashboard.ps1'
Write-Host 'Hourly sampling: .\setup_schedule.ps1 (-RunNow / -Status)'
Write-Host 'MCP stdio: .\.venv\Scripts\python.exe radar_cli.py mcp'
Write-Host 'Claude Code / Codex / Antigravity: docs/AGENT_SETUP.md'
Write-Host 'Build local Agent plugin: .\.venv\Scripts\python.exe package_agent_plugin.py'
Write-Host 'DSH: dsh plugin --profile web add <absolute plugin folder>; see docs/AGENT_SETUP.md'
Write-Host 'Optional browser login engine: .\.venv\Scripts\python.exe -m playwright install chromium'
