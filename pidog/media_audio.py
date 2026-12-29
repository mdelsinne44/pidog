"""Le Pi est-il en train de jouer du son (Kodi, jeu, radio...) ?

Le capteur de direction (TR16F064B) ne donne qu'un angle, jamais le signal
sonore : impossible de soustraire la musique de ce qu'il « entend ». On demande
donc à PipeWire et à Kodi si la machine joue quelque chose, et on ignore les
oreilles pendant ce temps-là (daemon et veille double clap).

  * tout flux PipeWire non suspendu compte, sauf ceux du chien lui-même ;
  * Kodi garde son flux ouvert en permanence, même à l'arrêt : pour lui on lit
    `Player.Playing` par JSON-RPC (127.0.0.1:9090).

Bibliothèque standard seulement. En cas de doute (pactl absent...), répond
False : les oreilles se comportent comme avant.
"""

import json
import logging
import os
import socket
import subprocess
import time

log = logging.getLogger("pidog.media")

APP_NAME = "PiDog"                    # nom des flux du chien dans PipeWire
KODI_RPC = ("127.0.0.1", 9090)
# Résultat gardé en mémoire : plus longtemps si ça joue (écho, fin de morceau,
# enchaînement de pistes) que si c'est silencieux (réagir vite au démarrage).
TTL_PLAYING = 3.0
TTL_SILENT = 0.5

ENABLED = os.getenv("PIDOG_IGNORE_MEDIA", "1").strip().lower() not in (
    "0", "false", "no", "off")


def _sound_volume():
    try:
        return max(0, min(100, int(os.getenv("PIDOG_SOUND_VOLUME", "80"))))
    except ValueError:
        return 80


# Volume des sons du chien, même échelle que `pactl` / `wpctl` (Kodi reste à 100).
SOUND_VOLUME = _sound_volume()
PAPLAY_VOLUME = "--volume=%d" % round(65536 * SOUND_VOLUME / 100)


def _sink_inputs(timeout=1.0):
    out = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"],
                         capture_output=True, text=True, timeout=timeout,
                         env=dict(os.environ, LC_ALL="C.UTF-8"))
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "pactl")
    return json.loads(out.stdout or "[]")


def _kodi_playing(timeout=0.5):
    """True/False, ou None si Kodi ne répond pas."""
    req = {"jsonrpc": "2.0", "id": 1, "method": "XBMC.GetInfoBooleans",
           "params": {"booleans": ["Player.Playing"]}}
    end = time.monotonic() + timeout
    try:
        with socket.create_connection(KODI_RPC, timeout=timeout) as s:
            s.sendall(json.dumps(req).encode())
            buf = b""
            while time.monotonic() < end:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
                # Kodi peut glisser des notifications avant la réponse.
                pos = buf.find(b'"Player.Playing":')
                if pos >= 0 and len(buf) >= pos + 22:
                    return buf[pos + 17:pos + 21] == b"true"
    except OSError as exc:
        log.debug("Kodi JSON-RPC : %s", exc)
    return None


def _probe():
    """Nom de l'application qui joue, ou None."""
    for item in _sink_inputs():
        props = item.get("properties") or {}
        name = props.get("application.name") or props.get("node.name") or "?"
        if item.get("corked") or name == APP_NAME:
            continue
        if name == "Kodi" and _kodi_playing() is False:
            continue
        return name
    return None


_cache = {"until": 0.0, "source": None}


def media_source():
    """Application qui joue du son en ce moment (chaîne) ou None."""
    if not ENABLED:
        return None
    now = time.monotonic()
    if now < _cache["until"]:
        return _cache["source"]
    try:
        source = _probe()
    except Exception as exc:
        log.debug("état audio inconnu : %s", exc)
        source = None
    _cache["source"] = source
    _cache["until"] = time.monotonic() + (TTL_PLAYING if source else TTL_SILENT)
    return source


def apply_own_volume(pid=None):
    """Règle (et réactive) le flux de ce processus à SOUND_VOLUME %."""
    pid = str(pid or os.getpid())
    done = 0
    for item in _sink_inputs():
        if (item.get("properties") or {}).get("application.process.id") != pid:
            continue
        idx = str(item["index"])
        for cmd in (["set-sink-input-volume", idx, "%d%%" % SOUND_VOLUME],
                    ["set-sink-input-mute", idx, "0"]):
            subprocess.run(["pactl"] + cmd, capture_output=True, timeout=2)
        done += 1
    return done
