#!/usr/bin/env bash
# Affiche une unité systemd avec les vrais chemins à la place de @USER@, @HOME@ et @REPO@.
#   bin/render_unit.sh extensions/pidog-sound/pidog-sound.service [utilisateur]
# Le dépôt est public : aucun nom de compte n'est écrit dans les unités.
set -euo pipefail
RUN_USER="${2:-${SUDO_USER:-$(id -un)}}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
RUN_GROUP="$(id -gn "$RUN_USER")"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ -n "$RUN_HOME" ]] || { echo "utilisateur inconnu : $RUN_USER" >&2; exit 1; }
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GROUP@|$RUN_GROUP|g" \
    -e "s|@HOME@|$RUN_HOME|g" -e "s|@REPO@|$REPO|g" "$1"
