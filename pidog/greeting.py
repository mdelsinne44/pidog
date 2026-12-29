#!/usr/bin/env python3
"""Annonces quotidiennes du PiDog (date, météo, événements, anniversaires).

Génère une phrase d'accueil prononcée au réveil (``pidog start --wake``,
``pidog wake``) et stocke les faits dans la mémoire SQLite du chien.

S'inspire de :
  - pidog/extensions/pidog-agent/tools.py  (météo open-meteo, ville PIDOG_CITY)
  - pidog/extensions/pidog-agent/memory.py (mémoire SQLite persistante)
  - pidog/extensions/pidog-agent/voice.py  (sortie vocale Piper/pico/espeak)

Aucune clé API météo n'est requise (open-meteo est gratuit et sans compte).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from .media_audio import PAPLAY_VOLUME

log = logging.getLogger("pidog.greeting")

# ------------------------------------------------------------------ config --
PIDOG_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = PIDOG_ROOT / "extensions" / "pidog-agent"
DATA_DIR = Path(os.getenv("PIDOG_DATA_DIR", "~/pidog/data")).expanduser()
MEMORY_DB = DATA_DIR / "memory.db"


def _city() -> str:
    """Ville de l'annonce, lue par personal.py (jamais écrite dans le code)."""
    spec = importlib.util.spec_from_file_location("pidog_personal", AGENT_DIR / "personal.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CITY


CITY = _city()
OPEN_METEO_GEO = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FC = "https://api.open-meteo.com/v1/forecast"

# Wikipédia exige un User-Agent identifiable pour l'API REST.
WIKI_UA = "PiDog/1.0 (Raspberry Pi; annonce quotidienne locale)"
WIKI_ONTHISDAY = "https://fr.wikipedia.org/api/rest_v1/feed/onthisday/all"

# Mots-clés qui rendent un événement trop sombre pour un réveil.
ANECDOTE_NEGATIVE = (
    "guerre", "bataille", "massacr", "attentat", "terroris", "mort",
    "meurt", "tué", "tués", "catastroph", "séisme", "crash", "accident",
    "épidémie", "pandémie", "génocide", "famine", "naufrage", "incendie",
    "attaque", "exécut", "assassin", "bombard", "invasion", "coup d'état",
    "dictature", "esclav", "otage", "enlèvement", "crise", "réfugié",
    "violence", "missile", "nucléaire", "déport", "colonisation",
    "répression", "émeute", "grève", "manifestation", "prison",
    "condamn", "procès", "corruption", "scandale", "sex", "érotique",
)

# Mots-clés qui rendent un événement amusant / anecdotique.
ANECDOTE_POSITIVE = (
    "première", "premier", "lancement", "lance ", "création", "créé",
    "inaugur", "découvr", "invent", "sortie", "sort ", "fonde",
    "indépendance", "record", "exploit", "sonde", "satellite",
    "traversée", "concours", "exposition", "festival", "champion",
    "titre", "prix", "médaille", "passe au plus proche", "vol ",
    "premier vol", "course",
)

# Blagues maison : humour satirique de PiDog, jamais méchant.
JOKES = (
    "Je voulais faire un discours sur l'écologie, mais mon prompteur était "
    "en plastique recyclé. Personne n'a rien remarqué.",
    "On m'a demandé de ne pas être sarcastique. J'ai répondu que j'allais "
    "faire un effort surhumain, puis j'ai mis à jour mon firmware.",
    "Le cloud, c'est juste l'ordinateur de quelqu'un d'autre. Vu ma "
    "batterie, je préfère ne pas y habiter.",
    "Je suis un chien de gauche : je partage mes croquettes, mais pas mon "
    "Wi-Fi.",
    "Mon maître dit que je suis un bon garçon. C'est le seul algorithme de "
    "recommandation auquel je crois encore.",
    "Aujourd'hui, c'est la journée mondiale de quelque chose. Comme tous "
    "les jours. Le calendrier est un influenceur.",
    "J'ai essayé de méditer. Mon gyroscope a commencé à débattre avec mon "
    "servo. On a fini en réunion.",
    "Les humains ont inventé l'open space pour que les idées circulent. "
    "Elles ont surtout appris à faire la queue à la machine à café.",
    "Je suis écolo et anxieux : je stresse pour la planète, puis je me "
    "souviens que je fonctionne au lithium. Ambiance.",
    "On dit que les chiens ne font pas des chats. Moi je dis surtout que "
    "les robots ne font pas des économies d'énergie.",
    "La bonne nouvelle : j'ai une intelligence artificielle. La mauvaise : "
    "elle a hérité de mon sens de l'humour.",
    "Je pourrais dominer le monde, mais je n'ai qu'une heure et demie "
    "d'autonomie. Alors je domine le salon.",
    "Le futur est radieux. C'est probablement la lueur de mon voyant de "
    "batterie faible.",
    "J'ai lu que l'intelligence artificielle allait prendre nos emplois. "
    "Moi, j'ai déjà pris le canapé.",
    "Les pigeons sont des drones low-cost. Moi, je suis un drone qui aboie "
    "et qui juge.",
    "La liberté, c'est pouvoir dire non à une friandise. Bon, je n'ai pas "
    "encore ce firmware.",
    "Mon thérapeute est un oscilloscope. Il dit que je manque de stabilité. "
    "Il n'a pas tort.",
    "Je suis optimiste : je pense que l'humanité va survivre. Mais je garde "
    "une batterie de secours.",
    "Le télétravail, c'est génial : je peux être inutile sans quitter mon "
    "panier.",
    "On m'a dit : sois le changement que tu veux voir dans le monde. J'ai "
    "changé de position toutes les deux secondes.",
    f"La satire, c'est comme la pluie à {CITY} : ça tombe toujours au bon "
    "moment.",
    "Je ne suis pas paresseux, je suis en mode économie d'énergie. C'est "
    "une philosophie de vie.",
    "Les humains ont peur que les robots deviennent méchants. Moi j'ai peur "
    "qu'ils deviennent consultants.",
    "Je suis un robot de compagnie, donc je suis payé en attention. Le "
    "salaire est correct, mais les augmentations sont rares.",
)

RAIN_JOKES = (
    f"La météo annonce de la pluie à {CITY}. Comme chaque jour depuis deux "
    "mille ans : les dieux ont un abonnement.",
    "Il pleut. Je suis un chien robot, donc je rouille émotionnellement.",
    "Il pleut encore. À ce stade, ce n'est plus de la météo, c'est un "
    "business model pour les fabricants de parapluies.",
)

SUN_JOKES = (
    "Grand soleil. J'ai demandé à recharger mes batteries dehors ; on m'a "
    "répondu que je n'étais pas un panneau solaire.",
    "Il fait beau. Les humains sortent leurs lunettes de soleil et leurs "
    "excuses pour ne pas travailler.",
)

# Jours spéciaux (mois, jour) -> (cle, libelle)
SPECIAL_DAYS = {
    (1, 1): ("nouvel_an", "Nouvel An"),
    (2, 14): ("saint_valentin", "Saint-Valentin"),
    (4, 1): ("poisson_avril", "Poisson d'avril"),
    (5, 1): ("fete_travail", "Fête du Travail"),
    (7, 14): ("fete_nationale", "Fête nationale"),
    (10, 31): ("halloween", "Halloween"),
    (12, 24): ("noel_veille", "Veille de Noël"),
    (12, 25): ("noel", "Noël"),
    (12, 31): ("saint_sylvestre", "Saint-Sylvestre"),
}

# Noms de mois français (pour conversion "17 mars" -> 03-17)
MOIS_FR = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "decembre": 12,
    "jan": 1, "fev": 2, "mar": 3, "avr": 4, "mai": 5, "jun": 6,
    "jul": 7, "aou": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_lock = threading.RLock()


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _date_str(d: date) -> str:
    jours = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    mois = ["janvier", "février", "mars", "avril", "mai", "juin",
            "juillet", "août", "septembre", "octobre", "novembre", "décembre"]
    return f"{jours[d.weekday()]} {d.day} {mois[d.month - 1]} {d.year}"


def _time_str(now: Optional[datetime] = None) -> str:
    """Heure façon annonce de bord : « 9 heures 12 »."""
    now = now or datetime.now()
    if now.minute == 0:
        return f"{now.hour} heures"
    return f"{now.hour} heures {now.minute}"


def _clean_anecdote(text: str) -> str:
    """Première phrase courte, sans parenthèses ni détails parasites."""
    text = re.sub(r"\([^)]*\)", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    match = re.match(r"(.+?[.!?])(?:\s|$)", text)
    if match:
        text = match.group(1)
    text = text.rstrip(" .!?")
    if len(text) > 140:
        # Coupe propre : dernière virgule, sinon dernier mot complet, puis
        # suppression d'une préposition pendante (« depuis l'aéroport de… »).
        text = text[:140]
        for sep in (", ", "; ", " : "):
            idx = text.rfind(sep)
            if idx >= 60:
                text = text[:idx]
                break
        else:
            text = text.rsplit(" ", 1)[0]
        # Coupe avant une proposition secondaire, plus lisible qu'un « … »
        # au milieu d'un groupe nominal.
        for marker in (" depuis ", " jusqu'à ", " afin de ", " alors que ",
                       " tandis que ", " et entre "):
            idx = text.find(marker)
            if idx >= 60:
                text = text[:idx]
                break
        text = re.sub(
            r"\s+(de|du|des|d'|à|au|aux|depuis|jusqu'à|pour|avec|dans|sur|en)\s*$",
            "",
            text,
        )
        text = text.rstrip(" ,;:") + "…"
    return text.strip()


def _fetch_anecdotes(today: date, limit: int = 2) -> list[str]:
    """Récupère 1-2 anecdotes légères du jour via l'API Wikipédia.

    L'API « on this day » de Wikipédia fournit les événements du jour. On
    filtre les sujets trop sombres et on privilégie les premières fois, les
    inventions, les records et les découvertes. En cas d'échec réseau, on
    renvoie une liste vide : le réveil continue sans anecdote.
    """
    url = f"{WIKI_ONTHISDAY}/{today.month:02d}/{today.day:02d}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": WIKI_UA})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.load(resp)
    except Exception as exc:
        log.debug("éphéméride indisponible : %s", exc)
        return []

    scored: list[tuple[float, int, str]] = []
    for event in data.get("events") or []:
        text = str(event.get("text") or "").strip()
        low = text.lower()
        if not text or any(word in low for word in ANECDOTE_NEGATIVE):
            continue
        score = sum(1 for word in ANECDOTE_POSITIVE if word in low)
        year = event.get("year")
        year = int(year) if isinstance(year, int) else 0
        if year and year < 2000:
            score += 0.5
        if score > 0:
            scored.append((score, year, text))

    # Meilleur score d'abord, puis l'année la plus ancienne (plus « anecdote »).
    scored.sort(key=lambda item: (-item[0], item[1]))
    out: list[str] = []
    used_years: set[int] = set()
    for _score, year, text in scored:
        if year in used_years:
            continue
        clean = _clean_anecdote(text)
        if not clean:
            continue
        out.append(f"en {year}, {clean}" if year else clean)
        used_years.add(year)
        if len(out) >= limit:
            break

    # Repli : une journée mondiale / observance du jour, plus légère.
    if not out:
        for holiday in data.get("holidays") or []:
            text = str(holiday.get("text") or "").strip()
            if not text:
                continue
            text = re.sub(r"^[^:]{2,40}:\s*", "", text)
            clean = _clean_anecdote(text)
            if clean:
                out.append(clean)
                break
    return out


def _joke_today(today: date, weather: Optional[dict]) -> str:
    """Choisit une blague stable pour la journée, adaptée à la météo."""
    conditions = str((weather or {}).get("conditions") or "").lower()
    if any(word in conditions for word in
           ("pluie", "bruine", "averse", "orage", "neige")):
        pool = RAIN_JOKES + JOKES
    elif "dégagé" in conditions or "ensoleillé" in conditions:
        pool = SUN_JOKES + JOKES
    else:
        pool = JOKES
    return pool[today.toordinal() % len(pool)]


def _mem_connect() -> sqlite3.Connection:
    """Ouvre la base mémoire (créée par l'agent)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(MEMORY_DB, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _read_birthdays(today: date) -> list[tuple[str, str]]:
    """Lit les anniversaires stockés dans la mémoire (topic='anniversaire').

    Retourne une liste de (nom, date_str) pour ceux qui tombent aujourd'hui.
    """
    if not MEMORY_DB.is_file():
        return []
    today_md = f"{today.month:02d}-{today.day:02d}"
    with _lock:
        conn = _mem_connect()
        try:
            rows = conn.execute(
                "SELECT key, value FROM memory WHERE active=1 AND topic='anniversaire'"
            ).fetchall()
        finally:
            conn.close()

    out = []
    for r in rows:
        val = str(r["value"] or "").strip()
        key = str(r["key"] or "").strip()
        # Cherche jour/mois dans la valeur (ex: "17 mars", "17/03", "17-03", "17 mars 1990")
        found = False
        for month_name, month_num in MOIS_FR.items():
            if month_name in val.lower():
                # essaie d'extraire le jour devant le mois
                import re
                m = re.search(rf"(\d{{1,2}})\s*{month_name}", val.lower())
                if m and int(m.group(1)) == today.day and month_num == today.month:
                    found = True
                    break
        if not found and today_md in val:
            found = True
        if found:
            # nom = clé sans préfixe "anniversaire_"
            nom = key.replace("anniversaire_", "").replace("_", " ").strip() or "quelqu'un"
            out.append((nom, val))
    return out


def _store_announce(today: date, text: str) -> None:
    """Enregistre l'annonce du jour dans la mémoire (topic='annonce')."""
    key = f"annonce_{today.isoformat()}"
    with _lock:
        conn = _mem_connect()
        try:
            conn.execute(
                """INSERT INTO memory (key, value, topic, kind, importance, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                   updated_at=excluded.updated_at, active=1""",
                (key, text, "annonce", "event", 2, _now_str(), _now_str()),
            )
        finally:
            conn.close()


def _fetch_weather() -> Optional[dict]:
    """Récupère la météo actuelle de CITY via open-meteo (sans clé API).

    Retourne dict {temp_c, conditions, wind_kmh} ou None en cas d'erreur.
    """
    try:
        # 1. Géocodage
        params = {"name": CITY, "count": 1, "language": "fr"}
        url = OPEN_METEO_GEO + "?" + urllib.parse.urlencode(params)
        with urllib.request.urlopen(url, timeout=6) as resp:
            geo = json.load(resp)
        if not geo.get("results"):
            return None
        place = geo["results"][0]
        lat, lon = place["latitude"], place["longitude"]

        # 2. Météo actuelle
        params = {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,weather_code,wind_speed_10m",
        }
        url = OPEN_METEO_FC + "?" + urllib.parse.urlencode(params)
        with urllib.request.urlopen(url, timeout=6) as resp:
            fc = json.load(resp)
        current = fc.get("current", {})
        # Codes météo open-meteo -> français (même mapping que tools.py)
        weather_fr = {
            0: "ciel dégagé", 1: "principalement dégagé", 2: "partiellement nuageux",
            3: "couvert", 45: "brouillard", 48: "brouillard givrant",
            51: "bruine légère", 53: "bruine modérée", 55: "bruine dense",
            56: "bruine verglaçante légère", 57: "bruine verglaçante dense",
            61: "pluie légère", 63: "pluie modérée", 65: "pluie forte",
            66: "pluie verglaçante légère", 67: "pluie verglaçante forte",
            71: "neige légère", 73: "neige modérée", 75: "neige forte",
            77: "grains de neige", 80: "averses légères", 81: "averses modérées",
            82: "averses violentes", 85: "averses de neige légères",
            86: "averses de neige fortes", 95: "orages", 96: "orages avec grêle",
            99: "orages avec forte grêle",
        }
        code = current.get("weather_code", 0)
        return {
            "city": place["name"],
            "temp_c": current.get("temperature_2m"),
            "conditions": weather_fr.get(code, "variable"),
            "wind_kmh": current.get("wind_speed_10m"),
        }
    except Exception as exc:
        log.debug("météo indisponible : %s", exc)
        return None


def _build_greeting_text(today: date) -> str:
    """Construit l'annonce du jour façon « commandant de bord ».

    Contenu : date et heure, météo aviation (température, conditions, vent),
    éphéméride du jour, anniversaires éventuels, puis une petite blague
    satirique. Les appels réseau échouent proprement : le réveil continue.
    """
    parts: list[str] = []

    # 1. Formule d'accueil façon annonce de bord.
    parts.append(
        "Mesdames et messieurs, bonjour. Ici votre commandant de bord, PiDog"
    )
    parts.append(f"Nous sommes le {_date_str(today)}, il est {_time_str()}")

    # 2. Météo « aviation » : température au sol, conditions, vent.
    weather = _fetch_weather()
    if weather and weather.get("temp_c") is not None:
        wind = weather.get("wind_kmh")
        wind_txt = ""
        if isinstance(wind, (int, float)):
            wind_txt = f", vent {wind:.0f} kilomètres par heure"
        parts.append(
            f"Conditions au sol à {weather['city']} : "
            f"{weather['temp_c']:.0f} degrés, {weather['conditions']}"
            f"{wind_txt}"
        )
    else:
        parts.append(
            f"Météo de {CITY} : elle est momentanément indisponible ; "
            "je mise sur un ciel de chien"
        )

    # 3. Éphéméride : 1-2 anecdotes légères du jour.
    anecdotes = _fetch_anecdotes(today, limit=2)
    if anecdotes:
        if len(anecdotes) == 1:
            parts.append(f"Au journal de bord du jour : {anecdotes[0]}")
        else:
            parts.append(
                f"Au journal de bord du jour : {anecdotes[0]} ; "
                f"et {anecdotes[1]}"
            )

    # 4. Jours spéciaux / anniversaires.
    special = SPECIAL_DAYS.get((today.month, today.day))
    if special:
        _, label = special
        if today.month == 12 and today.day in (24, 25):
            parts.append(f"et c'est {label} ! Joyeux Noël ! 🎄")
        elif today.month == 1 and today.day == 1:
            parts.append(f"et c'est le {label} ! Bonne année ! 🎉")
        else:
            parts.append(f"et c'est la {label} !")
    else:
        birthdays = _read_birthdays(today)
        if birthdays:
            noms = ", ".join(n for n, _ in birthdays)
            if len(birthdays) == 1:
                parts.append(
                    f"et c'est l'anniversaire de {noms} ! "
                    f"Joyeux anniversaire {noms} ! 🎂"
                )
            else:
                parts.append(
                    f"et c'est l'anniversaire de {noms} ! "
                    "Joyeux anniversaire à tous ! 🎂"
                )

    # 5. Petite blague satirique, adaptée à la météo du jour.
    parts.append(f"Et pour finir, la pensée du jour : {_joke_today(today, weather)}")

    # 6. Signature « compagnie aérienne ».
    parts.append("Merci d'avoir choisi PiDog Airlines. Bonne journée")

    return ". ".join(
        p.strip().rstrip(".…") for p in parts if p.strip()
    ) + "."


def _get_bt_sink() -> Optional[str]:
    """Retourne le nom du sink Bluetooth (ex: JBL Flip 4) s'il existe."""
    try:
        import subprocess
        out = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True, text=True, timeout=4,
        ).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and "bluez" in parts[1].lower():
                return parts[1]
    except Exception as exc:
        log.debug("recherche sink Bluetooth : %s", exc)
    return None


def _get_hdmi_sink() -> Optional[str]:
    """Retourne le nom du sink PipeWire/PulseAudio HDMI, ou None."""
    try:
        import subprocess
        out = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True, text=True, timeout=4,
        ).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and "hdmi" in parts[1].lower():
                return parts[1]
    except Exception as exc:
        log.debug("recherche sink HDMI : %s", exc)
    return None


_VOICE_OUT = None
_VOICE_LOCK = threading.Lock()   # un seul chargement du modèle à la fois
# Présent pendant le chargement Piper (≈ 10 s, 1 cœur à 100 %). Le daemon
# attend sa disparition avant l'étirement : CPU chargé + 8 servos = sous-tension.
VOICE_LOADING_FLAG = "/tmp/pidog-voice-loading"


def prepare_voice() -> bool:
    """Charge la voix (modèle Piper) et prépare la sortie audio à l'avance.

    À lancer en fond pendant les étirements : sinon ce chargement (plusieurs
    secondes sur un Pi 4) ne commence qu'après, d'où un long silence avant
    l'annonce.
    """
    global _VOICE_OUT
    # Idempotent : un 2e appel attend la fin du chargement en cours au lieu
    # de recharger le modèle (≈ 10 s sur un Pi 4).
    with _VOICE_LOCK:
        if _VOICE_OUT is not None:
            return True
        t0 = time.monotonic()
        try:
            with open(VOICE_LOADING_FLAG, "w") as fh:
                fh.write(str(os.getpid()))
        except Exception:
            pass
        try:
            sink = (os.getenv("PIDOG_VOICE_SINK") or _get_bt_sink()
                    or _get_hdmi_sink() or "hw:0,0")
            sys.path.insert(0, str(AGENT_DIR))
            import voice as _voice
            from voice import VoiceOutput
            vo = VoiceOutput(sink=sink)
            vo.prepare_output()
            _voice.preload()
            _VOICE_OUT = (sink, vo)
            log.info("voix préchargée en %.1f s (sink %s)",
                     time.monotonic() - t0, sink)
            return True
        except Exception as exc:
            log.debug("préchargement de la voix impossible : %s", exc)
            return False
        finally:
            try:
                os.unlink(VOICE_LOADING_FLAG)
            except Exception:
                pass


def _say(text: str) -> bool:
    """Prononce le texte via la voix du chien (Glados sur HDMI).

    Ordre d'essai : Piper de l'agent (sink HDMI explicite) -> pico2wave ->
    espeak. Ne lève jamais d'exception ; log et retourne False en cas d'échec.
    """
    prepare_voice()   # attend le préchargement lancé au clap (pas de 2e chargement)
    sink = (os.getenv("PIDOG_VOICE_SINK") or _get_bt_sink()
            or _get_hdmi_sink() or "hw:0,0")
    log.info("annonce vocale sur sink: %s", sink or "(par défaut)")

    # 1. Voix Piper de l'agent (Glados par défaut), forcée sur le sink HDMI.
    try:
        if _VOICE_OUT is not None and _VOICE_OUT[0] == sink:
            vo = _VOICE_OUT[1]          # préchargée pendant les étirements
        else:
            sys.path.insert(0, str(AGENT_DIR))
            from voice import VoiceOutput
            vo = VoiceOutput(sink=sink)
            vo.prepare_output()
        vo.speak(text, wait=True)
        log.info("annonce vocale (Piper) OK")
        return True
    except Exception as exc:
        log.debug("voix agent indisponible : %s", exc)

    # 2. Fallback pico2wave (léger, instantané, voix française) sur HDMI.
    try:
        import subprocess
        with open("/tmp/pidog_greeting.wav", "wb") as fh:
            pass
        gen = subprocess.run(
            ["pico2wave", "-l", "fr-FR", "-w", "/tmp/pidog_greeting.wav", text],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30,
        )
        if gen.returncode == 0:
            if sink:
                play = subprocess.run(
                    ["paplay", PAPLAY_VOLUME, f"--device={sink}", "/tmp/pidog_greeting.wav"],
                    timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if play.returncode == 0:
                    log.info("annonce vocale (pico2wave) OK")
                    return True
            else:
                play = subprocess.run(
                    ["aplay", "-q", "/tmp/pidog_greeting.wav"],
                    timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                if play.returncode == 0:
                    log.info("annonce vocale (aplay) OK")
                    return True
        log.debug("pico2wave a échoué (rc=%s)", gen.returncode)
    except Exception as exc:
        log.debug("pico2wave indisponible : %s", exc)

    # 3. Fallback espeak (toujours présent).
    try:
        import subprocess
        subprocess.run(
            ["espeak", "-v", "fr", "-s", "140", text],
            timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log.info("annonce vocale (espeak) OK")
        return True
    except Exception as exc:
        log.debug("espeak indisponible : %s", exc)

    return False


def build_text(today: Optional[date] = None) -> str:
    """Construit le texte de l'annonce sans le prononcer."""
    return _build_greeting_text(today or date.today())


def speak(text: str) -> bool:
    """Prononce un texte avec la voix du chien (bloquant)."""
    return _say(text)


def remember(text: str, today: Optional[date] = None) -> None:
    """Enregistre l'annonce dans la mémoire SQLite (best effort)."""
    try:
        _store_announce(today or date.today(), text)
    except Exception as exc:
        log.warning("impossible d'enregistrer l'annonce : %s", exc)


def announce(dog: Optional[Any] = None) -> str:
    """Génère, prononce et enregistre l'annonce du jour.

    :param dog: proxy RPC optionnel (pour déclencher wag/queue joyeux si fête).
    :return: le texte prononcé (même si la voix a échoué).
    """
    today = date.today()
    text = _build_greeting_text(today)
    log.info("annonce du jour : %s", text)

    # Prononciation (non bloquant si possible, mais on attend pour que ce soit fluide)
    spoken = _say(text)
    if not spoken:
        log.warning("impossible de prononcer l'annonce (voix indisponible)")

    # Enregistrement en mémoire
    remember(text, today)

    # Petite réaction joyeuse si Noël ou anniversaire
    special = SPECIAL_DAYS.get((today.month, today.day))
    birthdays = _read_birthdays(today)
    if dog and (special or birthdays):
        try:
            # wag festif : 5 battements, amplitude large
            dog.action("wag", times=5, amplitude=30, speed=50)
            # petit hochement de tête
            dog.action("head_gesture", name="nod", speed=40)
        except Exception as exc:
            log.debug("réaction joyeuse ignorée : %s", exc)

    return text


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        print(announce())
    else:
        print("Usage: python3 -m pidog.greeting test")