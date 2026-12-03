#!/usr/bin/env bash
set -euo pipefail
radar_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source "$radar_root/radar-python.sh"
cd "$radar_root"
marker='# ai-topic-radar-tracker'

case "${1:-}" in
    ''|--run-now|--status) ;;
    *) printf '%s\n' 'Usage: bash setup_schedule.sh [--run-now|--status]' >&2; exit 2 ;;
esac
if ! command -v crontab >/dev/null; then
    printf '%s\n' 'Install or enable cron/crontab for your system first.' >&2
    exit 1
fi
# Preserve the existing schedule when crontab reports an unexpected error.
if ! current=$(LC_ALL=C crontab -l 2>&1); then
    case "$current" in
        *'no crontab for '*|'') current='' ;;
        *) printf '%s\n' "$current" >&2; exit 1 ;;
    esac
fi
if [ "${1:-}" = --status ]; then
    printf '%s\n' "$current" | awk -v marker="$marker" '
        substr($0, length($0)-length(marker)+1) == marker { print; found=1 }
        END { if (!found) print "AI Topic Radar cron job has not been installed." }'
    exit
fi
python=$(resolve_radar_python)
python=$(cd -- "$(dirname -- "$python")" && pwd)/$(basename -- "$python")
mkdir -p "$radar_root/data"

cron_quote() {
    local value=${1//\'/\'\\\'\'}
    value=${value//%/\\%}
    printf "'%s'" "$value"
}

{
    printf '%s\n' "$current" | awk -v marker="$marker" 'substr($0, length($0)-length(marker)+1) != marker'
    printf '0 * * * * cd %s && %s radar_cli.py run-once --due >> %s 2>&1 %s\n' \
        "$(cron_quote "$radar_root")" "$(cron_quote "$python")" \
        "$(cron_quote "$radar_root/data/cron.log")" "$marker"
} | crontab -
printf '%s\n' 'Installed hourly sampling. See data/cron.log and the dashboard collector runs.'
if [ "${1:-}" = --run-now ]; then
    "$python" radar_cli.py run-once --due
fi
