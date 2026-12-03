resolve_radar_python() {
    local candidate available
    for candidate in "$radar_root/.venv/bin/python" "${RADAR_PYTHON:-}" python3 python; do
        [ -n "$candidate" ] || continue
        available=$(command -v "$candidate") || continue
        if "$available" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
            printf '%s\n' "$available"
            return
        fi
    done
    printf '%s\n' 'Python 3.11+ is required. Install it or set RADAR_PYTHON to its executable.' >&2
    return 1
}
