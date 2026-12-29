"""Réglages personnels, lus dans l'environnement puis dans ``.env``.

Le dépôt est public : prénom, ville et adresse Bluetooth n'apparaissent jamais
dans le code. Les mettre dans ``extensions/pidog-agent/.env`` (jamais commité) :

    PIDOG_OWNER=Camille
    PIDOG_CITY=Paris
    PIDOG_FLIP_ADDR=00:11:22:33:44:55

Module sans dépendance : aussi chargé par pidog/greeting.py, qui tourne dans des
processus où ``.env`` n'est pas déjà lu.
"""
import os

_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def get(name: str, default: str = "") -> str:
    """Valeur de ``name`` : environnement, sinon .env, sinon ``default``."""
    value = os.getenv(name, "").strip()
    if value:
        return value
    try:
        with open(_ENV_FILE, encoding="utf-8") as handle:
            for line in handle:
                key, sep, value = line.partition("=")
                if sep and key.strip() == name:
                    return value.strip().strip("\"'") or default
    except OSError:
        pass
    return default


OWNER = get("PIDOG_OWNER", "ton maître")        # nommé dans les consignes du LLM
OWNER_CAP = OWNER[:1].upper() + OWNER[1:]       # en début de phrase
CITY = get("PIDOG_CITY", "Paris")               # météo
FLIP_ADDR = get("PIDOG_FLIP_ADDR")              # enceinte Bluetooth, vide = n'importe laquelle
