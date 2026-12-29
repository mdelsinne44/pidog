#!/usr/bin/env bash
# Installe ou met à jour pidog-camera.service. Relançable sans risque :
# un fichier d'identifiants existant n'est jamais modifié.
#   sudo ./install.sh
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DST="/etc/systemd/system/pidog-camera.service"

if [[ ${EUID} -ne 0 || -z "${SUDO_USER:-}" || "${SUDO_USER}" == root ]]; then
    echo "À lancer avec sudo depuis ton compte habituel : sudo $0" >&2
    exit 1
fi

RUN_USER="$SUDO_USER"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
RUN_GROUP="$(id -gn "$RUN_USER")"
CONF_DIR="$RUN_HOME/.config/pidog"
CREDS="$CONF_DIR/stream-credentials"

if [[ ! -e "$CREDS" ]]; then
    [[ -d "$CONF_DIR" ]] || sudo -u "$RUN_USER" mkdir -p "$CONF_DIR"
    PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    install -m 0600 -o "$RUN_USER" -g "$RUN_GROUP" /dev/null "$CREDS"
    while IFS= read -r line; do
        [[ "$line" == "STREAM_PASSWORD=" ]] && line="STREAM_PASSWORD=$PASSWORD"
        printf '%s\n' "$line"
    done < "$HERE/stream-credentials.example" >> "$CREDS"
    echo "Identifiants créés, mot de passe aléatoire à lire dans : $CREDS"
fi

"$HERE/../../bin/render_unit.sh" "$HERE/pidog-camera.service" "$RUN_USER" \
    | install -m 0644 /dev/stdin "$UNIT_DST"
systemctl daemon-reload
systemctl enable pidog-camera.service
systemctl restart pidog-camera.service
echo "pidog-camera.service : $(systemctl is-active pidog-camera.service)"
