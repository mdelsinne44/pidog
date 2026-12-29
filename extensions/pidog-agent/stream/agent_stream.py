#!/usr/bin/env python3
"""PiDog — agent vocal STREAMING (wake word « PiDog »).

Chaîne temps réel :
    parec (micro JBL, 16 kHz mono, flux permanent)
      -> Vosk wake-word (grammaire « pidog ») en veille
      -> Vosk streaming, fin de phrase par endpointing (silence)
      -> routage : commande locale  |  LLM Groq (stream=True)
      -> TTS Piper phrase-par-phrase (synthèse chevauchée à la lecture)
      -> aplay sur la JBL

Design :
  * 100 % asyncio : mic, LLM et TTS ne se bloquent jamais mutuellement.
  * Pendant la playback (`SPEAKING`), le micro reste consommé mais ignoré
    (la JBL est à la fois haut-parleur et micro en HFP → anti-écho).
    Barge-in (couper la parole en cours) : non implémenté — prochaine étape.
  * Un seul modèle Vosk light chargé (~66 Mo), partagé par les deux
    recognizers (wake + commande) : léger et réactif sur Pi4.
  * Robustesse Bluetooth : parec relancé automatiquement si le flux meurt.

Usage :  python3 agent_stream.py            (normalement lancé par `pidog start --stream`,
                                             lui-même déclenché par le double clap)
"""
import sys
sys.path.append("/home/utilisateur")  # robot_guardian.py (hors repo)
_AGENT_DIR = "/home/utilisateur/pidog/extensions/pidog-agent"
_REPO_ROOT = "/home/utilisateur/pidog"
for _path in (_REPO_ROOT, _AGENT_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# Garde-fou optionnel : si le module a disparu, le service doit quand même
# démarrer (avant, l'ImportError tuait le process avant le moindre log).
try:
    from robot_guardian import RobotGuardian
    guardian = RobotGuardian()
except Exception as _guardian_error:
    guardian = None
    print(f"[stream] robot_guardian indisponible ({_guardian_error}) — "
          "démarrage sans garde-fou.", flush=True)

import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import time
from collections import deque
from typing import Optional

# BASE + .env AVANT les imports locaux : memory.py lit os.environ au moment de
# l'import (PIDOG_MEMORY_DB, PIDOG_DATA_DIR…). Chargé plus bas, un réglage
# posé dans .env serait ignoré par la voix mais honoré par le CLI — écart
# silencieux entre les deux canaux.
BASE = os.path.dirname(os.path.abspath(__file__))
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(BASE), ".env"))  # racine de l'extension
    load_dotenv(os.path.join(BASE, ".env"))  # éventuel .local dans voice/
except Exception:
    pass

from audio_io import VOLUME_ARG
import env_vision
import llm_providers as llm
import memory
import stt
import tools
from action_runner import execute_action_block, extract_action_code

memory.memory_init()

import requests
from vosk import KaldiRecognizer, Model, SetLogLevel

SetLogLevel(-1)  # Vosk silencieux (on a nos propres logs)

import atexit
import signal


def _reset_pidog_on_exit():
    # Coupe le micro (parec) et réinitialise le chien
    try:
        subprocess.run(["killall", "-SIGTERM", "parec"], capture_output=True)
        subprocess.run(["killall", "-SIGTERM", "aplay", "paplay"], capture_output=True)
    except Exception:
        pass
    try:
        from pidog import get_pidog, is_ready
        if not is_ready():
            return
        dog = get_pidog()
        # Pas de changement de posture ici : main() couche déjà le chien, et
        # un « sit » à la sortie le relevait juste avant le sommeil profond.
        dog.rgb_strip.set_mode(style="listen", color="black", brightness=0)
        print("[atexit] LED éteinte. Mic coupé.", flush=True)
    except Exception:
        pass

atexit.register(_reset_pidog_on_exit)

# ------------------------------------------------------------------ FIX GPIO BUSY

def fix_gpio_busy():
    """Tue les processus audio bloquants et les instances concurrentes.

    NB : on ne libère PAS le singleton Pidog ici. Dans un process frais il
    n'existe pas, et release_pidog() fermait le pin factory gpiozero via
    mcu.deinit() — ce qui rendait toute construction Pidog() impossible dans
    ce process : le chien restait sans posture init (couché/tête droite)
    à chaque démarrage du service.
    """
    for proc in ("parec", "aplay", "paplay", "mpv", "piper"):
        subprocess.run(["killall", "-SIGTERM", proc], capture_output=True)
    # WAV de synthèse orphelins d'un run précédent (fuite /tmp).
    try:
        import glob
        for path in glob.glob("/tmp/pidog_tts_*.wav"):
            try:
                os.remove(path)
            except OSError:
                pass
    except Exception:
        pass
    try:
        my_pid = os.getpid()
        # Nom réel du script (l'ancien « pidog_stream.py » n'existe plus).
        result = subprocess.run(["pgrep", "-f", "agent_stream.py"],
                              capture_output=True, text=True)
        for line in result.stdout.strip().split("\n"):
            if line.strip() and int(line.strip()) != my_pid:
                try:
                    subprocess.run(["kill", "-SIGTERM", line.strip()],
                                  capture_output=True, timeout=2)
                except Exception:
                    pass
    except Exception:
        pass
    time.sleep(1.0)

fix_gpio_busy()

# ------------------------------------------------------------------ config --
GROQ_KEY = os.getenv("GROQ_KEY", "")
# Voix = latence avant tout : qwen3.8-27b répond en ~0,4 s sur Groq.
# Le CLI, lui, utilise LLM_MODEL_CLI (gpt-oss-120b) pour la profondeur.
LLM_MODEL = (os.getenv("LLM_MODEL_VOICE") or os.getenv("LLM_MODEL")
             or "qwen/qwen3.8-27b")
CITY = os.getenv("PIDOG_CITY", "Paris")

# Outils accessibles à la VOIX : lecture seule uniquement (jamais shell,
# write_file ni service_ctl — une erreur de transcription ne doit pas pouvoir
# arrêter un service). Un seul aller-retour suffit pour répondre à l'oral.
VOICE_TOOL_NAMES = {name.strip() for name in os.getenv(
    "PIDOG_VOICE_TOOLS",
    "robot_state,memory_search,sys_info,sys_services,weather,self_info,"
    "robot_vision,robot_faces",
).split(",") if name.strip()}
VOICE_TOOLS = [t for t in tools.TOOLS
               if t["function"]["name"] in VOICE_TOOL_NAMES]
VOICE_MAX_TOOL_ROUNDS = int(os.getenv("PIDOG_VOICE_TOOL_ROUNDS", "2"))
VOICE_TOOL_RESULT_CHARS = int(os.getenv("PIDOG_VOICE_TOOL_CHARS", "700"))
VOICE_STREAM_MAX_SEC = float(os.getenv("PIDOG_VOICE_STREAM_SEC", "25"))
VOICE_HISTORY_CHARS = int(os.getenv("PIDOG_VOICE_HISTORY_CHARS", "3000"))

PIPER_BIN = os.getenv("PIPER_BIN", "/home/utilisateur/.local/bin/piper")
VOICE = os.getenv("VOICE", os.path.join(BASE, "fr_FR-glados-medium.onnx"))
VOICE_JSON = VOICE + ".json"
if not os.path.exists(VOICE_JSON):
    VOICE_JSON = ""  # piper accepte de tourner sans .json de voix

# Modèle Vosk light (~66 Mo décompressé) : le plus rapide sur Pi4.
VOSK_MODEL_DIR = os.getenv(
    "VOSK_MODEL_DIR", os.path.join(BASE, "vosk-model-small-fr-0.22"))

# Audio JBL (HFP : la Flip 4 est à la fois sortie et entrée).
# PipeWire expose bluez_output.<MAC>.N / bluez_input.<MAC>.N ; PulseAudio
# classique expose bluez_sink.<MAC>.handsfree_head_unit. Les vrais noms sont
# résolus au démarrage par refresh_bt_names() : ne pas les coder en dur.
JBL_ADDR = os.getenv("PIDOG_FLIP_ADDR", "00:11:22:33:44:55").replace(":", "_")
JBL_SINK = f"bluez_sink.{JBL_ADDR}.handsfree_head_unit"
JBL_SOURCE = f"bluez_source.{JBL_ADDR}.handsfree_head_unit"
JBL_PROFILES = ("headset-head-unit", "handsfree_head_unit",
                "headset-head-unit-cvsd", "headset_head_unit")

RATE = 8000  # JBL HFP (micro + sortie) en 8 kHz mono
CHUNK_BYTES = 2000          # 250 ms en s16le mono — plus réactif pour Vosk endpointing
WAKE_GRAMMAR = json.dumps(
    ["pi dog", "pi dogue", "pidog", "pi dogue"])

WAKE_RESET_SEC = 8.0        # reset périodique du recognizer de veille
LISTEN_TIMEOUT_SEC = 8.0    # max pour formuler une commande après réveil
CONVERSATION_TIMEOUT_SEC = 12.0  # temps pour enchaîner sans redire « PiDog »
CONVERSATION_SETTLE_SEC = 0.45   # laisse retomber l'écho du HP avant d'écouter
# Réponse au wake word (« Oui ? », « Je t'écoute. ») avant d'écouter la
# commande. Phrases pré-synthétisées au démarrage : réponse instantanée.
WAKE_ACK = os.getenv("PIDOG_WAKE_ACK", "1").strip().lower() not in (
    "0", "false", "no", "off")
WAKE_ACK_PHRASES = tuple(
    p.strip() for p in os.getenv(
        "PIDOG_WAKE_ACK_PHRASES",
        "Oui ?|Je t'écoute."
        # Clins d'œil Warcraft / WoW (le péon).
        "|Encore du travail ?|Quelque chose à faire ?|Prêt à travailler."
        "|Zog zog ?|Quoi encore ?"
        # Le prêtre d'Age of Empires.
        "|Wololo ?").split("|") if p.strip())
WAKE_ACK_MAX_SEC = 6.0      # garde-fou si le TTS ne répond pas
# Clap quand il est éveillé : le daemon tourne la tête vers le son et publie
# l'événement ; si la caméra reconnaît la personne, il la salue par son
# prénom (avec son caractère), puis écoute directement, comme après « PiDog ».
FACE_GREET = os.getenv("PIDOG_FACE_GREET", "1").strip().lower() not in (
    "0", "false", "no", "off")
FACE_EVENT_FILE = os.getenv("PIDOG_EAR_EVENT_FILE", "/tmp/pidog-ear-event.json")
FACE_GREET_COOLDOWN = float(os.getenv("PIDOG_FACE_GREET_COOLDOWN", "20"))
FACE_SHOT_DELAY = 1.0       # la tête finit de tourner avant la photo
FACE_GREET_PHRASES = tuple(
    p.strip() for p in os.getenv(
        "PIDOG_FACE_GREET_PHRASES",
        "Oui, {name} ?"
        "|Que puis-je pour toi, {name} ?"
        "|Ah, {name}. Je t'écoute."
        "|{name}. Tu m'as sonné ?"
        "|Applaudir pour appeler son chien, {name}. Audacieux. Je t'écoute."
        "|Tiens, {name}. Que me vaut l'honneur ?"
        "|Présent, {name}. Enfin, techniquement, toujours présent."
        "|Je suis tout ouïe, {name}. Enfin, tout micro."
        # Clins d'œil Warcraft / WoW (le péon, le paysan).
        "|Encore du travail, {name} ?"
        "|Quelque chose à faire, {name} ?"
        "|Prêt à travailler, {name}."
        "|Zog zog. Je t'écoute, {name}."
        "|Travail, travail. Oui, {name} ?"
        "|Quoi encore, {name} ?"
        "|À tes ordres, mon seigneur {name}."
        # Le prêtre d'Age of Empires.
        "|Wololo. Te voilà converti, {name}."
        "|Wololo, {name}. Tu es des nôtres, maintenant."
    ).split("|") if p.strip())
MAX_TTS_SENTENCES = 6       # garde-fou anti-réponse interminable
WATCHDOG_SEC = 30

# Vosk endpointing : silence requis pour valider une phrase (ms)
SILENCE_MS = 600            # silence requis avant de valider (ms)
SILENCE_BYTES = int(SILENCE_MS / 1000 * RATE * 2)  # 960 bytes en s16le mono
SILENCE_RMS_THRESHOLD = 400  # seuil RMS en dessous duquel on considère le son comme du silence

# Mots qui closent la discussion : on répond puis on rend la parole à la veille.
# Regex avec frontières de mots : « termine » tout seul est trop fréquent
# (« je termine mon café » fermait la conversation).
_CLOSING_RE = re.compile(
    r"\b(au revoir|aurevoir|à plus|a plus|bonne nuit|bonne journée|bye|ciao|"
    r"c'est tout|c est tout|on arrête|on arrete|terminé)\b", re.I)


def _is_closing(text: str) -> bool:
    return bool(_CLOSING_RE.search(text or ""))


class GracefulStop(Exception):
    """Arrêt volontaire du pipeline (micro BT absent, pas une erreur)."""

try:
    from pidog_prompt import voice_prompt
    SYSTEM_PROMPT = voice_prompt()
except Exception as _prompt_error:  # secours si l'extension n'est pas sur le path
    print(f"Prompt partagé indisponible ({_prompt_error}) — prompt minimal.", flush=True)
    SYSTEM_PROMPT = (
        "Tu es PiDog, un petit chien robot amical. Réponds en français, "
        "1 à 2 phrases courtes. Pour agir, écris un bloc <<<CODE>>> avec "
        "dog.action(...). Ne prononce jamais le contenu du bloc."
    )

# ----------------------------------------------------------------- globals --
# Références fortes aux tâches de fond : sinon le GC d'asyncio peut les
# collecter avant qu'elles n'aient tourné (create_task seul ne suffit pas).
BG_TASKS: "set[asyncio.Task]" = set()


def spawn(coro) -> asyncio.Task:
    t = asyncio.get_running_loop().create_task(coro)
    BG_TASKS.add(t)
    t.add_done_callback(BG_TASKS.discard)
    return t


SPEAKING = False            # True pendant la playback (micro ignoré, anti-écho)
pending_audio = 0           # phrases déjà synthétisées/en file pour le speaker

# Humeur courante : pilote la prosodie TTS, la LED au repos et le contexte LLM.
CURRENT_EMOTION = "NEUTRE"
EMOTION_STYLE = {
    # émotion : (length_scale Piper, couleur LED, luminosité repos)
    "JOIE":     (0.94, "green",   0.35),
    "EXCITE":   (0.90, "yellow",  0.45),
    "TRISTE":   (1.14, "blue",    0.25),
    "COLERE":   (0.92, "red",     0.40),
    "SURPRISE": (0.96, "white",   0.40),
    "CURIEUX":  (1.02, "cyan",    0.35),
    "FATIGUE":  (1.18, "blue",    0.18),
    "CALME":    (1.06, "green",   0.20),
    "NEUTRE":     (0.90, "black",   0.0),
}

tts_queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=20)
audio_queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=20)
history = deque(maxlen=16)                              # contexte de discussion


def _trim_history() -> None:
    """Borne l'historique en caractères, pas seulement en nombre de messages.

    Seize messages suffisent à dépasser 3 000 caractères (~800 tokens) et à
    peser sur chaque tour : on jette les plus anciens au-delà du budget.
    """
    total = sum(len(str(m.get("content") or "")) for m in history)
    while len(history) > 2 and total > VOICE_HISTORY_CHARS:
        dropped = history.popleft()
        total -= len(str(dropped.get("content") or ""))


def _voice_tool(name: str, arguments) -> dict:
    """Exécute un outil autorisé à l'oral (lecture seule) et renvoie un dict."""
    if name not in VOICE_TOOL_NAMES:
        return {"ok": False,
                "error": f"outil non autorisé à l'oral : {name}"}
    try:
        return tools.execute_tool(name, arguments)
    except Exception as exc:                     # jamais d'exception jusqu'au TTS
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

last_activity = time.time()

PIPELINE: "Optional[MicPipeline]" = None                # pour rouvrir le micro

# ------------------------------------------------------- PiDog (lazy + safe) --
d = None  # lazy : initialisé au premier usage via get_pidog()

def _lazy_d():
    global d
    if d is None:
        try:
            from pidog import get_pidog, is_ready
            if not is_ready():
                print("PiDog absent — mode voix seul.", flush=True)
                return None
            d = get_pidog()
            print("PiDog connecté via service partagé (RPC).", flush=True)
        except Exception as exc:
            d = None
            print(f"PiDog absent — mode voix seul ({exc}).", flush=True)
    return d


def led(color: str, brightness: int = 1):
    dog = _lazy_d()
    if dog is None:
        return
    try:
        dog.rgb_strip.set_mode(style="listen", color=color, brightness=brightness)
    except Exception:
        pass


def ears(enabled: bool):
    """Suspend/relance le suivi des sons par le daemon (non bloquant si absent)."""
    dog = _lazy_d()
    if dog is None:
        return
    try:
        dog.ears(enabled)
    except Exception:
        pass


def dog_action(action: str):
    """Blocant (I2C) : toujours appeler via asyncio.to_thread()."""
    dog = _lazy_d()
    if dog is None:
        return
    try:
        dog.do_action(action)
    except Exception as e:
        print(f"dog_action({action}): {e}", flush=True)


def dog_head(yaw: float = 0, pitch: float = 0):
    dog = _lazy_d()
    if dog is None:
        return
    try:
        # head_move attend [yaw, roll, pitch] : le pitch était passé en 2e
        # position (roll), d'où une tête qui penchait au lieu de monter.
        # Vitesse basse : la tête vibre au-delà (~overshoot servo connu).
        dog.head_move([[yaw, 0, pitch]], immediately=True, speed=30)
    except Exception:
        pass


def dog_sound(name: str = "r2d2_confused_2"):
    dog = _lazy_d()
    if dog is None:
        return
    try:
        dog.music.sound_play(name)
    except Exception:
        pass


# ---------------------------------------------------------- émotions / corps --
# Groq écrit des balises [JOIE], [TRISTE]… dans le flux. On les retire du texte
# (jamais prononcées) et on les traduit ici en mouvements du PiDog.
EMOTION_TAGS = (
    "JOIE", "TRISTE", "COLERE", "SURPRISE", "CURIEUX",
    "EXCITE", "FATIGUE", "CALME", "NEUTRE",
)

# Variantes / accents / anglais que le LLM peut produire malgré la consigne.
EMOTION_ALIASES = {
    "JOIE": "JOIE", "JOY": "JOIE", "HAPPY": "JOIE", "CONTENT": "JOIE",
    "TRISTE": "TRISTE", "TRISTESSE": "TRISTE", "SAD": "TRISTE",
    "COLERE": "COLERE", "COLÈRE": "COLERE", "ANGRY": "COLERE",
    "SURPRISE": "SURPRISE", "SURPRIS": "SURPRISE", "SURPRISED": "SURPRISE",
    "CURIEUX": "CURIEUX", "CURIEUSE": "CURIEUX", "CURIOUS": "CURIEUX",
    "EXCITE": "EXCITE", "EXCITÉ": "EXCITE", "EXCITED": "EXCITE",
    "FATIGUE": "FATIGUE", "FATIGUÉ": "FATIGUE", "TIRED": "FATIGUE",
    "CALME": "CALME", "CALM": "CALME",
    "NEUTRE": "NEUTRE", "NEUTRAL": "NEUTRE",
}

# Balise complète : [JOIE], [ joie ], [SURPRISE]…
EMOTION_TAG_RE = re.compile(r"\[\s*([^\]]{1,30}?)\s*\]")
# Balise encore incomplète en fin de flux : on la garde en attente (elle ne
# doit surtout pas partir au TTS).
OPEN_TAG_RE = re.compile(r"\[[^\[\]]{0,30}$")

emotion_lock = asyncio.Lock()   # une animation à la fois (I2C non réentrant)


def _norm_emotion(raw: str) -> Optional[str]:
    key = raw.strip().upper().replace("-", " ")
    key = re.sub(r"\s+", " ", key)
    return EMOTION_ALIASES.get(key)


def split_emotion_tags(buf: str):
    """Retire les balises du texte parlé et retourne les émotions trouvées.

    Retourne (texte_nettoyé, [émotions], queue_de_balise_incomplète).
    """
    tail = ""
    m = OPEN_TAG_RE.search(buf)
    if m:
        tail = buf[m.start():]
        buf = buf[:m.start()]

    emotions: list[str] = []

    def _sub(mo):
        name = _norm_emotion(mo.group(1))
        if name:
            emotions.append(name)
        # On retire TOUTE balise entre crochets : le TTS ne doit jamais lire
        # « crochet JOIE crochet », même si le modèle invente un nom.
        return ""

    return EMOTION_TAG_RE.sub(_sub, buf), emotions, tail


def _emotion_moves(name: str):
    """Séquence de mouvements (bloquant : appelé dans un thread).

    Tête, queue, LED et son uniquement : une émotion ne change JAMAIS la
    posture (assis/debout/couché) — seul un ordre explicite le fait.
    """
    dog = _lazy_d()
    if dog is None:
        return

    def head(yaw=0, roll=0, pitch=0, speed=35, immediately=True):
        dog.head_move([[yaw, roll, pitch]], immediately=immediately, speed=speed)

    def tail(angle, speed=45):
        dog.tail_move([[angle]], immediately=True, speed=speed)

    def wag(times=3, amplitude=35, delay=0.16):
        for i in range(times):
            tail(amplitude)
            time.sleep(delay)
            tail(-amplitude)
            time.sleep(delay)
        tail(0, speed=30)

    def sound(n):
        try:
            dog.music.sound_play(n)
        except Exception:
            pass

    try:
        if name == "JOIE":
            led("green")
            head(pitch=18, speed=45)
            wag(3, 38)
            sound("r2d2_happy_1")
        elif name == "EXCITE":
            led("yellow")
            head(yaw=15, pitch=22, speed=60)
            wag(5, 45, 0.11)
            head(yaw=-15, pitch=22, speed=60)
            sound("r2d2_beep_2")
        elif name == "TRISTE":
            led("blue")
            head(pitch=-25, speed=18)
            tail(-25, speed=18)
            time.sleep(0.4)
            sound("r2d2_sad_1")
        elif name == "COLERE":
            led("red")
            head(pitch=-20, speed=50)
            tail(-35, speed=60)
            sound("growl_1")
        elif name == "SURPRISE":
            led("white")
            head(pitch=28, speed=70)
            tail(30, speed=70)
            sound("r2d2_panic_1")
            time.sleep(0.45)
            head(pitch=10, speed=40)
        elif name == "CURIEUX":
            led("cyan")
            head(roll=22, pitch=12, speed=30)
            time.sleep(0.35)
            head(roll=-18, pitch=12, speed=30)
            sound("r2d2_question_1")
        elif name == "FATIGUE":
            led("blue", 0.4)
            head(pitch=-20, speed=12)
            tail(-20, speed=12)
            time.sleep(0.3)
            sound("pant")
        elif name == "CALME":
            led("green", 0.5)
            head(pitch=0, speed=15)
            tail(-10, speed=15)
        else:  # NEUTRE
            led("black", 0)
            head(pitch=0, speed=20)
            tail(0, speed=20)
    except Exception as e:
        print(f"Émotion {name}: {e}", flush=True)


async def apply_emotion(name: str):
    """Applique une émotion sans jamais bloquer la boucle asyncio."""
    async with emotion_lock:
        await asyncio.to_thread(_emotion_moves, name)


def queue_emotion(name: str):
    """Appelé depuis le thread Groq via call_soon_threadsafe."""
    trigger_emotion(name)


# Réflexe local : on réagit à l'émotion de l'utilisateur AVANT la réponse Groq
# (masque la latence réseau). Le tag du LLM confirmera ensuite l'humeur.
USER_EMOTION_HINTS = (
    ("TRISTE", ("triste", "tristesse", "déprimé", "deprime", "malheureux",
                "pleure", "chagrin", "morose")),
    ("JOIE", ("content", "contente", "heureux", "heureuse", "joie", "génial",
              "genial", "super", "bravo", "diplôme", "diplome", "réussi")),
    ("COLERE", ("colère", "colere", "énervé", "enervé", "furieux", "marre",
                "ras-le-bol")),
    ("FATIGUE", ("fatigué", "fatigue", "épuisé", "epuise", "dors", "sommeil")),
    ("EXCITE", ("excité", "excite", "impatient", "vite", "incroyable")),
    ("SURPRISE", ("surpris", "surprise", "incroyable", "oh là")),
    ("CURIEUX", ("curieux", "curieuse", "pourquoi", "comment ça marche")),
)

last_emotion_at = 0.0


def detect_user_emotion(text: str) -> Optional[str]:
    t = text.lower()
    for emo, words in USER_EMOTION_HINTS:
        if any(w in t for w in words):
            return emo
    return None


def trigger_emotion(name: str):
    """Met à jour l'humeur et lance l'animation (dédupliquée sur 4 s)."""
    global CURRENT_EMOTION, last_emotion_at
    now = time.time()
    if name == CURRENT_EMOTION and now - last_emotion_at < 4.0:
        print(f"  [HUMEUR] {name} (déjà en cours)", flush=True)
        return
    CURRENT_EMOTION = name
    last_emotion_at = now
    print(f"  [HUMEUR] {name}", flush=True)
    spawn(apply_emotion(name))


def mood_led():
    """LED discrète qui rappelle l'humeur quand le chien ne parle pas."""
    _, color, brightness = EMOTION_STYLE.get(CURRENT_EMOTION,
                                             EMOTION_STYLE["NEUTRE"])
    led(color, brightness)


def speak_led():
    """LED pendant la parole : couleur de l'humeur, un peu plus vive."""
    _, color, _ = EMOTION_STYLE.get(CURRENT_EMOTION, EMOTION_STYLE["NEUTRE"])
    led(color if color != "black" else "blue", 0.8)


# ------------------------------------------------------------ audio route --
def hard_reset_audio():
    """Tuer tout le monde (parec/aplay/mpv/piper) + forcer JBL + couper le sink intégré cassé."""
    for proc in ("parec", "aplay", "paplay", "mpv", "piper"):
        subprocess.run(["killall", "-SIGTERM", proc], capture_output=True)
    time.sleep(0.3)
    try:
        subprocess.run(["pactl", "set-default-sink", JBL_SINK], capture_output=True, timeout=3)
        # Réveiller la source HFP (SUSPENDED au démarrage après reconnect BT)
        try:
            subprocess.run(["pactl", "set-source-state", JBL_SOURCE, "RUNNING"],
                           capture_output=True, timeout=3)
        except Exception:
            pass
        subprocess.run(["pactl", "set-default-source", JBL_SOURCE], capture_output=True, timeout=3)
        cards = subprocess.run(["pactl", "list", "short", "sinks"],
                               capture_output=True, text=True, timeout=3).stdout
        for line in cards.splitlines():
            if "analog-output" in line or "hdmi-output" in line or "jack-output" in line:
                sink = line.split()[0]
                subprocess.run(["pactl", "set-sink-mute", sink, "1"],
                               capture_output=True, timeout=2)
    except Exception as e:
        print("Audio reset:", e, flush=True)
    time.sleep(0.5)


def _pactl_nodes(kind: str, prefixes: tuple[str, ...]) -> list[str]:
    """Nœuds PulseAudio/PipeWire de la Flip 4 (sinks ou sources)."""
    try:
        out = subprocess.run(["pactl", "list", "short", kind],
                             capture_output=True, text=True,
                             timeout=3).stdout
    except Exception:
        return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[1]
        for prefix in prefixes:
            if name.startswith(f"{prefix}.{JBL_ADDR}"):
                found.append(name)
                break
    # Un nœud HFP explicite est prioritaire s'il y en a plusieurs.
    found.sort(key=lambda n: 0 if ("handsfree" in n or "headset" in n) else 1)
    return found


def refresh_bt_names() -> bool:
    """Résout les vrais noms du sink/source de la Flip 4.

    PipeWire : bluez_output.<MAC>.N / bluez_input.<MAC>.N
    PulseAudio : bluez_sink.<MAC>.handsfree_head_unit / bluez_source.*
    Met à jour JBL_SINK / JBL_SOURCE (globaux) et dit si le sink existe.
    """
    global JBL_SINK, JBL_SOURCE
    sinks = _pactl_nodes("sinks", ("bluez_output", "bluez_sink"))
    sources = _pactl_nodes("sources", ("bluez_input", "bluez_source"))
    if sinks:
        JBL_SINK = sinks[0]
    if sources:
        JBL_SOURCE = sources[0]
    return bool(sinks)


def _set_card_profile(card: str, profiles: tuple[str, ...]) -> bool:
    for profile in profiles:
        try:
            res = subprocess.run(["pactl", "set-card-profile", card, profile],
                                 capture_output=True, timeout=4)
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False


def ensure_bt_profiles() -> None:
    """Profils BT imposés : Flip 4 → HFP (mic), toute autre carte BT → A2DP.

    Idempotent : appelé au démarrage puis à chaque retry de la source, car
    le gestionnaire audio peut rebasculer la carte en A2DP à la reconnexion.
    """
    try:
        out = subprocess.run(["pactl", "list", "short", "cards"],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return
    jbl = f"bluez_card.{JBL_ADDR}"
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[1].startswith("bluez_card."):
            continue
        if parts[1] == jbl:
            _set_card_profile(parts[1], JBL_PROFILES)
        else:
            _set_card_profile(parts[1], ("a2dp-sink", "a2dp_sink"))


def setup_audio_route() -> str:
    """Force la Flip 4 en HFP (mic + haut-parleur). Retourne la source retenue."""
    # Attendre que la carte BT apparaisse (reconnect après reboot)
    for _ in range(30):
        try:
            cards = subprocess.run(["pactl", "list", "short", "cards"],
                                   capture_output=True, text=True, timeout=5).stdout
            if f"bluez_card.{JBL_ADDR}" in cards:
                break
        except Exception:
            pass
        time.sleep(1)
    try:
        # Applique le profil même si la carte semble absente temporairement
        # (Flip 4 → HFP, le reste → A2DP).
        ensure_bt_profiles()
        time.sleep(1.5)
        refresh_bt_names()
        subprocess.run(["pactl", "set-default-sink", JBL_SINK],
                       capture_output=True)
        subprocess.run(["pactl", "set-default-source", JBL_SOURCE],
                       capture_output=True)
        # Vérifie après coup que la source existe vraiment.
        sources = subprocess.run(["pactl", "list", "short", "sources"],
                                 capture_output=True, text=True,
                                 timeout=5).stdout
        if JBL_SOURCE in sources:
            print("Audio : Flip 4 en HFP (mic + sortie).", flush=True)
            return JBL_SOURCE
        print(f"Flip 4 absente ou source introuvable ({JBL_SOURCE}) "
              "→ source par défaut.", flush=True)
    except Exception as e:
        print("Audio routing:", e, flush=True)
    refresh_bt_names()
    try:
        return subprocess.run(["pactl", "get-default-source"],
                              capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except Exception:
        return ""


async def wait_for_source(source: str, timeout: float = 30.0) -> bool:
    """Attend que la source PulseAudio existe et soit RUNNING."""
    if not source:
        return False
    for _ in range(int(timeout / 1)):
        try:
            result = subprocess.run(
                ["pactl", "list", "short", "sources"],
                capture_output=True, text=True, timeout=2)
            if source in result.stdout:
                return True
        except Exception:
            pass
        await asyncio.sleep(1)
    return False


def start_parec(source: str) -> asyncio.subprocess.Process:
    """parec en sous-process asynchrone : 16 kHz mono s16le sur stdout."""
    return subprocess.Popen(
        ["parec", f"--device={source}", "--format=s16le",
         f"--rate={RATE}", "--channels=1", "--raw"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


# ------------------------------------------------------------------- TTS ---
def piper_synth(text: str, out_path: str, length_scale: float = 0.85):
    """Synthèse d'UNE phrase via le binaire Piper (bloquant → to_thread).

    `length_scale` module le débit : < 1 plus rapide/énergique, > 1 plus lent.
    --noise-scale / --noise-w réduisent la charge de calcul du générateur.
    """
    cmd = [PIPER_BIN, "--model", VOICE,
           "--length_scale", f"{length_scale:.3f}",
           "--noise-scale", "0.333",
           "--noise-w-scale", "0.333",
           "--sentence-silence", "0.2"]
    if VOICE_JSON:
        cmd += ["--config", VOICE_JSON]
    cmd += ["--output_file", out_path]
    p = subprocess.run(cmd, input=text, text=True,
                       capture_output=True, timeout=30)
    if p.returncode != 0:
        err = p.stderr or ""
        if isinstance(err, bytes):
            err = err.decode("utf-8", errors="ignore")
        print(f"Piper rc={p.returncode}: {err[-200:]}", flush=True)


def aplay_file(path: str):
    # Par PipeWire (paplay) : `aplay` prenait la carte HDMI en direct (~/.asoundrc)
    # et échouait quand Kodi jouait. Tampon 500 ms : pas de coupures en BT HFP.
    subprocess.run(["paplay", VOLUME_ARG, "--latency-msec=500", path],
                   capture_output=True, timeout=30)


async def tts_worker():
    """Phrase -> wav (Piper dans un thread) -> audio_queue.
    La synthèse de la phrase N+1 chevauche la lecture de la N."""
    global pending_audio
    n = 0
    while True:
        text = await tts_queue.get()
        pending_audio += 1              # dès réception : anti-trou d'écho
        n += 1
        out = f"/tmp/pidog_tts_{os.getpid()}_{n}.wav"
        try:
            length_scale = EMOTION_STYLE.get(
                CURRENT_EMOTION, EMOTION_STYLE["NEUTRE"])[0]
            await asyncio.to_thread(piper_synth, text, out, length_scale)
            if os.path.exists(out):
                await audio_queue.put(out)
            else:
                pending_audio -= 1
        except Exception as e:
            print("TTS:", e, flush=True)
            pending_audio -= 1


async def playback_worker():
    """wav -> aplay ; gère SPEAKING (anti-écho) et la couleur de la LED."""
    global SPEAKING, pending_audio
    while True:
        path = await audio_queue.get()
        if not SPEAKING:
            ears(False)  # sa propre voix ne doit pas lui faire tourner la tête
        SPEAKING = True
        speak_led()
        try:
            await asyncio.to_thread(aplay_file, path)
        except Exception as e:
            print("aplay:", e, flush=True)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
            pending_audio -= 1
            # reste-t-il du son ? sinon on rouvre le micro
            SPEAKING = pending_audio > 0 or not tts_queue.empty()
            if not SPEAKING:
                mood_led()
                ears(True)


_ACK_WAVS: dict = {}

# --- Répliques audio (vraies voix, ex. le péon orc de Warcraft) -------------
# Un fichier de sounds/clips/ remplace les premiers mots d'une réponse au
# wake word ou d'un salut : « zog-zog.mp3 » -> « Zog zog. Je t'écoute,
# Camille. » = la réplique, puis Piper dit « Je t'écoute, Camille. ».
# Les fichiers sont fournis par l'utilisateur (jamais committés).
CLIPS_DIR = os.getenv("PIDOG_CLIPS_DIR", os.path.join(_REPO_ROOT, "sounds", "clips"))
CLIP_EXTS = (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".opus")
_CLIPS: dict = {}           # slug -> wav préparé (mono, volume harmonisé)


def _slug(text: str) -> str:
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def prepare_clips():
    """Convertit les répliques en wav au volume de Piper (bloquant)."""
    try:
        names = sorted(os.listdir(CLIPS_DIR))
    except OSError:
        return
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in CLIP_EXTS:
            continue
        slug = _slug(stem)
        out = f"/tmp/pidog_clip_{os.getpid()}_{slug}.wav"
        try:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i",
                 os.path.join(CLIPS_DIR, name), "-ac", "1", "-ar", "22050",
                 "-af", "loudnorm=I=-18:TP=-2", out],
                capture_output=True, text=True, timeout=30)
            if proc.returncode == 0 and os.path.exists(out):
                _CLIPS[slug] = out
            else:
                print(f"Réplique {name} : {proc.stderr.strip()[-200:]}", flush=True)
        except Exception as e:
            print(f"Réplique {name} : {e}", flush=True)
    if _CLIPS:
        print(f"Répliques audio prêtes : {sorted(_CLIPS)}", flush=True)


def split_clip(text: str):
    """(wav de la réplique | None, reste à dire avec Piper)."""
    if not _CLIPS:
        return None, text
    m = re.match(r"\s*([^,.?!…]+)[,.?!…]*\s*(.*)$", text, re.S)
    if not m:
        return None, text
    clip = _CLIPS.get(_slug(m.group(1)))
    if not clip:
        return None, text
    return clip, m.group(2).strip()


def _queue_wav_copy(src: str) -> None:
    """Met une copie en file (playback_worker supprime le fichier lu)."""
    global pending_audio
    dst = f"/tmp/pidog_tts_{os.getpid()}_q_{time.time_ns()}.wav"
    shutil.copyfile(src, dst)
    pending_audio += 1
    audio_queue.put_nowait(dst)


def queue_phrase(text: str, cache: Optional[dict] = None) -> None:
    """Réplique audio éventuelle, puis le reste avec Piper (pré-synthétisé
    si ``cache`` le contient), dans l'ordre et sans attendre."""
    clip, rest = split_clip(text)
    if clip:
        _queue_wav_copy(clip)
    if rest and re.search(r"\w", rest):
        cached = (cache or {}).get(rest)
        if cached and os.path.exists(cached):
            _queue_wav_copy(cached)
        else:
            tts_queue.put_nowait(rest)


def prepare_wake_ack():
    """Pré-synthétise les réponses au wake word (bloquant → to_thread)."""
    if not WAKE_ACK:
        return
    for i, text in enumerate(WAKE_ACK_PHRASES):
        clip, rest = split_clip(text)
        spoken = rest if clip else text      # la réplique remplace le début
        if not spoken or not re.search(r"\w", spoken):
            continue
        out = f"/tmp/pidog_ack_{os.getpid()}_{i}.wav"
        try:
            piper_synth(spoken, out, 0.9)
            if os.path.exists(out):
                _ACK_WAVS[spoken] = out
        except Exception as e:
            print(f"Ack « {spoken} » : {e}", flush=True)
    print(f"Réponses au wake word prêtes : {list(WAKE_ACK_PHRASES)}", flush=True)


def queue_wake_ack() -> bool:
    """Met « Oui ? » / « Je t'écoute. » en file, sans attendre (non bloquant).

    Retourne False si rien n'a pu être mis en file.
    """
    if not WAKE_ACK_PHRASES:
        return False
    text = random.choice(WAKE_ACK_PHRASES)
    try:
        queue_phrase(text, _ACK_WAVS)
        print(f"  [TTS] {text}", flush=True)
        return True
    except Exception as e:
        print(f"Ack : {e}", flush=True)
        return False


_face_last_phrase = None


def warm_faces() -> None:
    """Charge les modèles visage au démarrage (sinon ≈ 3,5 s au 1er clap)."""
    if not FACE_GREET:
        return
    try:
        import faces
        faces._ensure_detector()
        faces._ensure_recognizer()
        print(f"Reconnaissance faciale prête ({len(faces.persons())} personne(s))",
              flush=True)
    except Exception as e:
        print(f"Reconnaissance faciale indisponible : {e}", flush=True)


def identify_face() -> Optional[str]:
    """Photo + reconnaissance locale. Prénom connu le plus proche, ou None."""
    try:
        import faces
        result = faces.who(require_robot=False)
    except Exception as e:
        print(f"  [VISAGE] {e}", flush=True)
        return None
    if not result.get("ok"):
        print(f"  [VISAGE] {result.get('error', 'échec')}", flush=True)
        return None
    known = [f for f in result.get("faces", []) if f.get("known") and f.get("name")]
    if not known:
        print(f"  [VISAGE] {result.get('count', 0)} visage(s), personne de connu",
              flush=True)
        return None
    # Le plus grand visage = le plus proche du chien.
    best = max(known, key=lambda f: (f.get("box") or [0, 0, 0, 0])[2]
               * (f.get("box") or [0, 0, 0, 0])[3])
    name = str(best["name"]).strip()
    print(f"  [VISAGE] {name} reconnu (score {best.get('score')})", flush=True)
    return name[:1].upper() + name[1:]


def face_greet_phrase(name: str) -> str:
    global _face_last_phrase
    choices = [p for p in FACE_GREET_PHRASES if p != _face_last_phrase] \
        or list(FACE_GREET_PHRASES) or ["Oui, {name} ?"]
    _face_last_phrase = random.choice(choices)
    return _face_last_phrase.replace("{name}", name)


def audio_idle() -> bool:
    return (not SPEAKING and pending_audio == 0
            and tts_queue.empty() and audio_queue.empty())


async def say(text: str):
    """Convenience : une seule phrase dans le TTS."""
    await tts_queue.put(text)
    print(f"  [TTS] {text}", flush=True)


# -------------------------------------------------------------------- LLM --
WEATHER_FR = {
    0: "ciel dégagé", 1: "peu nuageux", 2: "partiellement nuageux",
    3: "nuageux", 45: "brouillard", 48: "brouillard givrant",
    51: "bruine légère", 53: "bruine", 55: "bruine dense",
    61: "pluie faible", 63: "pluie", 65: "pluie forte",
    71: "neige faible", 73: "neige", 75: "neige forte",
    80: "averses faibles", 81: "averses", 82: "averses fortes",
    95: "orage", 96: "orage avec grêle", 99: "orage violent",
}


async def weather_reply(text: str) -> str:
    """Météo open-meteo (ville détectée dans la phrase, sinon Paris)."""
    # Ville = ce qui suit « à » (ou « a », « d' ») — PAS « de » : le STT
    # produit souvent des phrases tordues où « de X » donnait des villes farfelues.
    m = re.search(
        r"(?:météo|meteo|temps|weather).{0,25}?(?:\bà\b|\ba\b|d')\s+"
        r"([A-Za-zÀ-ÿ'\- ]{2,30})", text, re.I)
    city = (m.group(1).strip().rstrip(".!?") if m else CITY)

    def fetch():
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "fr"},
            timeout=6).json()
        r0 = geo["results"][0]
        w = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": r0["latitude"], "longitude": r0["longitude"],
                    "current": "temperature_2m,weather_code,wind_speed_10m"},
            timeout=6).json()["current"]
        return r0["name"], w

    try:
        name, w = await asyncio.to_thread(fetch)
        t = round(w["temperature_2m"])
        desc = WEATHER_FR.get(w.get("weather_code"), "temps variable")
        return f"Il fait {t}°C à {name}, {desc}."
    except Exception as e:
        print("Météo:", e, flush=True)
        return "La météo n'est pas disponible pour l'instant."


async def llm_stream_reply(user_text: str, action_intent: bool = False):
    """Streaming LLM : chaque phrase part immédiatement dans le TTS.

    La chaîne Groq → Gemini → ALLaM → OpenRouter de ``llm_providers`` s'applique
    ici aussi : si Groq sature son TPM, la voix ne meurt pas, elle bascule.
    """
    global last_activity
    if not any(t.available() for t in llm.chain(LLM_MODEL, task="voice")):
        await say("Je n'ai pas de clé LLM configurée.")
        return
    loop = asyncio.get_running_loop()
    import datetime
    now = datetime.datetime.now()
    today = now.date().isoformat()
    tomorrow = (now.date() + datetime.timedelta(days=1)).isoformat()
    # Retrieval ciblé (FTS5 + récence) au lieu de dumper les 40 dernières
    # lignes : moins de tokens par tour, et le bon souvenir au bon moment.
    mem_text = memory.memory_context(user_text, k=5, max_chars=700)
    history.append({"role": "user", "content": user_text})
    _trim_history()
    env_summary = env_vision.env_summary()
    env_text = "; ".join(f"{k}:{v}" for k, v in env_summary.items())
    mood_hint = (
        f"[CONTEXTE] {now.strftime('%Y-%m-%d %H:%M')} — aujourd'hui {today}, "
        f"demain {tomorrow}. Dernière humeur : {CURRENT_EMOTION}.\n"
        f"[MÉMOIRE PERTINENTE]\n{mem_text}\n"
        f"[ENVIRONNEMENT] {env_text}\n"
    )
    if action_intent:
        mood_hint += (
            "\n[MODE ACTION] Ce message a été précédé de « PiDog » : c'est une "
            "commande directe pour ton corps. Déduis l'action derrière les mots "
            "(guirlandes = LED, patte = lift_paw, queue = wag, etc.) et inclus "
            "un bloc <<<CODE>>> avec dog.action(...)."
        )
    # Le prompt système reste SEUL en tête (préfixe identique à chaque tour :
    # c'est lui que les fournisseurs mettent en cache). Tout ce qui bouge
    # (heure, mémoire, environnement) vient dans un second message système.
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "system", "content": mood_hint},
                *history]
    spoken: list[str] = []
    raw_all = ""
    code_chunks: list[str] = []

    # Séparation texte / code PENDANT le stream : le bloc d'action ne doit
    # jamais être prononcé par le TTS, mais il doit être conservé pour être
    # exécuté à la fin.
    code_open_re = re.compile(
        r"<<<\s*CODE\s*>>>|<<\s*CODE\s*>>|```(?:python|py)?\s*\n", re.I)
    code_close_re = re.compile(
        r"<<<\s*END_CODE\s*>>>|<<\s*END_CODE\s*>>|\n?```", re.I)
    partial_open_re = re.compile(
        r"<<[<\s]*(?:C(?:O(?:D(?:E)?)?)?)?\s*[>\s]*$", re.I)

    def _stream():
        nonlocal raw_all
        text_buf = ""
        code_buf = ""
        in_code = False
        n = 0

        def consume_text(final: bool = False):
            nonlocal text_buf, n
            text_buf, emotions, tag_tail = split_emotion_tags(text_buf)
            text_buf += tag_tail
            for emo in emotions:
                loop.call_soon_threadsafe(queue_emotion, emo)

            hold = ""
            if not final:
                # Garde en réserve un éventuel début de <<<CODE>>> coupé
                # entre deux paquets, sinon le TTS lirait « <<<CO ».
                pm = partial_open_re.search(text_buf)
                if pm:
                    hold = text_buf[pm.start():]
                    text_buf = text_buf[:pm.start()]

            while True:
                m = re.search(r"([.!?…]{1,3})\s*", text_buf)
                if not m:
                    break
                sentence = text_buf[:m.end()].strip()
                text_buf = text_buf[m.end():]
                if sentence and n < MAX_TTS_SENTENCES:
                    spoken.append(sentence)
                    loop.call_soon_threadsafe(tts_queue.put_nowait, sentence)
                    n += 1
            if hold:
                text_buf += hold

        def feed(delta: str):
            nonlocal raw_all, text_buf, code_buf, in_code
            raw_all += delta
            if in_code:
                code_buf += delta
                m = code_close_re.search(code_buf)
                if m:
                    code_chunks.append(code_buf[:m.start()])
                    text_buf += code_buf[m.end():]
                    code_buf = ""
                    in_code = False
                    consume_text()
                return

            text_buf += delta
            m = code_open_re.search(text_buf)
            if not m:
                consume_text()
                return
            # Texte avant le bloc : on le prononce tout de suite.
            after = text_buf[m.end():]
            text_buf = text_buf[:m.start()]
            consume_text()
            in_code = True
            code_buf = after
            m2 = code_close_re.search(code_buf)
            if m2:
                code_chunks.append(code_buf[:m2.start()])
                text_buf += code_buf[m2.end():]
                code_buf = ""
                in_code = False
                consume_text()

        try:
            for _round in range(max(1, VOICE_MAX_TOOL_ROUNDS)):
                calls: list = []
                round_text: list = []
                generator = llm.stream(
                    messages, model=LLM_MODEL, task="voice",
                    tools=VOICE_TOOLS if VOICE_TOOLS else None,
                    max_tokens=180, temperature=0.3)
                started = time.time()
                try:
                    for kind, payload in generator:
                        if kind == "text":
                            round_text.append(payload)
                            feed(payload)
                        elif kind == "tool_calls":
                            calls = payload
                        elif kind == "info":
                            # Bascule de fournisseur (quota Groq, clé refusée…).
                            print(f"LLM: {payload}", flush=True)
                        elif kind == "usage":
                            print(f"LLM usage: {payload}", flush=True)
                        elif kind == "error":
                            print(f"LLM: {payload}", flush=True)
                            loop.call_soon_threadsafe(
                                tts_queue.put_nowait,
                                "Je sature mon quota de parole, réessaie dans "
                                "une minute." if "quota" in payload
                                else "Je n'ai pas compris.")
                            return
                        if time.time() - started > VOICE_STREAM_MAX_SEC:
                            print(f"LLM: flux coupé après "
                                  f"{VOICE_STREAM_MAX_SEC:.0f} s", flush=True)
                            break
                finally:
                    closer = getattr(generator, "close", None)
                    if closer:
                        closer()
                if not calls:
                    break

                # Aller-retour d'outil : on rejoue le résultat au modèle, qui
                # répond enfin à l'oral. Outils de lecture uniquement.
                messages.append({
                    "role": "assistant",
                    "content": "".join(round_text) or None,
                    "tool_calls": [{
                        "id": call["id"] or f"call_{i}",
                        "type": "function",
                        "function": {"name": call["name"],
                                     "arguments": call["arguments"] or "{}"},
                    } for i, call in enumerate(calls)],
                })
                for i, call in enumerate(calls):
                    result = _voice_tool(call["name"], call["arguments"])
                    summary = json.dumps(result, ensure_ascii=False)
                    print(f"  [TOOL] {call['name']} → {summary[:140]}", flush=True)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call["id"] or f"call_{i}",
                        "content": summary[:VOICE_TOOL_RESULT_CHARS],
                    })
        except Exception as e:
            print("LLM:", e, flush=True)
            loop.call_soon_threadsafe(tts_queue.put_nowait,
                                      "Je n'ai pas compris.")
            return

        # Fin de flux : récupère le code sans balise fermante éventuelle.
        if in_code:
            code_chunks.append(code_buf)
        else:
            consume_text(final=True)
            rest = text_buf.strip()
            if rest and n < MAX_TTS_SENTENCES:
                rest, emotions, _ = split_emotion_tags(rest)
                for emo in emotions:
                    loop.call_soon_threadsafe(queue_emotion, emo)
                rest = rest.strip()
                if rest:
                    spoken.append(rest)
                    loop.call_soon_threadsafe(tts_queue.put_nowait, rest)

    await asyncio.to_thread(_stream)

    # --- Exécution du bloc d'action (texte et code bien séparés) -----------
    code = "".join(code_chunks).strip()
    if not code:
        _, code = extract_action_code(raw_all)
    if code:
        def _action_debug(step, detail=""):
            print(f"  [ACTION] {step}: {detail}", flush=True)

        ok, detail = await asyncio.to_thread(
            execute_action_block, code, _action_debug)
        print(f"  [ACTION] {'OK' if ok else 'ÉCHEC'} — {detail}", flush=True)
    if spoken:
        history.append({"role": "assistant",
                        "content": " ".join(spoken)[:300]})
    last_activity = time.time()


# Le TTS commence presque immédiatement, on attend la fin de la playback
async def wait_speech_then_followup():
    """Après une réponse : attend la fin de la parole puis rouvre le micro.

    C'est ce qui permet une vraie discussion : on peut enchaîner sans redire
    « PiDog ». Le pipeline refermera l'écoute après CONVERSATION_TIMEOUT_SEC.
    """
    # Attendre la fin de tout le TTS (synthèse + lecture) puis rouvrir le micro
    for _ in range(500):  # max 50 s
        if (not SPEAKING and pending_audio == 0
                and tts_queue.empty() and audio_queue.empty()):
            break
        await asyncio.sleep(0.1)
    if PIPELINE is not None:
        PIPELINE.begin_followup()


# ------------------------------------------------------------ commandes ----
async def handle_utterance(text: str, followup: bool = False):
    """Routage : stop > volume > radio > posture > météo > LLM."""
    global last_activity
    last_activity = time.time()
    t = text.lower()
    print(f"[ENTENDU] {text!r}" + ("  (discussion)" if followup else ""),
          flush=True)

    # STOP / silence : mots isolés. L'ancien test par sous-chaîne réagissait à
    # « arrête » n'importe où dans la phrase (et coupait la radio sans raison).
    if re.search(r"\b(arrête|arrete|stop|coupe|silence)\b", t):
        print("→ STOP", flush=True)
        try:
            subprocess.run(["pkill", "-f", "mpv"], capture_output=True)
        except Exception as e:
            print("Stop:", e, flush=True)
        led("green")
        await say("Musique arrêtée.")
        return

    # VOLUME : il faut un mot de volume ET une direction. Avant, « un peu »
    # ou « en haut » suffisaient : chaque phrase banale baissait le son et
    # sortait de la conversation.
    if re.search(r"\b(volume|son|audio)\b", t):
        if re.search(r"\b(bas|baisse|baisser|moins|rédui|redui|diminu|descend)\b", t):
            print("→ VOLUME BAS", flush=True)
            try:
                subprocess.run(["pactl", "set-sink-volume", JBL_SINK, "30%"],
                               capture_output=True, timeout=5)
            except Exception as e:
                print("Vol-:", e, flush=True)
            led("green")
            await say("Volume baissé.")
            return
        if re.search(r"\b(haut|augmente|monte|fort|max)\b", t):
            print("→ VOLUME HAUT", flush=True)
            try:
                subprocess.run(["pactl", "set-sink-volume", JBL_SINK, "80%"],
                               capture_output=True, timeout=5)
                subprocess.run(["pactl", "set-sink-mute", JBL_SINK, "0"],
                               capture_output=True, timeout=5)
            except Exception as e:
                print("Vol+:", e, flush=True)
            led("green")
            await say("Volume monté.")
            return

    # RADIO (FIP / NOVA) — lancée pendant qu'on parle, pour la fluidité
    station = None
    if "fip" in t:
        station = ("FIP", "https://icecast.radiofrance.fr/fip-hifi.aac")
    elif "nova" in t:
        station = ("NOVA", "https://novazz.ice.infomaniak.ch/novazz-128.mp3")
    if station:
        print(f"→ RADIO {station[0]}", flush=True)
        try:
            subprocess.Popen(["mpv", "--no-video", "--volume=60", station[1]],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print("Radio:", e, flush=True)
        led("green")
        await say(f"{station[0]} en route.")
        return

    # POSTURE — tout passe au LLM via <<<CODE>>> pour intégrer mémoire+robot
    # Bloc supprimé : "assis / debout / couché" traité localement → LLM le fait.
    # RÉFLEXE ÉMOTIONNEL (avant même l'appel Groq, pour la réactivité)
    pre_emotion = detect_user_emotion(text)
    if pre_emotion:
        trigger_emotion(pre_emotion)

    # REBOOT / REDÉMARRE
    if any(w in t for w in ("reboot", "redémarre", "redemarre", "redémarre-toi",
                             "redemarre-toi", "reboot-toi", "reboot le robot")):
        print("→ REBOOT", flush=True)
        led("red")
        await say("Je redémarre. À tout de suite.")
        try:
            # Lance le redémarrage du système (nécessite sudo, mais le service
            # peut être configuré pour autoriser le reboot sans mdp)
            subprocess.run(["sudo", "reboot"], capture_output=True, timeout=10)
        except Exception as e:
            print("Reboot fail:", e, flush=True)
            # Si sudo échoue (mdp), on prévient l'utilisateur
            await say("Redémarrage demandé, mais autorisation refusée.")
        return

    # MÉTÉO : « temps » seul déclenchait la météo sur « en même temps ».
    if re.search(r"\b(météo|meteo|weather)\b|\bquel temps\b", t):
        print("→ MÉTÉO", flush=True)
        led("magenta")
        await say(await weather_reply(text))
        return

    # LLM (streaming) + enchaînement de la discussion
    print("→ LLM", flush=True)
    led("magenta")
    # Le premier message après le mot de réveil « PiDog » est une commande :
    # on le signale au LLM pour qu'il déduise et exécute l'action.
    await llm_stream_reply(text, action_intent=not followup)
    closing = _is_closing(t)
    if closing:
        print("  [DISCUSSION] clôturée → veille (« PiDog »)", flush=True)
        return
    spawn(wait_speech_then_followup())


# ------------------------------------------------- pipeline micro / Vosk ----
class MicPipeline:
    """Veille (wake word) <-> Écoute (commande), sur le flux parec."""

    IDLE, LISTEN = 0, 1

    def __init__(self, source: str):
        self.source = source
        self.state = self.IDLE
        self.model = Model(VOSK_MODEL_DIR)
        print(f"Vosk chargé : {VOSK_MODEL_DIR}", flush=True)
        self.wake_rec = KaldiRecognizer(self.model, RATE)
        # Vocabulaire connu du modèle + variantes attendues
        self.wake_rec.SetWords(["pi", "dog", "dogue", "pi dog", "pi dogue"])
        self.wake_rec.SetGrammar(WAKE_GRAMMAR)
        # Grammaire contrainte sur vocabulaire présent : "pi dog" reconnu
        self.cmd_rec: Optional[KaldiRecognizer] = None
        self.chunks: list[str] = []
        self.audio_chunks: list[bytes] = []   # pour Whisper (réécoute)
        self.listen_start = 0.0
        self.listen_timeout = LISTEN_TIMEOUT_SEC
        self.followup = False          # écoute enchaînée (sans wake word)
        self.followup_pending = False  # à rouvrir dès que le HP se tient
        self.followup_ready_at = 0.0
        self.ack_pending = False       # « Oui ? » en cours avant l'écoute
        self.ack_deadline = 0.0
        self.ack_settle_at = None
        self.last_partial_log = 0.0
        # Salut par le prénom après un clap (voir face_step).
        try:
            self.face_seen_mtime = os.stat(FACE_EVENT_FILE).st_mtime
        except OSError:
            self.face_seen_mtime = 0.0
        self.face_task = None
        self.face_greeting = None      # (prénom, heure où parler)
        self.face_last_greet = 0.0
        self.wake_reset_at = time.time()
        self._silence_start = None     # pour endpointing par silence
        self._has_speech = False      # indique si du son a été détecté

    # -- entrée audio (parec asynchrone, redémarré si le flux BT meurt) --
    async def frames(self):
        proc = None
        missing_count = 0
        while True:
            if proc is None or proc.poll() is not None:
                if proc is not None:
                    print("parec mort → relance dans 2 s", flush=True)
                    await asyncio.sleep(2)
                # Attend que la source BT soit vraiment prête (évite la boucle
                # infinie au boot si la JBL n'est pas connectée)
                if not await wait_for_source(self.source, timeout=5):
                    missing_count += 1
                    # PulseAudio a peut-être rebasculé la Flip4 en A2DP au
                    # reconnexion BT → on réimpose Flip4=HFP / autres=A2DP,
                    # puis on relit les vrais noms de nœuds.
                    ensure_bt_profiles()
                    refresh_bt_names()
                    print(f"Source BT pas prête ({missing_count}/5)…", flush=True)
                    if missing_count >= 5:
                        print("JBL / micro indisponible après plusieurs essais — arrêt propre du service agent (pas de boucle).", flush=True)
                        raise GracefulStop()
                    await asyncio.sleep(3)
                    continue
                missing_count = 0
                try:
                    proc = start_parec(self.source)
                    print(f"parec lancé sur {self.source.split('.')[0]}", flush=True)
                except Exception as e:
                    print("parec:", e, flush=True)
                    await asyncio.sleep(2)
                    continue
            try:
                # IMPORTANT : lecture BLOQUANTE dans un thread, sinon la
                # boucle asyncio ne rend jamais la main aux autres tâches
                # (tts_worker, playback_worker, handle_utterance) — Pidog
                # transcrivait mais ne répondait jamais.
                data = await asyncio.to_thread(proc.stdout.read, CHUNK_BYTES)
                if data:
                    yield data
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                proc = None

    # -- veille : détection du wake word via grammaire --
    def idle_step(self, data: bytes):
        if time.time() - self.wake_reset_at > WAKE_RESET_SEC:
            self.wake_rec.Reset()
            self.wake_reset_at = time.time()
        # [DÉSACTIVÉ] Réveil sonore — désactivé pour éviter tremblements/head_toward
        # if d is not None:
        #     try:
        #         if d.ears.isdetected():
        #             direction = d.ears.read()
        #             print(f"★ RÉVEIL SON (dir={direction})", flush=True)
        #             self.wake_rec.Reset()
        #             self.enter_listen()
        #             return
        #     except Exception:
        #         pass
        # Réveil rapide aussi sur PartialResult (avant endpoint)
        partial_text = json.loads(self.wake_rec.PartialResult())
        partial = partial_text.get("partial", partial_text.get("text", "")).strip().lower()
        # Détecte "pi dog" / "pi dogue" même si reconnus séparément
        if ("pi" in partial and any(d in partial for d in ("dog", "dogue"))) or "pidog" in partial:
            print(f"★ RÉVEIL partiel ({partial})", flush=True)
            self.wake_rec.Reset()
            self.on_wake_word()
            return
        if self.wake_rec.AcceptWaveform(data):
            word = json.loads(self.wake_rec.Result()).get("text", json.loads(self.wake_rec.Result()).get("partial", "")).strip().lower()
            # Détection du wake word dans le vocabulaire normal
            if ("pi" in word and any(d in word for d in ("dog", "dogue"))) or "pidog" in word:
                print(f"★ RÉVEIL ({word})", flush=True)
                self.wake_rec.Reset()
                self.on_wake_word()
            else:
                self.wake_rec.Reset()

    def on_wake_word(self):
        """« PiDog » : LED + « Oui ? » / « Je t'écoute. », puis écoute.

        Aucun mouvement : le chien garde sa posture (assis, ou couché s'il
        faisait la sieste). La LED (appel au daemon) compte comme une
        interaction et repousse la sieste suivante.
        """
        global last_activity
        last_activity = time.time()
        if not WAKE_ACK:
            self.enter_listen()
            return
        # LED d'écoute (et tête relevée s'il faisait la sieste — il reste couché).
        dog = _lazy_d()
        try:
            if dog is None:
                raise RuntimeError("robot absent")
            dog.listen()
        except Exception:
            led("magenta")
        if not queue_wake_ack():
            self.enter_listen()
            return
        self.ack_pending = True
        self.ack_deadline = time.time() + WAKE_ACK_MAX_SEC
        self.ack_settle_at = None

    # -- clap : salut par le prénom si la caméra reconnaît la personne --
    def face_step(self):
        """Appelé en veille : surveille l'événement « tourné vers un son »."""
        if not FACE_GREET:
            return
        if self.face_greeting is not None:
            name, say_at = self.face_greeting
            if time.time() >= say_at:
                self.face_greeting = None
                self.greet_known(name)
            return
        try:
            mtime = os.stat(FACE_EVENT_FILE).st_mtime
        except OSError:
            return
        if mtime <= self.face_seen_mtime:
            return
        self.face_seen_mtime = mtime
        now = time.time()
        if self.face_task is not None and not self.face_task.done():
            return
        if now - self.face_last_greet < FACE_GREET_COOLDOWN or now - mtime > 3.0:
            return
        try:
            with open(FACE_EVENT_FILE, encoding="utf-8") as fh:
                event = json.load(fh)
        except Exception:
            event = {}
        self.face_task = spawn(self.face_identify(
            float(event.get("t", mtime)), float(event.get("r2d2_s", 0.0))))

    async def face_identify(self, t_event: float, r2d2_s: float):
        await asyncio.sleep(max(0.0, t_event + FACE_SHOT_DELAY - time.time()))
        name = None
        for attempt in range(2):     # 2e photo si la 1re était floue / vide
            name = await asyncio.to_thread(identify_face)
            if name:
                break
            await asyncio.sleep(0.8)
        if name:
            # Après ses bips R2D2 : on ne parle pas par-dessus.
            self.face_greeting = (name, max(time.time(), t_event + r2d2_s + 0.4))

    def greet_known(self, name: str):
        """« Oui, Camille ? » puis écoute directe (comme après « PiDog »)."""
        global last_activity
        if (self.state != self.IDLE or self.ack_pending or self.followup_pending
                or not audio_idle()):
            return   # conversation en cours : on ne l'interrompt pas
        self.face_last_greet = time.time()
        last_activity = time.time()
        dog = _lazy_d()
        try:
            if dog is None:
                raise RuntimeError("robot absent")
            dog.listen()
        except Exception:
            led("magenta")
        text = face_greet_phrase(name)
        try:
            queue_phrase(text)
        except Exception as e:
            print(f"Salut : {e}", flush=True)
            return
        print(f"  [TTS] {text}", flush=True)
        self.ack_pending = True
        # Phrase synthétisée à la volée (pas pré-calculée) : délai plus large.
        self.ack_deadline = time.time() + WAKE_ACK_MAX_SEC + 4.0
        self.ack_settle_at = None

    def ack_step(self):
        """Ouvre l'écoute dès que la réponse est dite et l'écho retombé."""
        now = time.time()
        if audio_idle():
            if self.ack_settle_at is None:
                self.ack_settle_at = now + CONVERSATION_SETTLE_SEC
        else:
            self.ack_settle_at = None
        if ((self.ack_settle_at is not None and now >= self.ack_settle_at)
                or now > self.ack_deadline):
            self.ack_pending = False
            self.ack_settle_at = None
            self.enter_listen()

    def enter_listen(self, followup: bool = False):
        global last_activity
        last_activity = time.time()
        self.state = self.LISTEN
        self.cmd_rec = KaldiRecognizer(self.model, RATE)
        # Pas de SetEndpointing (non dispo dans cette version Vosk) — on gère
        # l'endpointing nous-mêmes par détection de silence RMS dans listen_step.
        self.chunks = []
        self.audio_chunks = []
        self.listen_start = time.time()
        self.last_partial_log = 0.0
        self.followup = followup
        self.listen_timeout = (CONVERSATION_TIMEOUT_SEC if followup
                               else LISTEN_TIMEOUT_SEC)
        self._silence_start = None   # pas encore de silence détecté
        self._has_speech = False    # réinitialiser le suivi du son
        led("cyan" if followup else "magenta")
        print(("→ discussion : à toi…" if followup
               else "→ écoute de la commande…"), flush=True)

    def begin_followup(self):
        """Demande la réouverture du micro après la réponse (mode discussion)."""
        if self.state == self.LISTEN:
            return
        self.followup_pending = True
        self.followup_ready_at = time.time() + CONVERSATION_SETTLE_SEC
        print("→ discussion : j'écoute (sans « PiDog »)", flush=True)

    # -- écoute : transcription streaming avec endpointing silence --
    def listen_step(self, data: bytes):
        now = time.time()
        # Garde l'audio brut pour une éventuelle ré-transcription Whisper
        # (max ~30 s : on ne veut pas remplir la RAM du Pi).
        if len(self.audio_chunks) * CHUNK_BYTES < 30 * RATE * 2:
            self.audio_chunks.append(data)
        # 1) RMS du chunk courant (détection de silence)
        rms = _rms(data)
        is_silent = rms < SILENCE_RMS_THRESHOLD

        # 3) Alimente le recognizer Vosk (une seule fois par chunk)
        has_result = self.cmd_rec.AcceptWaveform(data)
        if has_result:
            res = json.loads(self.cmd_rec.Result())
            text = res.get("text", "").strip()
            if text:
                self.chunks.append(text)
                self._has_speech = True
                if now - self.last_partial_log > 0.3:
                    print(f"  [STT] {text}", flush=True)
                    self.last_partial_log = now
        else:
            partial_res = json.loads(self.cmd_rec.PartialResult())
            partial = partial_res.get("partial", partial_res.get("text", "")).strip()
            self._has_speech = bool(partial) or self._has_speech
            if partial and now - self.last_partial_log > 0.3:
                print(f"  … {partial}", flush=True)
                self.last_partial_log = now

        # 4) Endpointing : si silence prolongé + texte partiel reconnu → valide
        if is_silent:
            if self._silence_start is None:
                self._silence_start = now
            silence_duration = now - self._silence_start
            # Prendre le partial actuel (texte reconnu mais pas encore validé)
            partial_now = json.loads(self.cmd_rec.PartialResult()).get("partial", "").strip()
            if (silence_duration >= SILENCE_MS / 1000.0
                    and self._has_speech
                    and partial_now):
                text = self._clean_transcript(partial_now, self.followup)
                print(f"  [STT] {text}", flush=True)
                was_followup = self.followup
                audio = b"".join(self.audio_chunks)
                self.exit_listen()
                # Whisper (Groq) si configuré : meilleure précision sur la
                # phrase de commande, avec repli automatique sur Vosk.
                if stt.backend() == "groq" and audio:
                    spawn(self.finish_listen(audio, text, was_followup))
                else:
                    spawn(handle_utterance(text, followup=was_followup))
                return
        else:
            self._silence_start = None

        # 4) Timeout d'écoute (silence total ou rien de clair)
        if now - self.listen_start > self.listen_timeout:
            was_followup = self.followup
            if was_followup:
                print("  [DISSCUSION] silence — retour en veille "
                      "(« PiDog » pour reprendre)", flush=True)
            else:
                print("  [STT] timeout — rien de clair", flush=True)
            self._silence_start = None
            self.exit_listen()
            if not was_followup:
                spawn(self.nothing_heard())
            else:
                mood_led()

    @staticmethod
    def _clean_transcript(text: str, followup: bool) -> str:
        """Corrige les erreurs Vosk connues et retire un éventuel « PiDog »."""
        text = (text or "").strip()
        if text.lower() in ("ainsi", "attire", "assis."):
            text = "assis"
        if followup:
            text = re.sub(
                r"^\s*(?:ok(?:ay)?\s+)?(?:pi\s*dog(?:ue)?|pidog|pydog"
                r"|piwog)\b[\s,.:!-]*", "", text, flags=re.I).strip()
        return text

    async def finish_listen(self, pcm: bytes, fallback: str,
                            followup: bool):
        """Ré-transcription éventuelle (Whisper) puis routage."""
        text = await asyncio.to_thread(stt.transcribe, pcm, RATE, fallback)
        text = self._clean_transcript(text, followup)
        if not text:
            await self.nothing_heard()
            return
        await handle_utterance(text, followup=followup)

    def exit_listen(self):
        global last_activity
        last_activity = time.time()
        self.state = self.IDLE
        self.cmd_rec = None
        self.followup = False
        self.wake_rec.Reset()
        self.wake_reset_at = time.time()

    async def nothing_heard(self):
        led("red")
        dog_sound()
        await say("Je n'ai rien entendu.")
        led("black", 0)

    async def announce_ready(self):
        """Annonce vocale quand PiDog est réellement prêt à dialoguer.

        Déclenchée après le PREMIER flux audio reçu par parec (donc carte
        HFP posée + micro en écoute effective) : sans ça, impossible de
        savoir depuis l'extérieur si l'agent est en état de parler.
        """
        print("  [PRÊT] micro en écoute → annonce vocale.", flush=True)
        led("blue", 0.8)
        await say("Je suis prêt à échanger. Dis PiDog pour me parler.")

    # -- boucle principale --
    async def run(self):
        print("Veille : dis « PiDog » pour me réveiller.", flush=True)
        ready_announced = False
        async for data in self.frames():
            if not ready_announced:
                # frames() n'a yieldé qu'une fois parec productif : tout est OK
                ready_announced = True
                spawn(self.announce_ready())
            # Pendant la playback : on consomme le flux pour vider le buffer
            # PulseAudio, mais on ne reconnaît pas (anti-écho JBL↔micro).
            if SPEAKING:
                continue
            if self.state == self.IDLE:
                if self.ack_pending:
                    self.ack_step()
                    continue
                if self.followup_pending:
                    # On laisse d'abord retomber l'écho de la dernière phrase
                    if time.time() >= self.followup_ready_at:
                        self.followup_pending = False
                        self.enter_listen(followup=True)
                    continue
                self.face_step()
                self.idle_step(data)
            else:
                self.listen_step(data)


# ------------------------------------------------------------- watchdog ----
# (retiré — le watchdog causait des mouvements/bruits)
GENTLE_SPEED = 20


def dog_startup_pose():
    """Connexion au robot au démarrage, SANS changer sa posture.

    Le stream démarre juste après le réveil (chien assis, tête centrée) ou
    pendant une sieste (couché, servos relâchés) : imposer « sit » ici le
    relevait sans qu'on le demande, et un mouvement de tête réactivait le
    servo de tête (tremblement).

    Blocant (I2C) : appeler via asyncio.to_thread().
    L'I2C peut être encore occupé juste après le boot (bluez, autres
    services) : on réessaie la construction Pidog() quelques fois.
    """
    dog = _lazy_d()
    for attempt in range(3):
        if dog is not None:
            break
        time.sleep(3)
        dog = _lazy_d()
    if dog is None:
        print("Posture init : PiDog absent, on continue en mode voix seul.",
              flush=True)
        return
    print("Robot connecté : posture conservée.", flush=True)


# ------------------------------------------------------- audio utilitaires --
def _rms(data: bytes) -> float:
    """RMS du chunk audio s16le mono — pour la détection de silence."""
    if not data:
        return 0.0
    # s16le little-endian
    import struct
    n = len(data) // 2
    samples = struct.unpack(f"<{n}h", data[:n * 2])
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


# ------------------------------------------------------------------ main ---
async def main():
    global last_activity, PIPELINE
    # Résout les noms réels AVANT de toucher au routage (PipeWire ≠ PA).
    refresh_bt_names()
    hard_reset_audio()  # kill tout + JBL + mute le Pi intégré cassé
    await asyncio.sleep(5)
    # Fix-bt-audio.sh n'existe plus : on force les profils ici (bloquant,
    # donc hors loop asyncio). Flip4 → HFP, autres cartes BT → A2DP.
    await asyncio.to_thread(setup_audio_route)
    refresh_bt_names()
    source = JBL_SOURCE  # micro = source HFP de la Flip4
    # Repli explicite : la source par défaut, sauf un monitor (silence).
    try:
        sources = subprocess.run(["pactl", "list", "short", "sources"],
                                 capture_output=True, text=True,
                                 timeout=5).stdout
        if source not in sources:
            fallback = subprocess.run(["pactl", "get-default-source"],
                                      capture_output=True, text=True,
                                      timeout=5).stdout.strip()
            if fallback and not fallback.endswith(".monitor"):
                source = fallback
                print(f"Micro Flip 4 absent → source par défaut : {source}",
                      flush=True)
            else:
                source = JBL_SOURCE
    except Exception:
        pass
    # Reveille la source JBL (elle passe en SUSPENDED sans flux)
    if source:
        try:
            subprocess.run(["pactl", "set-source-state", source, "RUNNING"],
                           capture_output=True, timeout=3)
        except Exception:
            pass

    await asyncio.to_thread(dog_startup_pose)
    led("black", 0)
    await asyncio.to_thread(prepare_clips)
    await asyncio.to_thread(prepare_wake_ack)
    spawn(asyncio.to_thread(warm_faces))

    print("=" * 58, flush=True)
    print("PiDog ASSISTANT STREAMING", flush=True)
    _chain = [t.label for t in llm.chain(LLM_MODEL, task="voice")
              if t.available()]
    print(f"  LLM     : {' → '.join(_chain) if _chain else '(aucune clé)'}", flush=True)
    print(f"  STT     : {stt.describe()}  (wake word « PiDog » sur Vosk)", flush=True)
    print(f"  TTS     : Piper {os.path.basename(VOICE)}", flush=True)
    print(f"  Micro   : {source or 'défaut'}", flush=True)
    print("=" * 58, flush=True)

    last_activity = time.time()
    pipeline = MicPipeline(source)
    PIPELINE = pipeline
    try:
        await asyncio.gather(pipeline.run(), tts_worker(),
                             playback_worker())
    except GracefulStop:
        pass
    finally:
        PIPELINE = None
        ears(True)
        # Aucun mouvement ici : l'arrêt de l'agent ne change pas la posture.
        # Le coucher (sieste / sommeil profond) est géré par le daemon.
        print("Arrêt propre de l'agent vocal.", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nCtrl+C — au revoir.", flush=True)
