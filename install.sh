#!/usr/bin/env bash
set -euo pipefail
radar_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$radar_root/radar-python.sh"
cd "$radar_root"
python=$(resolve_radar_python)
if [ ! -x .venv/bin/python ]; then
    "$python" -m venv .venv
fi
.venv/bin/python -m pip install -r requirements.txt -e .
.venv/bin/python radar_cli.py migrate
cat <<'USAGE'
Dashboard: bash start_dashboard.sh
Hourly sampling: bash setup_schedule.sh (--run-now / --status)
MCP stdio: .venv/bin/python radar_cli.py mcp
Claude Code / Codex / Antigravity: docs/AGENT_SETUP.md
Build local Agent plugin: .venv/bin/python package_agent_plugin.py
DSH: dsh plugin --profile web add <absolute plugin folder>; see docs/AGENT_SETUP.md
Optional browser login engine: .venv/bin/python -m playwright install chromium
USAGE
