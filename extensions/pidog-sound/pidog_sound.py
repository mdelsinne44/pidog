#!/usr/bin/env python3
"""Veille sonore minimale du PiDog — double clap -> `pidog start --wake --stream`.

Ce service n'instancie **jamais** `Pidog()` : il n'ouvre que le capteur de
direction sonore (`SoundDirection`, SPI0 + GPIO6 BUSY). Les 12 servomoteurs,
le gyroscope et les LED restent donc hors tension tant que le double clap
n'a pas été validé.

Au déclenchement :
  1. le capteur SPI/GPIO6 est libéré (sinon `Pidog()` ne pourrait pas ouvrir
     ses oreilles) ;
  2. `pidog start --wake --stream` démarre le daemon partagé, exécute la
     séquence de réveil (LED jaune, assis lent, étirement, annonce vocale avec
     gestes de tête doux, LED verte) puis lance l'agent vocal ;
  3. le service reste en veille : il attend l'arrêt du daemon pour réarmer
     automatiquement le capteur. `PIDOG_SOUND_REARM=0` permet de quitter
     après le premier démarrage.

Cycle de sommeil (pendant la pause, d'après `idle_s` / `napping` du ping) :
  * éveillé       : on discute avec l'agent, le chien garde sa posture ;
  * sieste        : après PIDOG_SOUND_IDLE_TIMEOUT (600 s) sans interaction,
                    commande `nap` au daemon : couché, servos relâchés (PWM 0,
                    pas de tremblement), LED éteintes. Daemon et agent restent
                    actifs : « PiDog » relance la discussion sans changer de
                    posture ;
  * sommeil       : après PIDOG_SOUND_DEEP_TIMEOUT (6 h) sans interaction,
    profond         `pidog stop` : agent et daemon arrêtés, GPIO/I2C rendus.
                    La veille rouvre le capteur et attend un double clap, qui
                    refait le réveil complet.
Une « interaction » = mouvement, action, LED, parole de l'agent ; les
ping/status et lectures de capteurs ne comptent pas.

Réglages (variables d'environnement, toutes optionnelles) :
  PIDOG_CLAP_MAX_GAP   délai max entre deux claps (s, défaut 1.2)
  PIDOG_CLAP_DEBOUNCE  anti-rebond / écho d'un même clap (s, défaut 0.35)
  PIDOG_CLAP_REQUIRED  nombre de claps requis (défaut 2)
  PIDOG_SOUND_GRACE    ignore les bruits des premières secondes (défaut 6.0)
  PIDOG_SOUND_POLL     période d'écoute (s, défaut 0.03)
  PIDOG_SOUND_RETRY    attente avant nouvel essai capteur (s, défaut 10)
  PIDOG_SOUND_IDLE_POLL période de surveillance du daemon (s, défaut 3)
  PIDOG_START_TIMEOUT  budget max pour `pidog start --wake` (s, défaut 180)
  PIDOG_SOUND_REARM    1 = réarmer après arrêt du daemon, 0 = quitter
  PIDOG_SOUND_IDLE_TIMEOUT inactivité avant la sieste (s, défaut 600, 0 = jamais)
  PIDOG_SOUND_DEEP_TIMEOUT inactivité avant le sommeil profond (s, défaut 21600, 0 = jamais)
  PIDOG_SOUND_STREAM   1 = lancer l'agent vocal au réveil (défaut 1)
  PIDOG_IGNORE_MEDIA   1 = ignorer les claps quand le Pi joue du son (défaut 1)
  PIDOG_STOP_TIMEOUT   budget max pour `pidog stop` (s, défaut 90)
"""

from __future__ import annotations

import gc
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

# ── Chemins ────────────────────────────────────────────────────────────────
PIDOG_ROOT = Path(__file__).resolve().parents[2]
PIDOG_CLI = PIDOG_ROOT / "bin" / "pidog"
SOCKET_PATH = "/tmp/pidog.sock"
LOCK_PATH = "/tmp/pidog.lock"  # contient le PID du daemon

if str(PIDOG_ROOT) not in sys.path:
    sys.path.insert(0, str(PIDOG_ROOT))

# ── Réglages ───────────────────────────────────────────────────────────────
CLAP_MAX_GAP = float(os.getenv("PIDOG_CLAP_MAX_GAP", "1.2"))
CLAP_DEBOUNCE = float(os.getenv("PIDOG_CLAP_DEBOUNCE", "0.35"))
CLAP_REQUIRED = max(2, int(os.getenv("PIDOG_CLAP_REQUIRED", "2")))
SOUND_GRACE = max(0.0, float(os.getenv("PIDOG_SOUND_GRACE", "6.0")))
SOUND_POLL = max(0.01, float(os.getenv("PIDOG_SOUND_POLL", "0.03")))
SENSOR_TRIES = 5          # essais rapprochés (1 s) avant l'erreur « capteur indisponible »
EXIT_TIMEOUT = 40.0       # attente max de la fin du processus du daemon (s)
SOUND_RETRY = max(1.0, float(os.getenv("PIDOG_SOUND_RETRY", "10.0")))
IDLE_POLL = max(0.5, float(os.getenv("PIDOG_SOUND_IDLE_POLL", "3.0")))
START_TIMEOUT = max(30.0, float(os.getenv("PIDOG_START_TIMEOUT", "180")))
REARM = os.getenv("PIDOG_SOUND_REARM", "1").strip().lower() not in (
    "0", "false", "no", "off"
)
NAP_TIMEOUT = max(0.0, float(os.getenv("PIDOG_SOUND_IDLE_TIMEOUT", "600")))
DEEP_TIMEOUT = max(0.0, float(os.getenv("PIDOG_SOUND_DEEP_TIMEOUT", "21600")))
STOP_TIMEOUT = max(20.0, float(os.getenv("PIDOG_STOP_TIMEOUT", "90")))
WAKE_STREAM = os.getenv("PIDOG_SOUND_STREAM", "1").strip().lower() not in (
    "0", "false", "no", "off"
)

STOP = threading.Event()
LAST_CLAP_DIRECTION: Optional[int] = None  # direction du dernier clap validé

logging.basicConfig(
    level=os.getenv("PIDOG_SOUND_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [pidog-sound] %(levelname)s: %(message)s",
)
log = logging.getLogger("pidog-sound")


def media_source():
    """Application qui joue du son sur le Pi (Kodi, jeu...), ou None."""
    from pidog import media_audio  # même import local que SoundDirection
    return media_audio.media_source()


# ── Protocole minimal du daemon (sans importer Pidog/robot_hat) ─────────────
def _recv_exact(sock: socket.socket, size: int) -> Optional[bytes]:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def daemon_ping(timeout: float = 0.8) -> Optional[dict]:
    """Interroge /tmp/pidog.sock. Retourne None si le daemon est absent."""
    return daemon_request("ping", timeout=timeout)


def daemon_request(cmd: str, timeout: float = 0.8) -> Optional[dict]:
    """Envoie {"cmd": cmd} au daemon. Retourne None si absent ou muet."""
    if not os.path.exists(SOCKET_PATH):
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(SOCKET_PATH)
        payload = (json.dumps({"cmd": cmd}) + "\n").encode("utf-8")
        sock.sendall(len(payload).to_bytes(4, "big") + payload)
        header = _recv_exact(sock, 4)
        if not header:
            return None
        length = int.from_bytes(header, "big")
        if length <= 0 or length > 1024 * 1024:
            return None
        body = _recv_exact(sock, length)
        if body is None:
            return None
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass


# ── Capteur sonore ──────────────────────────────────────────────────────────
def release_sensor(sd) -> None:
    """Ferme explicitement SPI et GPIO6 avant de lancer Pidog().

    Parameters:
      sd: objet SoundDirection (optionnel). Si None, rien à fermer.
    """
    if sd is not None:
        for attr in ("spi", "busy"):
            device = getattr(sd, attr, None)
            if device is not None:
                try:
                    device.close()
                except Exception as exc:
                    log.debug("fermeture %s : %s", attr, exc)
        try:
            del sd
        except Exception:
            pass
        # Fermer les objets ne suffit pas : la pin factory lgpio de gpiozero
        # garde GPIO6 réservé tant que le process vit. Sans ça, le daemon
        # échouait à ouvrir ses oreilles (« GPIO busy ») à chaque réveil.
        try:
            from gpiozero import Device

            if Device.pin_factory is not None:
                Device.pin_factory.close()
                Device.pin_factory = None
        except Exception as exc:
            log.debug("fermeture pin factory : %s", exc)
        gc.collect()
        # Laisse au noyau/gpiozero le temps de rendre réellement les ressources.
        time.sleep(0.25)


def wait_for_double_clap(sd) -> Optional[str]:
    """Attend deux claps. Retourne 'clap', 'daemon' ou None (arrêt demandé).

    La direction du dernier clap est gardée dans LAST_CLAP_DIRECTION : au
    réveil, le chien regarde vers la personne.
    """
    global LAST_CLAP_DIRECTION
    count = 0
    last_counted = 0.0
    last_echo = 0.0
    grace_until = time.monotonic() + SOUND_GRACE
    next_daemon_check = time.monotonic() + 2.0

    while not STOP.is_set():
        now = time.monotonic()

        # Bruit de démarrage (servos, alimentation...) : on vide sans compter.
        if now < grace_until:
            if sd.isdetected():
                try:
                    sd.read()
                except Exception:
                    pass
            STOP.wait(SOUND_POLL)
            continue

        # Si le daemon a été démarré manuellement entre-temps, on rend le
        # capteur pour éviter de le garder pendant que Pidog() veut l'ouvrir.
        if now >= next_daemon_check:
            state = daemon_ping(timeout=0.4)
            if state and state.get("ready"):
                log.info("daemon PiDog déjà prêt — libération du capteur")
                return "daemon"
            next_daemon_check = now + 2.0

        if sd.isdetected():
            try:
                direction = sd.read()
            except Exception as exc:
                log.warning("lecture du capteur : %s", exc)
                STOP.wait(SOUND_POLL)
                continue
            now = time.monotonic()

            if now - last_echo < CLAP_DEBOUNCE:
                # Écho / rebond du même clap : on le vide sans l'additionner.
                log.debug("écho ignoré (%.2f s après le dernier)", now - last_echo)
                last_echo = now
            else:
                if count > 0 and (now - last_counted) <= CLAP_MAX_GAP:
                    count += 1
                else:
                    count = 1
                last_counted = now
                last_echo = now
                log.info("clap %d/%d (direction %s°)", count, CLAP_REQUIRED, direction)
                if count >= CLAP_REQUIRED:
                    source = media_source()
                    if source:
                        # Les percussions d'un morceau ressemblent à des claps.
                        log.info("double clap ignoré : %s joue du son", source)
                        count = 0
                        continue
                    LAST_CLAP_DIRECTION = direction if isinstance(direction, int) and direction >= 0 else None
                    return "clap"

        STOP.wait(SOUND_POLL)

    return None


# ── Démarrage / réveil ──────────────────────────────────────────────────────
def run_pidog_cli(*args: str, timeout: float) -> int:
    """Lance `bin/pidog <args>` et retourne son code de sortie."""
    if not PIDOG_CLI.exists():
        log.error("CLI introuvable : %s", PIDOG_CLI)
        return 1

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PIDOG_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [sys.executable, str(PIDOG_CLI), *args]
    label = "pidog " + " ".join(args)
    log.info("lancement : %s", " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            cwd=str(PIDOG_ROOT),
            env=env,
            timeout=timeout,
        )
        return result.returncode
    except subprocess.TimeoutExpired:
        log.error("timeout de `%s` après %.0f s", label, timeout)
        return 124
    except Exception as exc:
        log.error("impossible de lancer `%s` : %s", label, exc)
        return 1


def run_pidog_start_wake() -> int:
    args = ["start", "--wake"] + (["--stream"] if WAKE_STREAM else [])
    if LAST_CLAP_DIRECTION is not None:
        args += ["--look", str(LAST_CLAP_DIRECTION)]
    return run_pidog_cli(*args, timeout=START_TIMEOUT)


def run_pidog_stop() -> int:
    return run_pidog_cli("stop", timeout=STOP_TIMEOUT)


def _daemon_process(pid: Optional[int]) -> bool:
    """True si ce PID est bien le daemon (et pas un PID réutilisé)."""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
            return b"pidog_service_daemon.py" in handle.read()
    except (OSError, TypeError, ValueError):
        return False


def _lock_pid() -> Optional[int]:
    try:
        with open(LOCK_PATH, encoding="ascii") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def wait_for_daemon_exit(timeout: float = EXIT_TIMEOUT) -> bool:
    """Attend la fin réelle du daemon. Retourne False s'il reste bloqué.

    À l'arrêt, il ferme son socket AVANT de coucher le chien et de rendre SPI
    et GPIO6 : un socket muet ne veut donc pas dire « matériel libre ». Ouvrir
    le capteur pendant ce temps donnait « GPIO busy » à chaque `pidog stop`.
    """
    pid = _lock_pid()
    deadline = time.monotonic() + timeout
    while _daemon_process(pid) and not STOP.is_set():
        if time.monotonic() >= deadline:
            return False
        state = daemon_ping(timeout=0.4)
        if state and state.get("state") in ("ready", "starting"):
            return True             # il était seulement lent à répondre
        STOP.wait(0.25)
    return True


def open_sensor():
    """Ouvre le capteur ; quelques essais, le GPIO est parfois rendu en retard."""
    # Import local : au repos, on ne charge que spidev + gpiozero.
    from pidog.sound_direction import SoundDirection

    for attempt in range(1, SENSOR_TRIES + 1):
        try:
            return SoundDirection()
        except Exception as exc:
            if attempt == SENSOR_TRIES or STOP.is_set():
                raise
            log.debug("capteur occupé (essai %d/%d) : %s", attempt, SENSOR_TRIES, exc)
            STOP.wait(1.0)


# ── Surveillance du daemon ──────────────────────────────────────────────────
def wait_for_daemon_settle(timeout: float = 120.0) -> None:
    """Attend la fin d'une initialisation en cours (évite le conflit GPIO)."""
    deadline = time.monotonic() + timeout
    while not STOP.is_set() and time.monotonic() < deadline:
        state = daemon_ping(timeout=0.8)
        if state is None or state.get("state") != "starting":
            return
        STOP.wait(2.0)


def wait_for_daemon_stop() -> None:
    """Reste en pause tant que le daemon tourne, puis réarme la veille.

    Pendant la pause, gère le cycle de sommeil d'après `idle_s` :
      * NAP_TIMEOUT  -> commande `nap` (sieste, daemon et agent restent) ;
      * DEEP_TIMEOUT -> `pidog stop` (tout est rendu) ; le daemon s'arrête et
        la boucle principale réarme le capteur pour le double clap.
    """
    log.info(
        "daemon PiDog actif — veille sonore en pause (sieste après %s, "
        "sommeil profond après %s sans interaction)",
        f"{NAP_TIMEOUT:.0f} s" if NAP_TIMEOUT > 0 else "jamais",
        f"{DEEP_TIMEOUT:.0f} s" if DEEP_TIMEOUT > 0 else "jamais",
    )

    warned_no_idle = False
    while not STOP.is_set():
        state = daemon_ping(timeout=0.8)
        if state is None or state.get("state") == "stopped":
            log.info("daemon arrêté — réarmement de la veille sonore")
            return

        idle = state.get("idle_s") if state.get("ready") else None
        if state.get("ready") and idle is None and not warned_no_idle:
            log.warning(
                "le daemon ne fournit pas idle_s (ancienne version) — cycle de "
                "sommeil impossible ; redémarrez-le avec `pidog stop`"
            )
            warned_no_idle = True

        if idle is not None:
            idle = float(idle)
            if DEEP_TIMEOUT > 0 and idle >= DEEP_TIMEOUT:
                log.info(
                    "aucune interaction depuis %.0f s — sommeil profond "
                    "(agent + daemon arrêtés, matériel rendu)", idle,
                )
                rc = run_pidog_stop()
                if rc != 0:
                    log.error("`pidog stop` a échoué (code %s) — nouvel essai dans 60 s", rc)
                    STOP.wait(60.0)
                continue

            if NAP_TIMEOUT > 0 and idle >= NAP_TIMEOUT and not state.get("napping"):
                log.info("aucune interaction depuis %.0f s — sieste", idle)
                reply = daemon_request("nap", timeout=60.0)
                if reply and reply.get("ok"):
                    log.info("PiDog en sieste (couché, servos relâchés)")
                else:
                    err = (reply or {}).get("error", "pas de réponse")
                    log.error("sieste impossible (%s) — nouvel essai dans 60 s", err)
                    STOP.wait(60.0)
                continue

        STOP.wait(IDLE_POLL)


# ── Boucle principale ───────────────────────────────────────────────────────
def main() -> int:
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    log.info(
        "service démarré (SPI0 + GPIO6 uniquement ; claps=%d, écart<=%.1fs, "
        "anti-rebond=%.2fs)",
        CLAP_REQUIRED, CLAP_MAX_GAP, CLAP_DEBOUNCE,
    )

    while not STOP.is_set():
        state = daemon_ping()

        if state and state.get("ready"):
            # Pause + cycle sieste / sommeil profond (voir wait_for_daemon_stop).
            wait_for_daemon_stop()
            continue

        if state and state.get("state") == "starting":
            log.info("daemon en cours d'initialisation — attente")
            wait_for_daemon_settle()
            continue

        if state and state.get("state") == "error":
            log.warning(
                "daemon en erreur — veille en pause "
                "(arrêtez-le avec `pidog stop` pour réarmer)"
            )
            STOP.wait(SOUND_RETRY)
            continue

        # Socket muet mais processus vivant : le daemon est en train de s'arrêter.
        if _daemon_process(_lock_pid()):
            if not wait_for_daemon_exit():
                log.warning("le daemon ne se termine pas — nouvel essai")
            continue

        try:
            sd = open_sensor()
        except Exception as exc:
            log.error("capteur sonore indisponible : %s", exc)
            STOP.wait(SOUND_RETRY)
            continue

        try:
            log.info("en attente d'un double clap...")
            result = wait_for_double_clap(sd)
        finally:
            release_sensor(sd)
            sd = None

        if STOP.is_set():
            break
        if result == "daemon":
            continue
        if result != "clap":
            continue

        log.info("double clap validé — démarrage et réveil du PiDog")
        rc = run_pidog_start_wake()
        if rc == 0:
            log.info("PiDog démarré et réveillé")
        else:
            log.error("`pidog start --wake` a échoué (code %s)", rc)

        if not REARM:
            log.info("réarmement désactivé (PIDOG_SOUND_REARM=0) — arrêt")
            break

        # Laisse le daemon apparaître, puis la boucle décide : pause si prêt,
        # nouvelle écoute si le démarrage a échoué.
        STOP.wait(1.0)

    log.info("service arrêté")
    return 0


def _on_signal(signum, _frame) -> None:
    log.info("signal %s reçu — arrêt demandé", signum)
    STOP.set()


if __name__ == "__main__":
    sys.exit(main())
