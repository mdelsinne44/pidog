#!/usr/bin/env bash
# Installe et active pidog-sound.service (veille sonore double clap).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="$HERE/pidog-sound.service"
UNIT_DST="/etc/systemd/system/pidog-sound.service"

if [[ ${EUID} -ne 0 ]]; then
    echo "Ce script doit être lancé avec sudo :" >&2
    echo "  sudo $0" >&2
    exit 1
fi

if [[ ! -f "$UNIT_SRC" ]]; then
    echo "Unité introuvable : $UNIT_SRC" >&2
    exit 1
fi

"$HERE/../../bin/render_unit.sh" "$UNIT_SRC" | install -m 0644 /dev/stdin "$UNIT_DST"
systemctl daemon-reload
systemctl enable pidog-sound.service
systemctl restart pidog-sound.service

echo
echo "pidog-sound.service : $(systemctl is-active pidog-sound.service)"
systemctl --no-pager --full status pidog-sound.service || true
echo
echo "Journaux : journalctl -u pidog-sound.service -f"
