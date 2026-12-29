#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Radio en streaming pour PiDog.

Catalogue organisé par FAMILLE (FIP, France Inter, France Info, France
Musique, France Culture, Nova, indépendants) et par GENRE / ENVIE
(« mets une radio jazz », « une radio pour danser »).

Une seule radio à la fois : `play()` arrête tout flux en cours (par PID et par
motif de flux) et vérifie qu'aucun lecteur ne subsiste avant de démarrer.

Lecteur : mpv s'il est présent, sinon cvlc, sinon ffplay — aucune dépendance à
installer, aucune clé API.

    radio.play("fipreggae")
    radio.resolve("mets une radio pour danser")   # -> 'funradio'
    radio.stop()
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

STATE_DIR = "/tmp/pidog_radio"
PIDFILE = os.path.join(STATE_DIR, "radio.pid")
NAMEFILE = os.path.join(STATE_DIR, "radio.name")

FR = "https://icecast.radiofrance.fr/{}-hifi.aac"

# clé -> (libellé, famille, url, genres/envies)
CATALOG: Dict[str, Tuple[str, str, str, Tuple[str, ...]]] = {
    # ---- FIP (webradios thématiques) ----
    "fip": ("FIP", "FIP", FR.format("fip"),
            ("eclectique", "variete", "jazz", "groove", "découverte")),
    "fipjazz": ("FIP Jazz", "FIP", FR.format("fipjazz"),
                ("jazz", "blues", "swing", "bebop")),
    "fipgroove": ("FIP Groove", "FIP", FR.format("fipgroove"),
                  ("groove", "funk", "soul", "disco")),
    "fiprock": ("FIP Rock", "FIP", FR.format("fiprock"),
                ("rock", "indie", "guitare")),
    "fippop": ("FIP Pop", "FIP", FR.format("fippop"), ("pop", "variete")),
    "fipelectro": ("FIP Électro", "FIP", FR.format("fipelectro"),
                   ("electro", "électro", "techno", "house", "electronique",
                    "electronica", "ambient", "danse")),
    "fiphiphop": ("FIP Hip-Hop", "FIP", FR.format("fiphiphop"),
                  ("hiphop", "hip-hop", "rap", "trap", "urban")),
    "fipworld": ("FIP World", "FIP", FR.format("fipworld"),
                 ("world", "monde", "afro", "musiques du monde")),
    "fipmetal": ("FIP Metal", "FIP", FR.format("fipmetal"),
                 ("metal", "hardrock", "hard rock")),
    "fipreggae": ("FIP Reggae", "FIP", FR.format("fipreggae"),
                  ("reggae", "dub", "ska", "ragga", "roots")),
    "fipnouveautes": ("FIP Nouveautés", "FIP", FR.format("fipnouveautes"),
                      ("nouveautes", "nouveautés", "sorties")),
    "fiplatine": ("FIP Latin", "FIP", FR.format("fiplatine"),
                  ("latin", "latina", "latino", "salsa", "cumbia", "bossa")),

    # ---- Radio France généralistes ----
    "franceinter": ("France Inter", "France Inter", FR.format("franceinter"),
                    ("generaliste", "généraliste", "info", "debat", "débat",
                     "culture", "societe", "société")),
    "franceinfo": ("France Info", "France Info", FR.format("franceinfo"),
                   ("info", "infos", "actualite", "actualité", "actualités",
                    "news", "journal")),
    "francemusique": ("France Musique", "France Musique",
                      FR.format("francemusique"),
                      ("classique", "classical", "opera", "opéra", "baroque",
                       "symphonique")),
    "franceculture": ("France Culture", "France Culture",
                      FR.format("franceculture"),
                      ("culture", "philo", "savoir", "documentaire")),
    "francebleu": ("France Bleu", "France Bleu", FR.format("fb1071"),
                   ("regional", "régional", "proximite", "proximité",
                    "generaliste")),

    # ---- indépendantes / privées ----
    "nova": ("Radio Nova", "Nova",
             "https://novazz.ice.infomaniak.ch/novazz-128.mp3",
             ("eclectique", "decouverte", "découverte", "electro", "groove",
              "world", "nouveautes")),
    "tsfjazz": ("TSF Jazz", "TSF", "https://tsfjazz.ice.infomaniak.ch/tsfjazz-high.mp3",
                ("jazz", "swing", "blues")),
    "jazzradio": ("Jazz Radio", "Jazz Radio",
                  "https://jazzradio.ice.infomaniak.ch/jazzradio-high.mp3",
                  ("jazz", "blues", "groove")),
    "swingjazz": ("Swing Jazz", "Jazz Radio",
                  "https://jazzradio.ice.infomaniak.ch/jazz-wr01-128.mp3",
                  ("swing", "jazz", "crooner", "lindy")),
    "radioclassique": ("Radio Classique", "Radio Classique",
                       "https://radioclassique.ice.infomaniak.ch/radioclassique-high.mp3",
                       ("classique", "opera", "opéra")),
    "skyrock": ("Skyrock", "Skyrock", "https://icecast.skyrock.net/s/natio_mp3_128k",
                ("rap", "hiphop", "hip-hop", "trap", "urban", "r&b")),
    "funradio": ("Fun Radio", "Fun", "https://icecast.funradio.fr/fun-1-44-128",
                 ("dance", "danse", "electro", "électro", "club", "techno",
                  "hit", "party", "soiree", "soirée", "dj")),
    "nrj": ("NRJ", "NRJ", "https://cdn.nrjaudio.fm/audio1/fr/30001/mp3_128.mp3",
            ("dance", "danse", "pop", "variete", "variété", "hit", "party",
             "clip", "soiree", "soirée")),
    "ouifm": ("Oüi FM", "Oüi FM", "https://ouifm.ice.infomaniak.ch/ouifm-high.mp3",
              ("rock", "indie", "guitare")),
    "rtl2": ("RTL2", "RTL", "https://icecast.rtl2.fr/rtl2-1-44-128",
             ("rock", "pop", "pop-rock")),
    "rtl": ("RTL", "RTL", "https://icecast.rtl.fr/rtl-1-44-128",
            ("generaliste", "généraliste", "info", "variete")),
    "europe1": ("Europe 1", "Europe 1", "https://stream.europe1.fr/europe1.mp3",
                ("generaliste", "généraliste", "info", "debat", "débat")),
    "rmc": ("RMC", "RMC", "https://audio.bfmtv.com/rmcradio_128.mp3",
            ("info", "sport", "debat", "débat", "talk")),
    "bfm": ("BFM Business", "BFM", "https://audio.bfmtv.com/bfmbusiness_128.mp3",
            ("info", "economie", "économie", "business")),
    "paradise": ("Radio Paradise", "Radio Paradise",
                 "https://stream.radioparadise.com/mp3-128",
                 ("eclectique", "chill", "calme", "relax", "detente",
                  "détente", "rock", "world")),
}

# Ordre de préférence pour une demande générique (« mets la radio »).
PREFERRED: Tuple[str, ...] = ("nova", "fip", "franceinter", "franceinfo")

# Motifs de flux : garantit qu'aucun lecteur ne subsiste avant d'en lancer un.
STREAM_MARKERS = ("icecast.radiofrance.fr", "infomaniak", "skyrock", "impek",
                  "nrjaudio", "bfmtv", "rtl.fr", "europe1", "radioparadise")

_STOP_RE = re.compile(
    r"\b(stop|coupe|couper|arr(ê|e)te|arr(ê|e)ter|éteins|eteins|silence|"
    r"tais[- ]toi|chut|plus de)\b", re.I)
_STOP_CONTEXT = re.compile(
    r"\b(radio|musique|son|audio|fip|nova|inter|info|vlc)\b", re.I)
_RADIO_HINT = re.compile(
    r"\b(radio|station|musique|fip|nova|inter|info|infos|jazz|rock|pop|"
    r"reggae|reggaeton|rap|hip[- ]?hop|hiphop|trap|techno|(é|e)lectro\w*|"
    r"électro|dance|danse|danser|bouger|club|soir(é|e)e|f(ê|e)te|groove|funk|"
    r"soul|disco|classique|op(é|e)ra|baroque|symphonique|world|monde|metal|"
    r"latin[ao]?s?|salsa|bossa|cumbia|chill|calme|relax|d(é|e)tente|dormir|"
    r"vari(é|e)t(é|e)|chanson|blues|country|r&b|urban|g(é|e)n(é|e)raliste|"
    r"journal|actualit(é|e)s?|sport|80)\b",
    re.I)


def _norm(text: str) -> str:
    return (text or "").lower().replace("’", "'")


# Genre / envie détecté -> stations par ordre de préférence.
# Règle générale : on privilégie l'ordre demandé par l'utilisateur
#   nova > fip > france inter > france info
# puis les stations spécialisées quand il n'y a pas de webradio Radio France
# adaptée (rap/danse/rock alternatif…).
GENRE_PICKS: Dict[str, Tuple[str, ...]] = {
    "jazz": ("fipjazz", "tsfjazz"),
    "blues": ("fipjazz", "tsfjazz"),
    "rap": ("fiphiphop", "skyrock"),
    "hiphop": ("fiphiphop", "skyrock"),
    "rnb": ("skyrock", "nrj"),
    "techno": ("fipelectro", "funradio", "nrj"),
    "electro": ("fipelectro", "nova", "funradio", "nrj"),
    "danse": ("fipelectro", "funradio", "nrj"),
    "club": ("funradio", "nrj"),
    "rock": ("fiprock", "ouifm", "rtl2"),
    "metal": ("fipmetal",),
    "pop": ("fippop", "nrj", "rtl2"),
    "reggae": ("fipreggae",),
    "reggaeton": ("fiplatine",),
    "latin": ("fiplatine",),
    "classique": ("francemusique", "radioclassique"),
    "groove": ("fipgroove",),
    "funk": ("fipgroove",),
    "soul": ("fipgroove",),
    "disco": ("fipgroove",),
    "monde": ("fipworld",),
    "nouveautes": ("fipnouveautes",),
    "chill": ("paradise", "francemusique"),
    "info": ("franceinfo", "franceinter", "rmc", "bfm"),
    "sport": ("rmc",),
    "variete": ("nova", "fip", "nrj"),
    "chanson": ("fip", "nova"),
    "annees80": ("rtl2", "paradise"),
}

# Motifs de genre, du plus spécifique au plus général.
_GENRE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"\bhip\s*[- ]?\s*hop\b|\bhiphop\b", "hiphop"),
    (r"\br\s*&\s*b\b|\brnb\b", "rnb"),
    (r"\bann(é|e)es?\s*80\b", "annees80"),
    (r"\breggaeton\b", "reggaeton"),
    (r"\bmusiques?\s+du\s+monde\b", "monde"),
    (r"\b(é|e)lectro\w*\b", "electro"),
    (r"\btechno\b|\btech\s*house\b|\btrance\b|\bhouse\b", "techno"),
    (r"\bjazz\b|\bswing\b|\bbebop\b", "jazz"),
    (r"\bblues\b", "blues"),
    (r"\bgroove\b", "groove"),
    (r"\bfunk\b", "funk"),
    (r"\bsoul\b", "soul"),
    (r"\bdisco\b", "disco"),
    (r"\brock\b", "rock"),
    (r"\bmetal\b", "metal"),
    (r"\bpop\b", "pop"),
    (r"\breggae\b|\bdub\b|\bska\b", "reggae"),
    (r"\blatin[ao]?s?\b|\bsalsa\b|\bcumbia\b|\bbossa\b", "latin"),
    (r"\bclassique\b|\bop(é|e)ra\b|\bbaroque\b|\bsymphonique\b", "classique"),
    (r"\bdanser\b|\bdance\b|\bdansante?\b|\bsoir(é|e)e\b|\bclub\b|"
     r"\bbouger\b|\bfaire\s+la\s+f(ê|e)te\b", "danse"),
    (r"\bchill\b|\bcalme\b|\brelax\b|\bd(é|e)tente\b|\bdormir\b", "chill"),
    (r"\binfos?\b|\bactualit(é|e)s?\b|\bjournal\b|\bnouvelle?s?\b", "info"),
    (r"\bsport\b", "sport"),
    (r"\bvari(é|e)t(é|e)s?\b", "variete"),
    (r"\bchanson\b", "chanson"),
    (r"\bworld\b|\bmonde\b|\bafro\b", "monde"),
    (r"\bnouveaut(é|e)s?\b", "nouveautes"),
    (r"\brap\b|\btrap\b|\burban\b", "rap"),
)


def detect_genre(text: str) -> Optional[str]:
    low = _norm(text)
    for pattern, genre in _GENRE_PATTERNS:
        if re.search(pattern, low):
            return genre
    return None


def stop_intent(text: str) -> bool:
    """« coupe la radio », « arrête la musique » -> True."""
    low = _norm(text)
    return bool(_STOP_RE.search(low) and _STOP_CONTEXT.search(low))


def resolve(text: str) -> Optional[str]:
    """Déduit une station d'une phrase. None si ce n'est pas une demande radio."""
    low = _norm(text)
    if not low.strip():
        return None
    if not _RADIO_HINT.search(low):
        return None
    compact = re.sub(r"[\s'\-]+", "", low)

    # 1) nom exact de station (« fipreggae », « fip reggae »)
    for key in sorted(CATALOG, key=len, reverse=True):
        if key in compact:
            return key
    # 2) libellé (« france info », « radio classique »)
    for key, (label, _f, _u, _g) in CATALOG.items():
        if _norm(label) in low:
            return key
    # 3) famille (« france inter », « france culture »)
    for key, (_l, family, _u, _g) in CATALOG.items():
        if len(family) > 4 and _norm(family) in low:
            return key
    # 4) genre / envie
    genre = detect_genre(low)
    if genre:
        for candidate in GENRE_PICKS.get(genre, ()):
            if candidate in CATALOG:
                return candidate
    # 5) demande générique
    if re.search(r"\b(radio|musique)\b", low):
        return PREFERRED[0]
    return None


def label_of(key: str) -> str:
    return CATALOG.get(key, (key, "", "", ()))[0]


def family_of(key: str) -> str:
    return CATALOG.get(key, ("", "", "", ()))[1]


def _player() -> Optional[Tuple[str, List[str]]]:
    mpv = shutil.which("mpv")
    if mpv:
        return mpv, ["--no-video", "--really-quiet"]
    cvlc = shutil.which("cvlc")
    if cvlc:
        return cvlc, ["--intf", "dummy", "--no-video", "--quiet"]
    ffplay = shutil.which("ffplay")
    if ffplay:
        return ffplay, ["-nodisp", "-autoexit", "-loglevel", "quiet"]
    return None


def _running_pid() -> Optional[int]:
    try:
        with open(PIDFILE) as fh:
            pid = int(fh.read().strip())
    except Exception:
        return None
    try:
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


def _streams_alive() -> int:
    alive = 0
    for marker in STREAM_MARKERS:
        try:
            res = subprocess.run(["pgrep", "-f", marker],
                                 capture_output=True, text=True)
            alive += len([l for l in (res.stdout or "").split() if l])
        except Exception:
            pass
    return alive


def _kill_streams() -> None:
    for marker in STREAM_MARKERS:
        try:
            subprocess.run(["pkill", "-f", marker], capture_output=True)
        except Exception:
            pass


def stop(wait: float = 4.0) -> Dict[str, Any]:
    """Coupe la radio et garantit qu'aucun lecteur ne subsiste."""
    pid = _running_pid()
    was = None
    try:
        with open(NAMEFILE) as fh:
            was = fh.read().strip()
    except Exception:
        pass
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    _kill_streams()
    deadline = time.time() + wait
    while time.time() < deadline and _streams_alive() > 0:
        _kill_streams()
        time.sleep(0.25)
    for path in (PIDFILE, NAMEFILE):
        try:
            os.unlink(path)
        except OSError:
            pass
    return {"ok": True, "stopped": was or "aucune radio",
            "remaining": _streams_alive()}


def status() -> Dict[str, Any]:
    pid = _running_pid()
    name = None
    if pid:
        try:
            with open(NAMEFILE) as fh:
                name = fh.read().strip()
        except Exception:
            name = "inconnue"
    return {"ok": True, "playing": bool(pid), "station": name, "pid": pid}


def play(station: str, volume: Optional[int] = None,
         sink: Optional[str] = None) -> Dict[str, Any]:
    """Démarre une station (coupe toujours la précédente)."""
    key = station if station in CATALOG else resolve(station)
    if not key:
        return {"ok": False, "error": f"station inconnue : {station}",
                "available": sorted(CATALOG)}
    label = label_of(key)
    url = CATALOG[key][2]

    player = _player()
    if not player:
        return {"ok": False,
                "error": "aucun lecteur audio (mpv, cvlc ou ffplay requis)"}
    binary, base = player

    stop()                                  # une seule radio à la fois
    leftover = _streams_alive()
    if leftover:
        return {"ok": False,
                "error": f"{leftover} lecteur(s) déjà actif(s) — refus de "
                         "superposer deux radios"}

    os.makedirs(STATE_DIR, exist_ok=True)
    cmd = [binary, *base]
    if volume is not None:
        if "cvlc" in binary:
            cmd += ["--volume", str(max(0, min(512, int(volume * 2.56))))]
        elif "mpv" in binary:
            cmd += [f"--volume={int(volume)}"]
    cmd.append(url)

    env = os.environ.copy()
    if sink:
        env["PULSE_SINK"] = sink
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env,
                                start_new_session=True)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    with open(PIDFILE, "w") as fh:
        fh.write(str(proc.pid))
    with open(NAMEFILE, "w") as fh:
        fh.write(label)

    time.sleep(1.2)
    if proc.poll() is not None:
        return {"ok": False, "error": f"le flux {label} n'a pas démarré",
                "station": label}
    live = _streams_alive()
    if live > 1:
        stop()
        return {"ok": False,
                "error": f"{live} flux détectés — arrêt par précaution"}
    return {"ok": True, "station": label, "family": family_of(key),
            "player": os.path.basename(binary), "pid": proc.pid}


def describe() -> str:
    info = status()
    if not info["playing"]:
        return "aucune radio"
    return f"{info['station']} en cours"


def genres() -> str:
    """Résumé lisible du catalogue, pour l'aide."""
    by_family: Dict[str, List[str]] = {}
    for key, (label, family, _u, _g) in CATALOG.items():
        by_family.setdefault(family, []).append(label)
    lines = []
    for family in sorted(by_family):
        lines.append(f"  {family:16} {', '.join(sorted(set(by_family[family])))}")
    return "\n".join(lines)


def verify(timeout: int = 6, prune: bool = False) -> Dict[str, Any]:
    """Teste tous les flux du catalogue (utile après un ajout)."""
    import requests
    dead = []
    alive = []
    for key, (label, _f, url, _g) in CATALOG.items():
        try:
            resp = requests.get(url, timeout=(3, timeout), stream=True,
                                headers={"User-Agent": "PiDog/1.0"})
            ok = resp.status_code == 200
            resp.close()
        except Exception:
            ok = False
        (alive if ok else dead).append(key)
        print(("  OK  " if ok else "  KO  ") + f"{key:16} {label}")
    return {"ok": True, "alive": alive, "dead": dead}


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if not args or args[0] == "status":
        print(status())
    elif args[0] == "stop":
        print(stop())
    elif args[0] == "list":
        print(genres())
    elif args[0] == "verify":
        verify()
    elif args[0] == "resolve":
        print(resolve(" ".join(args[1:])))
    else:
        print(play(" ".join(args)))
