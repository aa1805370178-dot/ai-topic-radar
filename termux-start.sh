#!/data/data/com.termux/files/usr/bin/sh
set -eu
cd "$HOME/ai-radar"
mkdir -p data
# Both manual launch and Termux:Boot use this lock.
exec 9>data/watch.lock
flock -n 9 || exit 0
termux-wake-lock
trap 'termux-wake-unlock' EXIT
python -u radar.py watch >>data/watch.log 2>&1
