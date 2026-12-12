#!/usr/bin/env python3
"""Séquence de réveil réaliste du PiDog (double clap -> ``pidog start --wake``).

Elle passe uniquement par le daemon (RPC). La partie physique simultanée
(tête + pattes + sons) est jouée DANS le daemon par l'action ``wake_up`` : les
appels RPC sont sérialisés, un geste de tête envoyé d'ici attendrait la fin de
l'étirement.

Déroulé :
  1. LED jaune en respiration ; le texte de l'annonce se prépare en fond ;
  2. ``wake_up`` (~3,5 s, en parallèle) : petits gestes de tête endormis + deux
     bips R2D2, pendant l'étirement puis le passage assis ; se termine assis,
     tête tournée vers les claps, regard horizontal ;
  3. annonce vocale (date, heure, météo, éphéméride, pensée du jour) avec de
     petits gestes de tête autour de la personne, à hauteur « assis » ;
  4. tête droite (dans l'axe, regard horizontal — jamais le plafond) ;
  5. LED verte, petit battement de queue.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any, Optional

from . import greeting as _greeting
from .greeting import _now_str
from .service import my_dog, SOCKET_PATH, direction_to_yaw, SIT_HEAD_PITCH

__all__ = ["wake"]

log = logging.getLogger("pidog.wake")

# Vitesses basses : le servo de tête est lourd et le chien sort du sommeil.
HEAD_SPEED = 10          # lacet / tangage doux
SIT_SPEED = 20           # vitesse minimale acceptée par RobotActions.posture
GESTURE_SPEED = 10       # gestes de tête pendant l'annonce
GESTURE_MAX_SECONDS = 45.0

# Étirement au réveil : "always" (chaque réveil par double clap, défaut),
# "daily" (une seule fois par jour) ou "never".
WAKE_STRETCH = os.getenv("PIDOG_WAKE_STRETCH", "always").strip().lower()

# --- Suivi "stretch une seule fois par jour" ---
_STRETCH_DB_KEY = "stretch_done_{}"
_STRETCH_ROOT = Path(__file__).resolve().parent.parent


def _stretch_key_for_today() -> str:
    """Clé mémoire DB pour le stretch d'aujourd'hui : stretch_done_YYYYMMDD."""
    return _STRETCH_ROOT.joinpath(
        "_stretch_cache", f"stretch_{date.today().strftime('%Y%m%d')}"
    )


def _is_stretch_done_today() -> bool:
    """Retourne True si le stretch a déjà été effectué aujourd'hui."""
    try:
        cache_dir = _STRETCH_ROOT / "_stretch_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        key_file = cache_dir / _stretch_key_for_today()
        return key_file.is_file()
    except Exception as exc:
        log.debug("impossible de vérifier le stretch journalier : %s", exc)
        return False


def _mark_stretch_done_today() -> None:
    """Marque le stretch comme effectué pour aujourd'hui."""
    try:
        cache_dir = _STRETCH_ROOT / "_stretch_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        key_file = cache_dir / _stretch_key_for_today()
        key_file.write_text(_now_str(), encoding="utf-8")
    except Exception as exc:
        log.warning("impossible de marquer le stretch comme effectué : %s", exc)


def _reset_stretch_today() -> None:
    """Réinitialise le compteur de stretch pour aujourd'hui (utile tests)."""
    try:
        cache_dir = _STRETCH_ROOT / "_stretch_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        key_file = cache_dir / _stretch_key_for_today()
        key_file.unlink(missing_ok=True)
    except Exception as exc:
        log.debug("impossible de réinitialiser le stretch : %s", exc)


def _optional(dog: Any, action: str, **params: Any) -> None:
    """Exécute une étape non critique : une panne ne bloque pas le réveil."""
    try:
        dog.action(action, **params)
    except Exception as exc:
        log.warning("étape %s ignorée : %s", action, exc)


def _set_auto_stable(dog: Any, enabled: bool) -> None:
    """Coupe/relance la micro-stabilisation automatique de la tête."""
    try:
        fn = getattr(dog, "set_auto_stable", None)
        if fn is not None:
            fn(enabled)
    except Exception as exc:
        log.debug("set_auto_stable(%s) indisponible : %s", enabled, exc)


def _head_raw(dog: Any, yaw: float = 0.0, pitch: float = 0.0,
              speed: int = HEAD_SPEED) -> None:
    """Tête assise : ``pitch`` est relatif au regard horizontal (0 = droit)."""
    pitch = SIT_HEAD_PITCH + float(pitch)
    """Mouvement de tête en angles servo purs (aucun roulis parasite).

    On évite ``head_move`` (conversion rpy) pour ne pas introduire de
    penchement latéral : la tête reste dans l'axe, seul le lacet ou le
    tangage bouge.
    """
    try:
        dog.head_move_raw(
            [[float(yaw), 0.0, float(pitch)]],
            immediately=True,
            speed=max(8, min(20, int(speed))),
        )
    except Exception as exc:
        log.warning("mouvement de tête ignoré : %s", exc)


def _center_head(dog: Any, speed: int = HEAD_SPEED) -> None:
    _head_raw(dog, 0.0, 0.0, speed)


def _gestures_during(dog: Any, announcer: threading.Thread,
                     base_yaw: float = 0.0) -> None:
    """Fait de légers gestes de tête tant que l'annonce vocale parle.

    Les mouvements sont lents, courts et séparés par des pauses. On revient
    toujours au centre entre deux gestes pour casser toute résonance du servo.
    """
    time.sleep(0.4)
    deadline = time.monotonic() + GESTURE_MAX_SECONDS

    while announcer.is_alive() and time.monotonic() < deadline:
        # Regard à gauche, très lentement (autour de la personne qui a frappé).
        _head_raw(dog, base_yaw + 16.0, 0.0, GESTURE_SPEED)
        time.sleep(1.2)
        if not announcer.is_alive():
            break

        _head_raw(dog, base_yaw, 0.0, GESTURE_SPEED)
        time.sleep(0.5)
        if not announcer.is_alive():
            break

        # Regard à droite.
        _head_raw(dog, base_yaw - 16.0, 0.0, GESTURE_SPEED)
        time.sleep(1.2)
        if not announcer.is_alive():
            break

        _head_raw(dog, base_yaw, 0.0, GESTURE_SPEED)
        time.sleep(0.5)
        if not announcer.is_alive():
            break

        # Petit hochement, en tangage pur.
        _head_raw(dog, base_yaw, 7.0, GESTURE_SPEED)
        time.sleep(0.6)
        _head_raw(dog, base_yaw, -4.0, GESTURE_SPEED)
        time.sleep(0.6)
        _head_raw(dog, base_yaw, 0.0, GESTURE_SPEED)
        time.sleep(0.7)

    # Fin de l'annonce : il regarde la personne, tête droite.
    _head_raw(dog, base_yaw, 0.0, GESTURE_SPEED)


def wake(dog: Optional[Any] = None, *, settle: float = 0.35,
         speak: bool = True, look_direction: Optional[float] = None) -> bool:
    """Réveille le chien et le laisse assis, tête droite, LED verte.

    :param dog: proxy RPC (par défaut ``pidog.my_dog()``)
    :param settle: petite pause après l'annonce
    :param speak: False pour tester la séquence sans synthèse vocale
    :param look_direction: direction des claps (capteur, 0-359°) : le chien
        tourne la tête vers la personne
    :return: True si la séquence est allée au bout
    :raises Exception: si le réveil physique échoue (LED rouge)
    """
    if dog is None:
        from .service import my_dog

        dog = my_dog()

    # 1. Texte de l'annonce préparé en fond (météo, éphéméride : réseau).
    holder: dict[str, str] = {}

    def _prepare_text() -> None:
        try:
            holder["text"] = _greeting.build_text()
        except Exception as exc:
            log.warning("préparation de l'annonce impossible : %s", exc)

    builder = threading.Thread(target=_prepare_text, name="pidog-announce-text",
                               daemon=True)
    builder.start()
    # Voix chargée pendant les étirements : l'annonce enchaîne sans silence.
    if speak:
        threading.Thread(target=_greeting.prepare_voice, name="pidog-voice-preload",
                         daemon=True).start()

    # Ses bips, ses moteurs et sa voix ne doivent pas lui faire tourner la
    # tête pendant le réveil : oreilles coupées jusqu'à la fin.
    try:
        dog.ears(False)
    except Exception:
        pass
    try:
        return _wake_sequence(dog, holder, builder, settle, speak, look_direction)
    finally:
        try:
            dog.ears(True)
        except Exception:
            pass


def _wake_sequence(dog: Any, holder: dict, builder: threading.Thread,
                   settle: float, speak: bool,
                   look_direction: Optional[float]) -> bool:
    t0 = time.monotonic()
    log.info("réveil : LED jaune (respiration)")
    _optional(dog, "led", color="yellow", style="breath", brightness=0.6, bps=0.6)

    # 2. Réveil physique simultané, joué par le daemon.
    base_yaw = 0.0
    if look_direction is not None:
        yaw = direction_to_yaw(look_direction)
        if yaw is not None:
            base_yaw = yaw
    if WAKE_STRETCH == "never":
        do_stretch = False
    elif WAKE_STRETCH == "daily":
        do_stretch = not _is_stretch_done_today()
    else:
        do_stretch = True
    log.info("réveil : gestes + bips + %sassis, regard vers %+.0f°",
             "étirement + " if do_stretch else "", base_yaw)
    try:
        dog.action("wake_up", look_yaw=base_yaw, stretch=do_stretch)
    except Exception:
        log.exception("réveil : séquence physique impossible")
        _optional(dog, "led", color="red", style="breath", brightness=0.8, bps=1.0)
        raise
    if do_stretch:
        _mark_stretch_done_today()
    log.info("réveil : assis, regard vers la personne (%.1f s)", time.monotonic() - t0)

    # 3. Annonce, avec petits gestes de tête autour de la personne.
    t1 = time.monotonic()
    builder.join(timeout=25.0)
    if time.monotonic() - t1 > 0.5:
        log.info("réveil : attente du texte de l'annonce %.1f s", time.monotonic() - t1)
    text = holder.get("text") or "Bonjour. Je n'ai pas pu préparer l'annonce du jour."
    print(f"ANNONCE DU JOUR : {text}", flush=True)
    log.info("réveil : annonce (%d caractères)", len(text))
    if speak:
        announcer = threading.Thread(target=_greeting.speak, args=(text,),
                                     name="pidog-announce", daemon=True)
        announcer.start()
        _gestures_during(dog, announcer, base_yaw)
        announcer.join(timeout=120.0)
        if announcer.is_alive():
            log.warning("annonce vocale encore en cours après 120 s")
    _greeting.remember(text)
    time.sleep(max(0.0, float(settle)))

    # 4. Tête droite : dans l'axe, regard horizontal (assis : pas le plafond).
    log.info("réveil : tête droite")
    _head_raw(dog, 0.0, 0.0, HEAD_SPEED)
    try:
        dog.wait_head_done()
    except Exception:
        time.sleep(1.0)

    # 5. LED verte = prêt, petit battement de queue.
    log.info("réveil : LED verte (prêt)")
    _optional(dog, "led", color="green", style="breath", brightness=0.6, bps=0.8)
    _optional(dog, "wag", times=3, amplitude=15, speed=25)
    return True
