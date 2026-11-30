#!/bin/bash
# Install only: no Proxmox/NVIDIA commands, no marker/state writes.
set -euo pipefail
umask 077
SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
DEST=${1:-/root/sh}
[[ $# -le 1 && "$DEST" == /* ]] || { printf 'Usage: %s [absolute-destination]\n' "$0" >&2; exit 2; }
files=(lxc-freeze-thaw.py heater_gpu.py homeassistant-heater-control.sh homeassistant-heater-on.sh homeassistant-heater-off.sh)
command -v python3 >/dev/null
command -v flock >/dev/null
for name in "${files[@]}"; do
    [[ -f "$SOURCE_DIR/$name" ]] || { printf 'Missing source: %s\n' "$name" >&2; exit 1; }
    if [[ "$name" == *.sh ]]; then
        bash -n "$SOURCE_DIR/$name"
    else
        python3 -c 'import pathlib,sys; p=pathlib.Path(sys.argv[1]); compile(p.read_text(), str(p), "exec")' "$SOURCE_DIR/$name"
    fi
done
python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$SOURCE_DIR/homeassistant-heater.example.json"
install -d -m 700 -- "$DEST"
DEST=$(cd -- "$DEST" && pwd -P)
[[ "$SOURCE_DIR" != "$DEST" ]] || { printf 'Source and destination must differ\n' >&2; exit 1; }
exec 9>"$DEST/homeassistant-heater.lock"
flock -w 300 9 || { printf 'ERR: heater control is busy\n' >&2; exit 1; }
backup=$(mktemp -d "$DEST/heater-backup.XXXXXX")
stage=$(mktemp -d "$DEST/.heater-install.XXXXXX")
if [[ ! -e "$DEST/homeassistant-heater-defaults.json" && ! -L "$DEST/homeassistant-heater-defaults.json" ]]; then
    files+=(homeassistant-heater-defaults.json)
fi
installed=()
committed=0
cleanup() {
    local code=$?
    if (( ! committed )); then
        for name in "${installed[@]}"; do
            if [[ -e "$backup/$name.absent" ]]; then
                rm -f -- "$DEST/$name"
            else
                cp -a --remove-destination -- "$backup/$name" "$DEST/$name"
            fi
        done
        printf 'Installation failed; attempted rollback. Backup: %s\n' "$backup" >&2
    fi
    rm -rf -- "$stage"
    exit "$code"
}
trap cleanup EXIT
for name in "${files[@]}"; do
    if [[ -e "$DEST/$name" || -L "$DEST/$name" ]]; then
        [[ ! -d "$DEST/$name" ]] || { printf 'Refusing directory: %s\n' "$DEST/$name" >&2; exit 1; }
        cp -a -- "$DEST/$name" "$backup/$name"
    else
        touch -- "$backup/$name.absent"
    fi
    if [[ "$name" == homeassistant-heater-defaults.json ]]; then
        config_source="$SOURCE_DIR/homeassistant-heater.example.json"
        if [[ -e "$DEST/homeassistant-heater.json" || -L "$DEST/homeassistant-heater.json" ]]; then
            config_source="$DEST/homeassistant-heater.json"
            python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$config_source"
        fi
        install -m 600 -- "$config_source" "$stage/$name"
    else
        install -m 700 -- "$SOURCE_DIR/$name" "$stage/$name"
    fi
done
# Atomic per file under the shared lock. Pause HA for first install: original
# legacy scripts did not acquire this lock, and multi-file replacement is not atomic.
for name in "${files[@]}"; do
    mv -fT -- "$stage/$name" "$DEST/$name"
    installed+=("$name")
done
committed=1
printf 'Installed: %s\nBackup: %s\nNo heater commands ran; marker/state unchanged; existing config preserved.\n' "$DEST" "$backup"
