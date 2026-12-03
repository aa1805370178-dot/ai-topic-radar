#!/usr/bin/env bash
set -euo pipefail
radar_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$radar_root/radar-python.sh"
cd "$radar_root"
python=$(resolve_radar_python)
exec "$python" radar_cli.py serve "$@"
