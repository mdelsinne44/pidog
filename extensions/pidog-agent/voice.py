#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Sortie vocale du CLI : Piper (bibliothèque) -> périphérique choisi.

Matrice 3 langues x 3 personnages :

              naturel        homme          femme
    fr        glados         tom            siwis
    en        lessac         ryan           amy
    es        davefx         davefx         sharvard

Sont aussi acceptés les profils hérités : ``espeak`` (mode rapide, gère sa
langue avec -v), ``en`` et ``es`` (raccourcis vers la langue).

Gestion mémoire sur Pi 4 (2 Go) : les modèles sont chargés À LA DEMANDE et le
cache est borné (LRU, 2 modèles par défaut). Un modèle medium pèse ~90 Mo en
RAM ; en précharger trois a déjà saturé le swap de cette machine.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import wave
from collections import OrderedDict

import audio_io as aio
from personal import FLIP_ADDR

MODELS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")

LANGS = ("fr", "en", "es")
CHARS = ("naturel", "homme", "femme")

# (langue, personnage) -> (fichier .onnx, haut-parleur|None)
VOICE_MATRIX = {
    ("fr", "naturel"): ("fr_FR-glados-medium.onnx", None),
    ("fr", "homme"):   ("fr_FR-tom-medium.onnx", None),
    ("fr", "femme"):   ("fr_FR-siwis-medium.onnx", None),
    ("en", "naturel"): ("en_US-lessac-medium.onnx", None),
    ("en", "homme"):   ("en_US-ryan-low.onnx", None),
    ("en", "femme"):   ("en_US-amy-low.onnx", None),
    ("es", "naturel"): ("es_ES-davefx-medium.onnx", None),
    ("es", "homme"):   ("es_ES-davefx-medium.onnx", None),
    ("es", "femme"):   ("es_ES-sharvard-medium.onnx", "f"),
}

LANG_LABEL = {"fr": "français", "en": "anglais", "es": "espagnol"}
CHAR_LABEL = {"naturel": "naturelle", "homme": "d'homme", "femme": "de femme"}

# Profils hérités -> (langue, personnage) ; "espeak" est un mode à part.
LEGACY_PROFILES = {
    "glados": ("fr", "naturel"), "naturelle": ("fr", "naturel"),
    "tom": ("fr", "homme"), "homme": ("fr", "homme"),
    "siwis": ("fr", "femme"), "femme": ("fr", "femme"),
    "en": ("en", "naturel"), "anglais": ("en", "naturel"),
    "es": ("es", "naturel"), "espagnol": ("es", "naturel"),
}
VIRTUAL_PROFILES = ("espeak",)

ESPEAK_LANG = {"fr": "fr", "en": "en", "es": "es"}
ESPEAK_SPEED = int(os.getenv("PIDOG_ESPEAK_SPEED", "140"))

# pico2wave (libttspico) : ~1 Mo, synthèse quasi instantanée, 16 kHz.
# Une seule voix par langue, donc on module la hauteur pour les personnages.
PICO_LANG = {"fr": "fr-FR", "en": "en-GB", "es": "es-ES"}
CHAR_PITCH = {"naturel": 1.0, "homme": 0.90, "femme": 1.12}

# Moteur par défaut : piper (voix neuronales) | pico (léger, instantané) | espeak
DEFAULT_ENGINE = os.getenv("PIDOG_TTS_ENGINE", "piper").strip().lower()

JBL_BT_ADDR = FLIP_ADDR.lower().replace(":", "_") or "[0-9a-f_]+"
_BT_RE = re.compile(r"bluez_(?:output|sink|input|source)\." + JBL_BT_ADDR
                    + r"(\.\d+)?", re.I)
_HDMI_RE = re.compile(r"hdmi", re.I)

# ---------------------------------------------------------- détection langue --
_LANG_WORDS = {
    "en": {"the", "and", "is", "are", "you", "your", "what", "how", "this",
           "that", "with", "for", "hello", "thanks", "please", "good", "yes",
           "no", "have", "not", "but", "from", "there", "here", "very"},
    "es": {"el", "los", "las", "que", "un", "una", "por", "para", "con",
           "hola", "como", "gracias", "buenos", "muy", "pero", "sí", "está",
           "estás", "tengo", "quiero", "dónde", "cuándo", "porque", "también",
           "coche", "todo", "más"},
    "fr": {"le", "les", "que", "est", "et", "un", "une", "des", "pour",
           "avec", "bonjour", "merci", "comment", "oui", "non", "je", "tu",
           "vous", "pas", "dans", "sur", "très", "bien", "mon", "mais",
           "tout", "plus", "voiture"},
}
_WORD_RE = re.compile(r"[A-Za-zÀ-ÿ']+")
_FR_ACCENTS = "àâçéèêëîïôûùüÿœæ"
_ES_MARKS = "ñ¿¡"


def detect_lang(text: str, default: str = "fr") -> str:
    """Détecte la langue du texte (fr | en | es)."""
    low = (text or "").lower()
    if not low.strip():
        return default
    words = _WORD_RE.findall(low)
    if not words:
        return default
    scores = {lang: 0 for lang in _LANG_WORDS}
    for word in words:
        for lang, vocab in _LANG_WORDS.items():
            if word in vocab:
                scores[lang] += 1
    if any(ch in low for ch in _ES_MARKS):
        scores["es"] += 4
    if any(ch in low for ch in _FR_ACCENTS):
        scores["fr"] += 3
    best = max(scores, key=scores.get)
    if scores[best] >= 2:
        return best
    # Un seul mot-outil, mais aucun indice pour la langue par défaut : on fait
    # confiance à cet indice (« Good morning Camille » -> anglais).
    if scores[best] == 1 and scores.get(default, 0) == 0:
        return best
    return default


# ------------------------------------------------------------- profil courant --
def _split_profile(value: str):
    """'fr homme' / 'en' / 'homme' / 'glados' -> (lang|None, char|None, fast)."""
    if not value:
        return None, None, None
    words = re.split(r"[\s_/,+-]+", value.strip().lower())
    lang = char = None
    fast = None
    for word in words:
        if not word:
            continue
        if word in VIRTUAL_PROFILES:
            fast = True
            continue
        if word in LANGS:
            lang = word
            continue
        if word in CHARS:
            char = word
            continue
        if word in LEGACY_PROFILES:
            l2, c2 = LEGACY_PROFILES[word]
            lang = lang or l2
            char = char or c2
            continue
        if word in ("anglais", "anglaise", "english"):
            lang = "en"
            continue
        if word in ("espagnol", "espagnole", "spanish"):
            lang = "es"
            continue
        if word in ("robot", "robotique", "rapide", "fast", "vite",
                    "métallique", "metallique"):
            fast = True
            continue
    return lang, char, fast


def resolve_lang_char(value: str):
    """Résout une demande utilisateur -> (lang, char) ou ('espeak', None)."""
    lang, char, fast = _split_profile(value)
    if fast:
        return "espeak", None
    if lang is None and char is None:
        return None, None
    return lang or "fr", char or "naturel"


def model_for(lang: str, char: str):
    """(chemin du modèle, haut-parleur|None) pour (langue, personnage)."""
    entry = VOICE_MATRIX.get((lang, char))
    if entry is None:
        entry = VOICE_MATRIX[("fr", "naturel")]
    filename, speaker = entry
    return os.path.join(MODELS_DIR, filename), speaker


def describe_profile(lang: str, char: str) -> str:
    if lang == "espeak":
        return "mode rapide (espeak)"
    return f"voix {CHAR_LABEL.get(char, char)} ({LANG_LABEL.get(lang, lang)})"


def current_profile():
    """Profil de départ depuis l'environnement -> (lang, char)."""
    raw = os.getenv("PIDOG_VOICE_PROFILE", "").strip()
    if raw and raw.lower() != "espeak":
        lang, char = resolve_lang_char(raw)
        if lang and lang != "espeak":
            return lang, (char or "naturel")
    # Rétrocompatibilité : déduit du chemin VOICE=....
    path = os.getenv("VOICE", "")
    for (lang, char), (filename, _) in VOICE_MATRIX.items():
        if filename and filename in path:
            return lang, char
    return "fr", "naturel"


def has_profile(lang: str, char: str) -> bool:
    return lang == "espeak" or (lang, char) in VOICE_MATRIX


# ------------------------------------------------- libellés par personnage ----
# Balises que le modèle peut écrire pour changer de voix dans un récit.
CHARACTER_TAGS = {
    "narrateur": "naturel", "narratrice": "naturel", "recit": "naturel",
    "récit": "naturel", "naturel": "naturel", "naturelle": "naturel",
    "homme": "homme", "masculin": "homme", "garcon": "homme",
    "garçon": "homme", "papa": "homme", "roi": "homme", "monsieur": "homme",
    "femme": "femme", "feminin": "femme", "féminin": "femme",
    "fille": "femme", "maman": "femme", "reine": "femme", "madame": "femme",
    "enfant": "femme",
}
LANG_TAGS = {
    "fr": "fr", "francais": "fr", "français": "fr",
    "en": "en", "anglais": "en", "english": "en",
    "es": "es", "espagnol": "es", "spanish": "es",
}
_SEG_TAG = re.compile(r"\[\s*(?:voix\s*:\s*)?([A-Za-zÀ-ÿ_]+)\s*\]")


# ---------------------------------------------------------- cache des modèles --
_CACHE_MAX = int(os.getenv("PIDOG_PIPER_CACHE", "1"))
_piper_cache: "OrderedDict[str, object]" = OrderedDict()
_cache_lock = threading.Lock()


def free_models() -> list:
    """Libère tous les modèles Piper chargés (retour au mode léger espeak).

    Sur un Pi 4 2 Go, un modèle medium occupe ~90 Mo : on les rend à l'OS dès
    qu'on repasse en espeak. Le `malloc_trim` est important : sans lui, glibc
    garde les pages libérées dans son arène et la RSS ne redescend pas.
    """
    with _cache_lock:
        freed = list(_piper_cache.keys())
        _piper_cache.clear()
    import gc
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass
    return freed


def _voice_key(model_path: str, speaker) -> str:
    return f"{model_path}|{speaker}"


def _get_piper_voice(model_path: str, speaker=None):
    """Charge (ou récupère) un modèle Piper, avec cache LRU borné."""
    key = _voice_key(model_path, speaker)
    with _cache_lock:
        if key in _piper_cache:
            _piper_cache.move_to_end(key)
            return _piper_cache[key]
    from piper import PiperVoice
    from piper.config import SynthesisConfig  # noqa: F401  (chargé tôt)
    voice = PiperVoice.load(model_path)
    resolved = _resolve_speaker_id(model_path, speaker)
    try:
        setattr(voice, "_pidog_speaker_id", resolved)
    except Exception:
        pass
    with _cache_lock:
        _piper_cache[key] = voice
        while len(_piper_cache) > max(1, _CACHE_MAX):
            _piper_cache.popitem(last=False)
    return voice


def _resolve_speaker_id(model_path: str, speaker):
    """Traduit un nom de haut-parleur ("f") en identifiant numérique."""
    if speaker is None:
        return None
    if isinstance(speaker, int):
        return speaker
    try:
        with open(model_path + ".json", encoding="utf-8") as fh:
            cfg = json.load(fh)
        mapping = cfg.get("speaker_id_map") or {}
        target = str(speaker).lower()
        for name, sid in mapping.items():
            if str(name).lower() == target:
                return int(sid)
        # "f"/"femme" -> premier haut-parleur dont le nom commence par f
        for name, sid in mapping.items():
            if str(name).lower().startswith(target[:1]):
                return int(sid)
    except Exception:
        pass
    return None


def preload(lang: str = None, char: str = None) -> None:
    """Précharge un modèle (une fois) pour éviter la latence du 1er appel."""
    lang, char = lang or current_profile()[0], char or current_profile()[1]
    if lang == "espeak":
        return
    path, speaker = model_for(lang, char)
    if os.path.exists(path):
        try:
            _get_piper_voice(path, speaker)
        except Exception:
            pass


def preload_all_async() -> None:
    """Précharge TOUT — désactivé par défaut (trop lourd sur un Pi 4 2 Go).

    Activable avec PIDOG_PIPER_PRELOAD_ALL=1 si la machine a de la marge.
    """
    if os.getenv("PIDOG_PIPER_PRELOAD_ALL", "0") != "1":
        return

    def work():
        for (lang, char) in VOICE_MATRIX:
            path, speaker = model_for(lang, char)
            if os.path.exists(path):
                try:
                    _get_piper_voice(path, speaker)
                except Exception:
                    pass

    threading.Thread(target=work, name="piper-preload", daemon=True).start()


def cache_info() -> dict:
    with _cache_lock:
        return {"max": _CACHE_MAX, "loaded": list(_piper_cache.keys())}


# ------------------------------------------------------------- périphériques --
def _is_bt(node): return bool(_BT_RE.search(node["name"]))
def _is_hdmi(node): return bool(_HDMI_RE.search(node["name"]))


def _node_kind(node):
    if _is_bt(node): return "bluetooth"
    if _is_hdmi(node): return "hdmi"
    return "internal"


def best_sink():
    sinks = aio.list_sinks()
    if not sinks:
        return None
    bt = [s for s in sinks if _is_bt(s)]
    if bt:
        return bt[0]
    hdmi = [s for s in sinks if _is_hdmi(s)]
    if hdmi:
        return hdmi[0]
    return sinks[0]


def describe_output(node):
    if not node:
        return "aucun"
    kind = _node_kind(node)
    label = node.get("desc") or node.get("name") or ""
    return {"bluetooth": f"{label} (Bluetooth)",
            "hdmi": f"{label} (HDMI)",
            "internal": f"{label} (interne)"}[kind]


def has_flip():
    s = best_sink()
    return s is not None and _node_kind(s) == "bluetooth"


def prepare_output():
    n = best_sink()
    return n["name"] if n else aio.default_sink() or ""


# ------------------------------------------------------------------ synthèse --
def _split_sentences(text):
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(rate) or 22050)
        wav.writeframes(pcm)
    return buf.getvalue()


def _stream_piper(text, model_path, length_scale, sink=None, speaker=None):
    """Synthétise et joue EN FLUX : la lecture démarre au 1er morceau produit."""
    import shutil
    from piper.config import SynthesisConfig
    voice = _get_piper_voice(model_path, speaker)
    speaker_id = getattr(voice, "_pidog_speaker_id", None)
    config = SynthesisConfig(length_scale=length_scale,
                             noise_scale=0.333, noise_w_scale=0.333,
                             speaker_id=speaker_id)
    stream = voice.synthesize(text, syn_config=config)
    player = shutil.which("paplay")
    if not player:                      # repli : on bufferise tout
        pcm = bytearray()
        rate = 22050
        for chunk in stream:
            pcm.extend(chunk.audio_int16_bytes)
            rate = int(getattr(chunk, "sample_rate", rate) or rate)
        return _play_bytes(_pcm_to_wav(bytes(pcm), rate), sink)

    proc = None
    rate = 22050

    def _start(rate_value):
        cmd = [player, aio.VOLUME_ARG, "--raw", "--format=s16le",
               "--rate=%d" % rate_value, "--channels=1"]
        if sink:
            cmd.append("--device=" + sink)
        return subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)

    try:
        for chunk in stream:
            rate = int(getattr(chunk, "sample_rate", rate) or rate)
            if proc is None:
                proc = _start(rate)
            proc.stdin.write(chunk.audio_int16_bytes)
        if proc is None:
            return True, ""
        proc.stdin.close()
        proc.wait(timeout=180)
        return proc.returncode == 0, ""
    except Exception as exc:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        return False, f"{type(exc).__name__}: {exc}"


def _synth_espeak_wav(text, speed=ESPEAK_SPEED, pitch=40, lang="fr"):
    """Synthèse espeak en mémoire : renvoie les octets d'un WAV."""
    path = os.path.join(tempfile.gettempdir(), "pidog_espeak.wav")
    subprocess.run(["espeak", "-v", lang, "-s", str(speed), "-p", str(pitch),
                    "-w", path, text],
                   capture_output=True, text=True, timeout=10)
    if not os.path.exists(path):
        raise RuntimeError("espeak : aucune sortie")
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        os.unlink(path)
    except OSError:
        pass
    return data


def _synth_pico_wav(text, lang="fr", char="naturel"):
    """pico2wave : synthèse très légère (WAV 16 kHz en mémoire).

    Une seule voix par langue : les personnages sont obtenus par décalage de
    hauteur (ffmpeg), sans coût notable.
    """
    import shutil
    pico = shutil.which("pico2wave")
    if not pico:
        raise RuntimeError("pico2wave introuvable")
    fd, path = tempfile.mkstemp(prefix="pidog_pico_", suffix=".wav")
    os.close(fd)
    try:
        proc = subprocess.run(
            [pico, "-l", PICO_LANG.get(lang, "fr-FR"), "-w", path, text],
            capture_output=True, text=True, timeout=15)
        if proc.returncode != 0 or not os.path.exists(path):
            raise RuntimeError((proc.stderr or "pico2wave a échoué").strip())
        factor = CHAR_PITCH.get(char, 1.0)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and abs(factor - 1.0) > 0.001:
            shifted = path + ".pitch.wav"
            filt = (f"asetrate=16000*{factor},aresample=16000,"
                    f"atempo={1.0 / factor:.6f}")
            subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", path,
                            "-af", filt, shifted],
                           capture_output=True, text=True, timeout=15)
            if os.path.exists(shifted):
                os.replace(shifted, path)
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _play_bytes(wav_bytes, sink=None, timeout=180):
    """Joue un WAV depuis la RAM (/dev/shm), sur `sink` si fourni."""
    fd, path = tempfile.mkstemp(prefix="pidog_tts_", suffix=".wav",
                                dir="/dev/shm")
    with os.fdopen(fd, "wb") as fh:
        fh.write(wav_bytes)
    try:
        return aio.play(path, sink, timeout=timeout)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------- objet de sortie ---
class VoiceOutput:
    """Sortie vocale : matrice langue×personnage, flux PCM, cache borné."""

    def __init__(self, sink=None, profile=None, length_scale=None,
                 max_chars=None, **_ignored):
        self.requested_sink = sink or os.getenv("PIDOG_VOICE_SINK") or ""
        lang, char = current_profile()
        self.lang, self.char = lang, char
        self.engine = DEFAULT_ENGINE
        if profile:
            self.set_profile(profile)
        self.length_scale = float(
            length_scale if length_scale is not None
            else os.getenv("PIDOG_VOICE_LENGTH_SCALE", "0.8"))
        self.max_chars = int(
            max_chars if max_chars is not None
            else os.getenv("PIDOG_VOICE_MAX_CHARS", "1400"))
        self.enabled = True
        self.last_error = ""

    # -- profils ---------------------------------------------------------
    def set_profile(self, value: str):
        """Change de voix. Accepte : langues (fr/en/es), personnages (homme,
        femme, naturel), moteurs (espeak=rapide, pico=léger, piper=qualité),
        ou une combinaison « fr femme ». Renvoie le libellé, ou None."""
        words = re.split(r"[\s_/,+-]+", (value or "").strip().lower())
        if "pico" in words:
            self.engine = "pico"
            os.environ["PIDOG_TTS_ENGINE"] = "pico"
            free_models()
            return self.voice_label()
        if "espeak" in words or any(w in words for w in (
                "rapide", "fast", "vite", "robot", "robotique",
                "métallique", "metallique")):
            self.engine = "espeak"
            os.environ["PIDOG_TTS_ENGINE"] = "espeak"
            os.environ["PIDOG_VOICE_PROFILE"] = "espeak"
            free_models()               # rend la RAM tout de suite
            return self.voice_label()
        lang, char = resolve_lang_char(value)
        if lang is None:
            return None
        if not has_profile(lang, char):
            return None
        # Voix Piper nommée : on charge le modèle à la demande ; le cache LRU
        # (taille 1 par défaut) évince l'ancien pour ne pas saturer la RAM.
        self.engine = "piper"
        self.lang, self.char = lang, char
        os.environ["PIDOG_TTS_ENGINE"] = "piper"
        os.environ["PIDOG_VOICE_PROFILE"] = f"{lang} {char}"
        preload(lang, char)
        return self.voice_label()

    def voice_label(self) -> str:
        if self.engine == "espeak":
            return "mode rapide (espeak)"
        if self.engine == "pico":
            return f"mode léger (pico, {LANG_LABEL.get(self.lang, self.lang)})"
        return describe_profile(self.lang, self.char)

    def speed_for(self, lang: str, char: str) -> float:
        """Vitesse : réglage par personnage, sinon global.

        PIDOG_VOICE_SPEED_TOM=0.45 accélère la voix d'homme (le modèle `tom`
        est intrinsèquement plus lent que glados).
        """
        for key in (f"PIDOG_VOICE_SPEED_{char.upper()}",
                    f"PIDOG_VOICE_SPEED_{lang.upper()}"):
            raw = os.getenv(key)
            if raw:
                try:
                    return float(raw)
                except ValueError:
                    pass
        return self.length_scale

    # -- routage ---------------------------------------------------------
    def route(self):
        node = best_sink()
        name = node["name"] if node else ""
        label = (node.get("desc") or node.get("name") or "") if node else ""
        kind = _node_kind(node) if node else "internal"
        return {"name": name, "label": label, "kind": kind}

    def describe(self):
        return f"{describe_output(best_sink())} — voix : {self.voice_label()}"

    def has_flip(self):
        return self.route()["kind"] == "bluetooth"

    def prepare_output(self):
        return prepare_output()

    # -- segmentation par personnage -------------------------------------
    def _segments(self, text):
        """[(lang, char|'fast', contenu)] selon les balises [FEMME]/[EN]."""
        parts = _SEG_TAG.split(text or "")
        if not parts:
            return [(self.lang, self.char, (text or "").strip())]
        segments = []
        head = parts[0].strip()
        if head:
            segments.append((self.lang, self.char, head))
        lang, char = self.lang, self.char
        for i in range(1, len(parts), 2):
            tag = parts[i].strip().lower()
            body = (parts[i + 1] if i + 1 < len(parts) else "").strip()
            if tag in CHARACTER_TAGS:
                char = CHARACTER_TAGS[tag]
            elif tag in LANG_TAGS:
                lang = LANG_TAGS[tag]
            elif tag in VIRTUAL_PROFILES:
                lang, char = "espeak", "naturel"
            if body:
                segments.append((lang, char, body))
        if not segments:
            segments.append((self.lang, self.char, (text or "").strip()))
        return segments

    # -- lecture ---------------------------------------------------------
    def _speak_sentence(self, sentence, lang, char, sink):
        """Une phrase avec le moteur courant ; la langue suit le texte."""
        text_lang = detect_lang(sentence, default=lang)
        if self.engine == "espeak":
            wav = _synth_espeak_wav(sentence,
                                    lang=ESPEAK_LANG.get(text_lang, "fr"))
            return _play_bytes(wav, sink)
        if self.engine == "pico":
            wav = _synth_pico_wav(sentence, lang=text_lang, char=char)
            return _play_bytes(wav, sink)
        path, speaker = model_for(text_lang, char)
        return _stream_piper(sentence, path, self.speed_for(text_lang, char),
                             sink, speaker)

    def _say_now(self, text):
        sink = self.prepare_output()
        for lang, char, segment in self._segments(text):
            for sentence in (_split_sentences(segment) or [segment]):
                try:
                    ok, err = self._speak_sentence(sentence, lang, char, sink)
                    if not ok:
                        self.last_error = err
                except Exception as exc:
                    self.last_error = str(exc)

    def speak(self, text, wait=False, max_chars=None):
        if not self.enabled or not text:
            return
        limit = int(max_chars) if max_chars else self.max_chars
        out = re.sub(r"```.*?(?:```|$)", " ", text)
        out = re.sub(r"<<<CODE>>>.*?(?:<<<END_CODE>>>|<<<END>>>|$)", " ", out)
        out = re.sub(r"<[^>]{1,120}>", " ", out)
        out = re.sub(r"https?://\S+|www\.\S+", " ", out)
        out = re.sub(r"[*_`#>~|]+", " ", out)
        out = re.sub(r"^\s*[-–—•]\s*", " ", out, re.M)
        out = re.sub(r"\n{2,}", "\n", out).strip()
        if len(out) > limit:
            cut = out[:limit]
            pos = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "),
                      cut.rfind("\n"))
            out = (cut[:pos + 1] if pos > limit * 0.5
                   else cut).strip() + "…"
        if not out.strip():
            return
        if wait:
            self._say_now(out)
        else:
            threading.Thread(target=self._say_now, args=(out,),
                             daemon=True).start()

    def stop(self):
        pass

    def set_enabled(self, value):
        self.enabled = bool(value)
