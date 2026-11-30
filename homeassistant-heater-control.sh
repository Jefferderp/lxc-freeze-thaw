#!/bin/bash
set -euo pipefail
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
case "${1:-}" in
    on) action=thaw ;;
    off) action=freeze ;;
    *) printf 'Usage: %s on|off [--tag TAG] [--gpu|--gpu-only|--no-gpu]\n' "$0" >&2; exit 2 ;;
esac
shift
exec python3 "$SCRIPT_DIR/lxc-freeze-thaw.py" "$action" --heater "$@"
