#!/usr/bin/env python3
"""Libère les servos du PiDog (utilisé au démarrage).

Le driver PWM (robot_hat) conserve la dernière consigne envoyée au chip PWM :
après un arrêt de pidog sans `close()` — ou simplement après un reboot du Pi —
les servos restent alimentés et « tiennent » leur position (couple, chauffe,
léger sifflement), alors même que pidog ne tourne pas.

Ce script remet la largeur d'impulsion à 0 sur tous les canaux (0-11 :
8 jambes + 3 tête + 1 queue, cf. DEFAULT_*_PINS de pidog.py), ce qui coupe le
signal et relâche les servos tant que pidog n'est pas démarré.
"""
import sys

# Canaux utilisés par le PiDog : jambes 0-7, tête 8-10, queue 11.
CHANNELS = range(12)


def main():
    try:
        from robot_hat import Servo
    except Exception as exc:  # pragma: no cover - dépend du matériel
        print(f"robot_hat indisponible : {exc}", file=sys.stderr)
        return 1

    rc = 0
    for ch in CHANNELS:
        try:
            Servo(ch).pulse_width(0)
        except Exception as exc:  # pragma: no cover - dépend du matériel
            print(f"canal {ch} : {exc}", file=sys.stderr)
            rc = 1
    print("Servos PiDog relâchés (PWM=0 sur les 12 canaux).")
    return rc


if __name__ == "__main__":
    sys.exit(main())
