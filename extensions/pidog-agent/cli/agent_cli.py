# -*- coding: utf-8 -*-
#!/usr/bin/env python3
"""PiDog CLI — agent de développement (terminal / SSH).

Différence avec l'ancienne version : ce n'est plus un « chat » qui bricole des
blocs ``<<<CODE>>>``. C'est un agent qui **appelle des outils** (function
calling Groq) : état du robot, actions physiques, mémoire, services systemd,
logs, shell en lecture seule. Il boucle observer → agir → vérifier, et streame
sa réponse pendant qu'il travaille.

Usage :
    pidog agent cli                 # session normale
    pidog agent cli --voice         # + réponse prononcée (Flip 4 si connectée)
    pidog agent cli --debug         # trace des appels LLM/outils
    pidog agent cli --model qwen/qwen3.8-27b
    pidog agent cli --no-stream     # réponse en un bloc (debug réseau)

Commandes de session (préfixe « / ») :
    /help /state /actions /mem <q> /remember clé = valeur
    /forget <clé> /stats /model [nom] /reset /debug /quit

Le robot n'est JAMAIS instancié ici : les actions partent en RPC vers le
daemon partagé (`pidog start`). Sans daemon, l'agent reste un binôme de dev.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time

try:
    import readline  # noqa: F401 — historique + flèches
except Exception:  # pragma: no cover
    readline = None

# ------------------------------------------------------------------ chemins --
CLI_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(CLI_DIR)                      # extensions/pidog-agent
REPO_ROOT = os.path.dirname(os.path.dirname(BASE))    # racine du dépôt
for _p in (REPO_ROOT, BASE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE, ".env"))
except Exception:
    pass

import requests

import audio_io as aio
import memory
import stt as stt_mod
import tools
from pidog_prompt import cli_prompt

# ------------------------------------------------------------------- debug ---
DEBUG = False

# Sortie vocale (--voice) : None tant qu'elle n'est pas demandée.
VOICE_OUT = None
DEBUG_LOG = os.path.join(CLI_DIR, "debug_trace.log")
DEBUG_LOG_MAX = 2 * 1024 * 1024

C_DIM = "\033[90m"
C_GREEN = "\033[32m"
C_RED = "\033[31m"
C_CYAN = "\033[36m"
C_YELLOW = "\033[33m"
C_RESET = "\033[0m"


def _color(text: str, code: str) -> str:
    return f"{code}{text}{C_RESET}" if sys.stdout.isatty() else text


def debug_log(step: str, detail: str = "") -> None:
    line = (f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')} "
            f"[{step}] {detail}")
    try:
        if os.path.isfile(DEBUG_LOG) and os.path.getsize(DEBUG_LOG) > DEBUG_LOG_MAX:
            os.replace(DEBUG_LOG, DEBUG_LOG + ".1")
        if DEBUG:
            with open(DEBUG_LOG, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass
    if DEBUG:
        print(_color(f"[debug] {line}", C_DIM), flush=True)


def _log_usage(usage) -> None:
    """Trace les tokens consommés et l'efficacité du cache du fournisseur."""
    if not isinstance(usage, dict) or not usage:
        return
    prompt = int(usage.get("prompt_tokens") or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    hit = f"{100 * cached / prompt:.0f} %" if prompt else "—"
    debug_log("LLM_USAGE", f"in={prompt} cached={cached} ({hit}) out={completion}")


# --------------------------------------------------------------------- LLM ---
import llm_providers as llm

MODEL = os.getenv("LLM_MODEL_CLI") or os.getenv("LLM_MODEL") or llm.DEFAULT_GROQ_MODELS
SYSTEM_PROMPT = cli_prompt()
MAX_ROUNDS = 6
# 800 tokens suffisent largement pour un tour de terminal, et chaque token de
# complétion compte dans le quota TPM du tier gratuit (8 000/min chez Groq).
MAX_TOKENS = int(os.getenv("PIDOG_MAX_TOKENS", "800"))
# Un résultat d'outil est renvoyé au modèle : 1200 car. ≈ 300 tokens. Sans ce
# plafond, `sys_info` ou `journalctl` font exploser le budget en un seul appel.
MAX_TOOL_CHARS = int(os.getenv("PIDOG_MAX_TOOL_CHARS", "1200"))
TEMPERATURE = 0.25
RETRY_MAX = llm.RETRY_MAX
RETRY_MAX_WAIT = llm.RETRY_MAX_WAIT

# Entrée vocale (--listen) : mêmes garde-fous que le stream. Une erreur de
# transcription ne doit pas pouvoir lancer un shell ou arrêter un service.
VOICE_TOOL_NAMES = {name.strip() for name in os.getenv(
    "PIDOG_VOICE_TOOLS",
    "robot_state,memory_search,sys_info,sys_services,weather,self_info,"
    "robot_vision,robot_faces,tv_display,radio_control,set_voice",
).split(",") if name.strip()}
VOICE_TOOLS = [t for t in tools.TOOLS
               if t["function"]["name"] in VOICE_TOOL_NAMES]

MIC_RATE = 16000
VOSK_MODEL_DIR = os.getenv(
    "VOSK_MODEL_DIR", os.path.join(BASE, "models", "vosk-model-small-fr-0.22"))
_VOSK_MODEL = None

# Empreinte du préfixe stable (prompt système + schémas d'outils). Groq, Gemini
# et OpenRouter cachent automatiquement un préfixe **identique** : si cette
# empreinte change d'un tour à l'autre, le cache ne peut pas mordre. Elle est
# loguée en debug pour vérifier, et le préfixe doit rester en tête de requête.
_PREFIX_SHA = hashlib.sha256(
    (SYSTEM_PROMPT + json.dumps(tools.TOOLS, sort_keys=True,
                                ensure_ascii=False)).encode()
).hexdigest()[:12]


def _budget(messages) -> str:
    chars = sum(len(str(m.get("content") or "")) for m in messages)
    tools_chars = len(json.dumps(tools.TOOLS, ensure_ascii=False))
    return (f"messages={len(messages)} chars={chars} "
            f"tools={len(tools.TOOLS)}={tools_chars} car "
            f"≈ {(chars + tools_chars) // 4} tokens")


def llm_stream(messages, model=None, tools_enabled=True, tools_def=None,
               max_tokens=None):
    """Événements normalisés, routés pour la tâche « agent ».

    ``model`` peut forcer un fournisseur : ``gemini/gemini-3.5-flash-lite``,
    ``openrouter/…`` ou ``groq/qwen/qwen3.8-27b``. ``tools_def`` permet de
    restreindre les outils (entrée vocale). ``max_tokens`` élargit le budget de
    sortie pour une histoire.
    """
    debug_log("LLM_REQUEST", f"prefix={_PREFIX_SHA} {_budget(messages)}")
    debug_log("LLM_CHAIN",
              " → ".join(t.label for t in llm.chain(model, task="agent")))
    defs = tools_def if tools_def is not None else (
        tools.TOOLS if tools_enabled else None)
    yield from llm.stream(messages, model=model, task="agent",
                          tools=defs,
                          max_tokens=int(max_tokens or MAX_TOKENS),
                          temperature=TEMPERATURE)


# Nom conservé pour les imports existants (tests, scripts externes).
groq_stream = llm_stream


# ---------------------------------------------------------------- contexte ---
def _robot_brief() -> str:
    try:
        import pidog
        state = pidog.service_state()
        if state.get("ready"):
            try:
                volts = pidog.get_pidog().get_battery_voltage()
                return f"prêt ({volts:.2f} V)"
            except Exception:
                return "prêt (tension illisible)"
        return f"{state.get('state')} ({state.get('error') or 'non prêt'})"
    except Exception as exc:
        return f"service non interrogeable ({type(exc).__name__})"


def _git_brief() -> str:
    try:
        import subprocess
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                                cwd=REPO_ROOT, capture_output=True, text=True,
                                timeout=3).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"],
                               cwd=REPO_ROOT, capture_output=True, text=True,
                               timeout=3).stdout.strip()
        return f"{branch or '?'} ({'modifs en cours' if dirty else 'propre'})"
    except Exception:
        return "git indisponible"


_LANG_NAMES = {"fr": "français", "en": "anglais", "es": "espagnol"}


def _reply_language(user_text: str) -> str:
    """Langue de la réponse = langue employée par Camille (détection locale).

    Déterministe : on ne dépend pas du modèle pour respecter la consigne, on
    l'ajoute explicitement au contexte.
    """
    try:
        import voice as _voice
        return _voice.detect_lang(user_text, default="fr")
    except Exception:
        return "fr"


def build_context(user_text: str) -> str:
    now = datetime.datetime.now()
    days = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi",
            "dimanche"]
    parts = [
        f"Date : {now.strftime('%Y-%m-%d %H:%M')} ({days[now.weekday()]})",
        f"Répertoire : {os.getcwd()}",
        f"Dépôt ~/pidog : {_git_brief()}",
        f"Robot : {_robot_brief()}",
        f"Profil (résumé) : {memory.memory_profile() or '—'}",
    ]
    lang = _reply_language(user_text)
    if lang != "fr":
        parts.insert(0, f"LANGUE : Camille a écrit en {_LANG_NAMES[lang]} — "
                        f"réponds en {_LANG_NAMES[lang]}.")
    return ("[CONTEXTE ACTUEL — résumé automatique, PAS une mesure]\n"
            + "\n".join(parts)
            + "\nToute valeur demandée (température, RAM, service, tension, "
              "posture, logs) doit être lue via un outil pendant ce tour. "
              "Utilise memory_search pour les détails de mémoire.")


# --------------------------------------------------------------- historique --
def _trim_history(history, max_messages: int = 12, max_chars: int = 6000):
    history[:] = history[-max_messages:]
    total = sum(len(str(m.get("content") or "")) for m in history)
    while len(history) > 2 and total > max_chars:
        total -= len(str(history[0].get("content") or ""))
        history.pop(0)


def _tool_content(result: dict, budget: int = MAX_TOOL_CHARS) -> str:
    """Sérialise un résultat d'outil dans le budget TPM (≈300 tokens).

    On réduit d'abord les plus grosses valeurs (chaînes, puis listes/dicts)
    pour garder un JSON valide et les champs structurés (ok, temp_c, count…).
    """
    def dump(value) -> str:
        return json.dumps(value, ensure_ascii=False)

    blob = dump(result)
    if len(blob) <= budget:
        return blob
    slim = dict(result)
    for _ in range(12):
        blob = dump(slim)
        if len(blob) <= budget:
            return blob
        key = max(slim, key=lambda k: len(dump(slim[k])), default=None)
        if key is None:
            break
        value = slim[key]
        if isinstance(value, str):
            overflow = len(blob) - budget + 40
            keep = max(80, len(value) - overflow)
            slim[key] = value[:keep] + f"… (+{len(value) - keep} car.)"
        elif isinstance(value, list) and value:
            slim[key] = value[:-1] or "…"
        elif isinstance(value, dict):
            slim[key] = dump(value)[:160] + "…"
        else:
            slim[key] = "…"
    return dump(slim)[:budget]


def _summarize_result(result: dict) -> str:
    if not isinstance(result, dict):
        return str(result)[:120]
    if result.get("ok"):
        for key in ("result", "active", "count", "temp_c", "removed", "info"):
            if key in result:
                value = result[key]
                return str(value)[:160]
        return "ok"
    return "échec : " + str(result.get("error"))[:160]


def _looks_degenerate(text: str) -> bool:
    """Détecte une sortie de modèle dégénérée (répétitions, ponctuation seule).

    Évite de faire bavarder le TTS pendant des minutes sur un délire de points.
    """
    if not text:
        return True
    stripped = text.strip()
    if len(stripped) < 3:
        return True
    # Proportion de caractères « utiles » (lettres/chiffres).
    letters = sum(1 for ch in stripped if ch.isalnum())
    if letters / len(stripped) < 0.45:
        return True
    # Répétition : très peu de mots distincts sur un texte long.
    words = stripped.split()
    if len(words) >= 25:
        unique = len(set(w.lower() for w in words))
        if unique / len(words) < 0.15:
            return True
    return False


def _speak(text: str) -> None:
    """Prononce la réponse si --voice est actif (jamais bloquant)."""
    if VOICE_OUT is None or not text:
        return
    if _looks_degenerate(text):
        debug_log("VOICE_SKIP", f"sortie dégénérée ignorée ({len(text)} car.)")
        return
    try:
        VOICE_OUT.speak(text)
    except Exception as exc:  # la voix ne doit jamais casser un tour
        debug_log("VOICE_ERROR", f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------ voix locale ----
# Phrases reconnues sans passer par le LLM : « prends ta voix d'homme », etc.
_VOICE_HINTS = {
    "glados": ("naturelle", "naturel", "normale", "normal", "glados", "chien"),
    "tom":    ("d'homme", "homme", "masculine", "masculin", "grave"),
    "siwis":  ("de femme", "femme", "humaine", "humain", "feminine",
               "féminine", "douce"),
    "espeak": ("de robot", "robot", "robotique", "métallique", "metallique",
               "rapide", "fast", "vite", "accélér", "acceler"),
}
_VOICE_VERB = re.compile(
    r"\b(prends?|passe|change|mets?|utilise|adopte|reprends?|mode|"
    r"ta voix|une voix|voix)\b", re.I)


def _voice_intent(text: str) -> str | None:
    """Détecte « prends ta voix de femme » -> 'siwis'. Sinon None."""
    low = (text or "").lower()
    if not low or not _VOICE_VERB.search(low):
        return None
    for profile, hints in _VOICE_HINTS.items():
        for hint in hints:
            if hint in low:
                return profile
    return None


# ------------------------------------------------------------- radio locale --
def _radio_payload(text: str) -> dict | None:
    """Détecte une demande radio (« mets une radio jazz »). Sinon None."""
    try:
        import radio as radio_mod
    except Exception:
        return None
    low = (text or "").strip()
    if not low:
        return None
    if radio_mod.stop_intent(low):
        return {"action": "stop"}
    key = radio_mod.resolve(low)
    if key:
        return {"action": "play", "station": key}
    return None


def _apply_radio(payload: dict, history) -> None:
    """Lance ou coupe la radio (une seule à la fois)."""
    try:
        import radio as radio_mod
    except Exception as exc:
        print(_color(f"  radio indisponible : {exc}", C_DIM))
        return
    print(_color(f"  ⤷ radio {payload}", C_DIM))
    if payload["action"] == "stop":
        result = radio_mod.stop()
        reply = f"Radio coupée ({result.get('stopped')})."
    else:
        result = radio_mod.play(payload["station"])
        reply = (f"{result['station']} en route." if result.get("ok")
                 else f"Radio impossible : {result.get('error')}")
    print(_color(f"  {reply}", C_DIM))
    history.append({"role": "user", "content": f"radio ({payload['action']})"})
    history.append({"role": "assistant", "content": reply})
    _speak(reply)


def _apply_voice_intent(profile: str, history) -> None:
    """Applique le profil détecté et confirme à l'oral."""
    if VOICE_OUT is None:
        print("voix non chargée : relance avec `pidog agent cli --voice`.")
        return
    resolved = VOICE_OUT.set_profile(profile)
    if not resolved:
        return
    reply = f"Entendu, je passe à la {VOICE_OUT.voice_label()}."
    print(_color(reply, C_DIM))
    history.append({"role": "user", "content": f"change de voix ({profile})"})
    history.append({"role": "assistant", "content": reply})
    VOICE_OUT.speak(reply)


# -------------------------------------------------------- affichage local ----
# Certaines demandes d'affichage sont traitées directement (sans LLM) pour être
# fiables et instantanées : montrer une image, la caméra, ou effacer l'écran.
_TV_NEEDS_LLM = ("recette", "comment", "pourquoi", "explique", "raconte",
                 "c'est quoi", "qu'est-ce", "qui est", "histoire", "programme",
                 "etapes", "étapes", "methode", "méthode", "resume", "résume",
                 "definis", "définis", "calcule", "traduis")
_RE_TV_CLEAR = re.compile(
    r"(efface|enl[eè]ve|vide|nettoie)\b.*\b([eé]cran|tv|t[ée]l[ée]|affichage)"
    r"|([eé]cran)\s+noir", re.I)
_RE_TV_CAM = re.compile(
    r"(affiche|montre|mets|fait voir)[\s\-]*(moi\s+)?(ce que tu vois|"
    r"ce que tu regardes|ce que tu captes|ce que tu aper[cç]ois|la cam[ée]ra|"
    r"la vue|ton champ de vision)", re.I)
_RE_TV_LIVE = re.compile(
    r"(affiche|montre|mets|fait voir)[\s\-]*(moi\s+)?(en direct|le direct|"
    r"en temps r[ée]el|la vid[ée]o)", re.I)
_RE_TV_SHOW = re.compile(
    r"^\s*(affiche|montre|mets|fait voir)[\s\-]*(moi\s+)?"
    r"(une image de\s+|une photo de\s+|une image\s+|une photo\s+|"
    r"l'image de\s+|la photo de\s+)?"
    r"(.+?)"
    r"(\s+(sur l'[eé]cran|sur la t[ée]l[ée]|sur la tv|à l'[eé]cran|sur l tv))?"
    r"\s*[.!?]?\s*$", re.I)
# « une photo de goldorak », « l'image de la tour eiffel » (sans verbe).
_RE_TV_BARE = re.compile(
    r"^\s*(?:une?\s+|la\s+|le\s+|les\s+|des\s+|l'|d'|du\s+)?"
    r"(?:photo|image|illustration|picture|vue|portrait)\s+"
    r"(?:de\s+|du\s+|d'|des\s+|la\s+|le\s+|l')?(.+?)"
    r"(?:\s+(?:sur l'[eé]cran|sur la t[ée]l[ée]|sur la tv|à l'[eé]cran))?"
    r"\s*[.!?]?\s*$", re.I)


def _norm_fr(text: str) -> str:
    """Normalise apostrophes et élisions : « l image » → « l'image »."""
    out = (text or "").strip().replace("’", "'").replace("`", "'")
    out = re.sub(r"\b([ld])\s+(?=(?:image|photo|illustration|vue|portrait|"
                 r"écran|ecran))", r"\1'", out, flags=re.I)
    return out


def _tv_intent(text: str) -> dict | None:
    """Détecte une demande d'affichage. Renvoie l'appel tv_display ou None."""
    low = _norm_fr(text)
    if not low:
        return None
    if _RE_TV_CLEAR.search(low):
        return {"mode": "clear"}
    if _RE_TV_CAM.search(low):
        return {"mode": "camera"}
    if _RE_TV_LIVE.search(low):
        return {"mode": "camera_live", "seconds": 15}
    match = _RE_TV_SHOW.match(low)
    subject = ""
    if match:
        subject = (match.group(4) or "").strip(" .!?«»\"'")
    else:
        bare = _RE_TV_BARE.match(low)
        if bare:
            subject = (bare.group(1) or "").strip(" .!?«»\"'")
    if not subject:
        return None
    # Les contenus rédigés (recettes, explications) passent par le LLM.
    if any(hint in subject.lower() for hint in _TV_NEEDS_LLM):
        return None
    return {"mode": "image", "query": subject}


_RE_TV_TEXT = re.compile(
    r"^\s*(affiche|montre|mets|fait voir|explique|dis|raconte|r[ée]dige|"
    r"[ée]cris|pr[ée]pare)[\s\-]*(moi\s+)?(.+?)"
    r"(\s+(sur l'[eé]cran|sur la t[ée]l[ée]|sur la tv|à l'[eé]cran))?"
    r"\s*[.!?]?\s*$", re.I)
_EXPLICIT_SHOW = re.compile(r"^\s*(affiche|montre|mets|fait voir)\b", re.I)
_SCREEN_CUE = re.compile(r"(sur l'[eé]cran|sur la t[ée]l[ée]|sur la tv|"
                         r"à l'[eé]cran)", re.I)


def _tv_text_intent(text: str) -> str | None:
    """Demande d'afficher un contenu rédigé (recette, explication) ?

    Renvoie le sujet à afficher, ou None. Le contenu est produit par le LLM
    (avec ses outils), puis affiché automatiquement sur l'écran.
    """
    low = _norm_fr(text)
    if not low:
        return None
    match = _RE_TV_TEXT.match(low)
    if not match:
        return None
    subject = (match.group(3) or "").strip(" .!?«»\"'")
    if not subject:
        return None
    if not any(hint in subject.lower() for hint in _TV_NEEDS_LLM):
        return None
    # Il faut une intention d'affichage explicite (verbe ou « sur l'écran »).
    if _EXPLICIT_SHOW.match(low) or _SCREEN_CUE.search(low):
        return subject
    return None


def _show_text_content(subject: str, content: str) -> None:
    """Affiche le contenu rédigé sur l'écran (mode texte)."""
    if not content:
        return
    title = subject[:80]
    result = tools.execute_tool("tv_display", {
        "mode": "text", "title": title, "text": content})
    print(_color(f"  ⤷ tv_display(text: {title!r})", C_DIM))
    if not result.get("ok"):
        print(_color(f"  affichage impossible : {result.get('error')}", C_DIM))
        return
    _speak("C'est affiché à l'écran.")


def _apply_tv_intent(action: dict, history) -> None:
    """Exécute directement l'affichage demandé (image, caméra, écran noir)."""
    mode = action.get("mode")
    print(_color(f"  ⤷ tv_display({action})", C_DIM))
    result = tools.execute_tool("tv_display", action)
    ok = result.get("ok")
    if mode == "clear":
        reply = "Écran nettoyé." if ok else f"Impossible d'effacer : {result.get('error')}"
    elif mode == "camera":
        reply = ("Voilà ce que je vois, projeté sur l'écran." if ok
                 else f"Caméra indisponible : {result.get('error')}")
    elif mode == "camera_live":
        frames = result.get("frames", 0)
        reply = (f"Aperçu direct affiché ({frames} images)." if ok
                 else f"Caméra indisponible : {result.get('error')}")
    else:
        title = result.get("title") or action.get("query")
        reply = (f"C'est affiché : {title}." if ok
                 else f"Je n'ai pas trouvé d'image ({result.get('error')}).")
    print(_color(f"  {reply}", C_DIM))
    history.append({"role": "user", "content": action.get("query") or
                    f"affiche ({mode})"})
    history.append({"role": "assistant", "content": reply})
    _speak(reply)


# --------------------------------------------------------------- entrée voix --
def _ensure_voice(sink=None, profile=None):
    """Crée la sortie vocale à la demande (--voice, /voice, /say, --listen)."""
    global VOICE_OUT
    if VOICE_OUT is None:
        from voice import VoiceOutput
        VOICE_OUT = VoiceOutput(sink=sink, profile=profile)
        if profile:
            VOICE_OUT.set_profile(profile)
        VOICE_OUT.prepare_output()
        # Permet au modèle de changer de voix lui-même (outil set_voice),
        # utile pour donner une voix différente à chaque personnage.
        try:
            tools.register_voice_setter(VOICE_OUT.set_profile)
        except Exception:
            pass
    return VOICE_OUT


def _flip_key() -> str:
    return os.getenv("PIDOG_FLIP_ADDR", aio.DEFAULT_FLIP_ADDR) \
        .lower().replace(":", "_")


def _real_sources() -> list[dict]:
    return [s for s in aio.list_sources() if not s["name"].endswith(".monitor")]


def _resolve_mic(preferred: str | None = None) -> dict | None:
    """Choisit une entrée : explicite, autre BT (casque), filaire, puis Flip."""
    want = (preferred or os.getenv("PIDOG_MIC") or "").strip()
    sources = _real_sources()
    if want:
        node = aio.find_node(sources, want)
        if node:
            return node
    flip = _flip_key()
    # 1) Un autre micro Bluetooth (casque) laisse la Flip en A2DP.
    for node in sources:
        if (node["name"].startswith(("bluez_input", "bluez_source"))
                and flip not in node["name"].lower()):
            return node
    # 2) Micro filaire / USB.
    for node in sources:
        if not node["name"].startswith("bluez_"):
            return node
    # 3) Micro de la Flip (impose HFP).
    for node in sources:
        if flip in node["name"].lower():
            return node
    return None


def _activate_other_bt_mic() -> dict | None:
    """Bascule une autre carte BT en HFP pour récupérer son micro."""
    flip_card = f"bluez_card.{_flip_key()}"
    for card in aio.list_cards():
        if card == flip_card or not card.startswith("bluez_card."):
            continue
        if aio.set_card_profile(card, aio.HFP_PROFILES):
            time.sleep(1.0)
            node = _resolve_mic()
            if node:
                return node
    return None


def _vosk_transcribe(pcm: bytes, rate: int) -> str:
    global _VOSK_MODEL
    try:
        from vosk import Model, KaldiRecognizer
    except Exception as exc:
        debug_log("STT_ERROR", f"vosk: {exc}")
        return ""
    if _VOSK_MODEL is None:
        if not os.path.isdir(VOSK_MODEL_DIR):
            debug_log("STT_ERROR", f"modèle absent: {VOSK_MODEL_DIR}")
            return ""
        print(_color(f"Vosk : chargement de {VOSK_MODEL_DIR}…", C_DIM),
              flush=True)
        _VOSK_MODEL = Model(VOSK_MODEL_DIR)
    rec = KaldiRecognizer(_VOSK_MODEL, rate)
    rec.AcceptWaveform(pcm)
    try:
        return (json.loads(rec.FinalResult()).get("text") or "").strip()
    except Exception:
        return ""


def _transcribe(pcm: bytes, rate: int = MIC_RATE) -> str:
    if not pcm:
        return ""
    if stt_mod.backend() == "groq" and stt_mod.whisper_ready():
        text = stt_mod.transcribe_groq(pcm, rate=rate)
        if text:
            return text.strip()
    return _vosk_transcribe(pcm, rate)


def _calibrate_mic(source: str, rate: int = MIC_RATE) -> float:
    """Estime le seuil de silence depuis le bruit ambiant (~0,5 s).

    Un micro Bluetooth (HFP) est souvent plus faible qu'un micro USB : un seuil
    fixe coupe la parole. On mesure donc le fond et on se place au-dessus.
    """
    try:
        proc = aio.start_parec(source, rate, 1)
    except Exception:
        return 350.0
    levels = []
    try:
        for _ in range(2):
            data = proc.stdout.read(int(rate * 2 * 0.25))  # 250 ms
            if data:
                levels.append(aio.rms(data))
    except Exception:
        pass
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    noise = max(levels) if levels else 0.0
    return max(220.0, noise * 3.0)


def _record_voice(state: dict) -> str:
    """Push-to-talk : enregistre jusqu'au silence puis transcrit."""
    mic = state.get("mic") or _resolve_mic()
    if mic is None:
        mic = _activate_other_bt_mic()
    if mic is None:
        # Dernier recours : la Flip elle-même, en HFP, juste pour le micro.
        flip_card = f"bluez_card.{_flip_key()}"
        if flip_card in aio.list_cards():
            aio.set_card_profile(flip_card, aio.HFP_PROFILES)
            time.sleep(1.0)
            mic = _resolve_mic()
    if mic is None:
        print(_color("aucun micro disponible — branche un micro USB ou "
                     "active un casque Bluetooth.", C_YELLOW))
        return ""

    name = mic["name"]
    card = aio.card_for_source(name)
    if card:
        profile = aio.active_profile(card)
        if profile and not profile.startswith(("headset", "handsfree")):
            # Un micro BT n'existe qu'en HFP : on bascule juste pour écouter.
            aio.set_card_profile(card, aio.HFP_PROFILES)
            aio.wait_source(name, timeout=5)

    print(_color(f"🎙  écoute ({mic['desc'] or name}) — parle, "
                 "arrêt au silence…", C_CYAN), flush=True)
    # Réglages de la détection de fin de parole (voir .env) : un silence plus
    # long évite de couper Camille au milieu d'une hésitation.
    try:
        silence_sec = float(os.getenv("PIDOG_MIC_SILENCE_SEC", "1.3"))
    except ValueError:
        silence_sec = 1.3
    try:
        max_sec = float(os.getenv("PIDOG_MIC_MAX_SEC", "20"))
    except ValueError:
        max_sec = 20.0
    try:
        threshold = float(os.getenv("PIDOG_MIC_THRESHOLD", "0"))
    except ValueError:
        threshold = 0.0
    if threshold <= 0:
        threshold = _calibrate_mic(name, MIC_RATE)
        print(_color(f"  seuil micro auto : {threshold:.0f}", C_DIM), flush=True)
    pcm = aio.record(name, rate=MIC_RATE, max_sec=max_sec,
                     silence_sec=silence_sec, threshold=threshold)
    if not pcm:
        print(_color("  (rien entendu)", C_DIM), flush=True)
        return ""
    text = _transcribe(pcm, MIC_RATE)
    if text:
        print(_color(f"  [voix] {text}", C_DIM), flush=True)
    else:
        print(_color("  (transcription vide)", C_DIM), flush=True)
    return text


# ------------------------------------------------------------- boucle agent --
def run_turn(user_text, history, model=None, stream=True, voice_input=False):
    """Un tour complet : LLM ⇄ outils, avec streaming de la réponse finale.

    ``voice_input`` restreint les outils (une erreur de transcription ne doit
    pas pouvoir lancer un shell ou arrêter un service).
    """
    last_round_text = ""
    tool_def = VOICE_TOOLS if voice_input else tools.TOOLS
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "system", "content": build_context(user_text)},
        *history[-10:],
        {"role": "user", "content": user_text},
    ]
    printed: list[str] = []

    for round_index in range(1, MAX_ROUNDS + 1):
        calls = []
        text = []
        finish_reason = None
        if not stream:
            # Repli non-streaming : même politique de bascule entre providers.
            debug_log("LLM_REQUEST", f"prefix={_PREFIX_SHA} {_budget(messages)} (no-stream)")
            data, error = llm.complete(messages, model=model or MODEL,
                                       task="agent",
                                       tools=tool_def,
                                       max_tokens=MAX_TOKENS,
                                       temperature=TEMPERATURE)
            if error:
                print(_color(f"[erreur] {error}", C_RED))
                return
            try:
                choice = data["choices"][0]
                message = choice["message"]
            except Exception as exc:
                print(_color(f"[erreur] réponse inattendue : {exc}", C_RED))
                return
            finish_reason = choice.get("finish_reason")
            if message.get("content"):
                text.append(message["content"])
                sys.stdout.write(message["content"])
                sys.stdout.flush()
            for call in message.get("tool_calls") or []:
                calls.append({"id": call["id"],
                              "name": call["function"]["name"],
                              "arguments": call["function"]["arguments"]})
        else:
            for kind, payload in groq_stream(messages, model=model,
                                             tools_def=tool_def):
                if kind == "text":
                    # On retire les \r pour éviter d'écraser le début de ligne
                    # (surtout sur Termux/Android où le terminal peut les traiter différemment)
                    sys.stdout.write(payload.replace("\r", ""))
                    sys.stdout.flush()
                    text.append(payload)
                elif kind == "tool_calls":
                    calls = payload
                elif kind == "finish":
                    finish_reason = payload
                elif kind == "usage":
                    _log_usage(payload)
                elif kind == "info":
                    sys.stdout.write("\n")
                    print(_color(f"[info] {payload}", C_YELLOW), flush=True)
                elif kind == "error":
                    sys.stdout.write("\n")
                    print(_color(f"[erreur] {payload}", C_RED))
                    return

        if text:
            round_text = "".join(text)
            printed.append(round_text)
            last_round_text = round_text
        if not calls:
            break

        # Trace assistant (tool_calls) puis exécution séquentielle.
        messages.append({
            "role": "assistant",
            "content": "".join(text) or "",
            "tool_calls": [
                {
                    "id": call["id"] or f"call_{i}",
                    "type": "function",
                    "function": {"name": call["name"],
                                 "arguments": call["arguments"] or "{}"},
                    # Gemini exige de renvoyer la signature de raisonnement
                    # qu'il a fournie ; les autres fournisseurs l'ignorent.
                    **({"extra_content": call["extra"]}
                       if call.get("extra") else {}),
                }
                for i, call in enumerate(calls)
            ],
        })
        if text:
            sys.stdout.write("\n")
            sys.stdout.flush()

        for call in calls:
            pretty = _color(
                f"  ⤷ {call['name']}({call['arguments'][:120]})", C_DIM)
            print(pretty)
            debug_log("TOOL_CALL", f"{call['name']} {call['arguments'][:400]}")
            started = time.time()
            result = tools.execute_tool(call["name"], call["arguments"])
            elapsed = (time.time() - started) * 1000
            summary = _summarize_result(result)
            mark = _color("✓", C_GREEN) if result.get("ok") else _color("✗", C_RED)
            print(_color(f"  {mark} {summary} ({elapsed:.0f} ms)", C_DIM))
            debug_log("TOOL_RESULT", json.dumps(result, ensure_ascii=False)[:800])
            messages.append({
                "role": "tool",
                "tool_call_id": call["id"] or f"call_{calls.index(call)}",
                "content": _tool_content(result),
            })
    else:
        print(_color(f"[info] {MAX_ROUNDS} allers-retours d'outils atteints — "
                     "je m'arrête là.", C_YELLOW))

    final = "".join(printed).strip()
    if not final:
        if finish_reason == "length":
            print(_color(f"[info] budget de sortie épuisé ({MAX_TOKENS} tokens) "
                         "avant la réponse — reformule ou augmente "
                         "PIDOG_MAX_TOKENS.", C_YELLOW))
        else:
            print(_color("[info] réponse vide du modèle.", C_YELLOW))
    elif stream:
        print()
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": final[:2000]})
    _trim_history(history)
    memory._maybe_snapshot()  # noqa: SLF001 — export JSON opportuniste
    # Voix : on lit la dernière prise de parole, pas les « je vérifie » des
    # tours d'outils intermédiaires.
    _speak(last_round_text or final)
    return final


# ------------------------------------------------------------- commandes -----
HELP = """\
Commandes de session :
  /state              état robot + services
  /actions            catalogue d'actions physiques
  /mem <texte>        recherche mémoire (retrieval scoré)
  /web <requête>      recherche Internet (DuckDuckGo)
  /run <code python>  exécute un script Python dans ~/pidog
  /remember k = v     ajoute un fait durable
  /forget <clé>       désactive une entrée
  /stats              stats mémoire + modèle courant
  /model [nom]        affiche/change le modèle
  /voice [profil]     voix : rapide (espeak, défaut) | glados | homme |
                      femme | en | es (sans arg : on/off)
  /listen [on|off]    active/coupe l'écoute micro (Entrée à vide = parler)
  /mic [nom]          affiche/choisit le micro (nom pactl ou description)
  /say <texte>        prononce un texte tout de suite
  /tv [sujet]         écran HDMI : image d'un sujet, « camera », « live »,
                      « clear », ou sans arg = état de l'écran
  /radio [station]    radio : fip, « jazz », « rap », « pour danser », nova,
                      france inter/info… · « stop » coupe · sans arg = état
  /who                qui est devant la caméra (visages connus)
  /faces              personnes enregistrées (reconnaissance locale)
  /reset              vide l'historique de conversation
  /debug              bascule la trace détaillée
  /quit               quitter
Tout le reste est envoyé à l'agent (qui peut utiliser ses outils)."""


def handle_command(line: str, history, state: dict) -> bool:
    """Retourne False quand il faut quitter."""
    cmd, _, arg = line[1:].partition(" ")
    cmd, arg = cmd.strip().lower(), arg.strip()

    if cmd in ("quit", "q", "exit"):
        return False
    if cmd in ("help", "h", "?"):
        print(HELP)
    elif cmd == "state":
        print(json.dumps(tools.execute_tool("robot_state", {}),
                         ensure_ascii=False, indent=2))
        print(json.dumps(tools.execute_tool("sys_services", {}),
                         ensure_ascii=False, indent=2))
    elif cmd == "actions":
        print(tools.execute_tool("robot_actions", {}))
    elif cmd == "mem":
        rows = memory.memory_search(arg)
        if not rows:
            print("(rien trouvé)")
        for row in rows:
            print(f"  {row['key']:22} {row['value']}  "
                  f"[{str(row['updated_at'])[:16]}]")
    elif cmd == "web":
        print(json.dumps(tools.execute_tool("web_search", {"query": arg}),
                         ensure_ascii=False, indent=2))
    elif cmd in ("run", "python", "py"):
        print(json.dumps(tools.execute_tool("run_python", {"code": arg}),
                         ensure_ascii=False, indent=2))
    elif cmd in ("remember", "add"):
        key, _, value = arg.partition("=")
        if not value:
            print("usage : /remember clé = valeur")
        else:
            memory.memory_add(key.strip(), value.strip())
            print("noté.")
    elif cmd == "forget":
        print(f"{memory.memory_forget(arg)} entrée(s) désactivée(s).")
    elif cmd == "stats":
        print(json.dumps(memory.memory_stats(), ensure_ascii=False, indent=2))
        cache = llm.cache_stats()
        print(f"modèle : {state['model']}  |  outils : {len(tools.TOOLS)}  |  "
              f"historique : {len(history)} messages")
        print(f"llm    : {cache['calls']} appels, "
              f"{cache['prompt_tokens']} tok entrée, "
              f"{cache['completion_tokens']} tok sortie, "
              f"cache {cache['cache_hit_pct']} % "
              f"({cache['cached_tokens']} tok), "
              f"{cache['fallbacks']} bascules")
        for label, row in cache["by_target"].items():
            hit = (f"{100 * row['cached'] / row['prompt']:.0f} %"
                   if row["prompt"] else "—")
            print(f"  {label:38} {row['calls']:>3} appels  "
                  f"{row['prompt']:>7} tok  cache {hit}")
        print("chaîne : " + " → ".join(t.label for t in llm.chain(state['model'])))
    elif cmd == "model":
        if arg:
            state["model"] = arg
            print(f"modèle → {arg}")
        else:
            print(state["model"])
    elif cmd == "voice":
        v = _ensure_voice()
        if arg in ("on", "off"):
            v.set_enabled(arg == "on")
            print(f"voix {'ON' if v.enabled else 'OFF'} → {v.describe()}")
        elif arg:
            resolved = None
            try:
                resolved = v.set_profile(arg)
            except Exception as exc:
                print(f"[voix] {exc}")
            if resolved:
                print(f"voix → {v.voice_label()} ({resolved})")
                v.speak(f"Très bien, je prends ma {v.voice_label()}.", wait=True)
            else:
                print("profil inconnu. Dispo : glados, tom, siwis, espeak "
                      "(ou on/off).")
        else:
            v.set_enabled(not v.enabled)
            print(f"voix {'ON' if v.enabled else 'OFF'} → {v.describe()}")
    elif cmd == "listen":
        if arg in ("on", "off"):
            state["listen"] = arg == "on"
        else:
            state["listen"] = not state.get("listen")
        if state["listen"]:
            _ensure_voice()
            mic = state.get("mic") or _resolve_mic()
            print(f"écoute ON — Entrée à vide pour parler"
                  f" ({mic['desc'] if mic else 'aucun micro'}).")
        else:
            print("écoute OFF.")
    elif cmd == "mic":
        if not arg:
            mic = state.get("mic") or _resolve_mic()
            if mic:
                print(f"micro : {mic['desc'] or mic['name']} ({mic['name']})")
            else:
                print("micro : aucun")
        else:
            node = aio.find_node(_real_sources(), arg)
            if node:
                state["mic"] = node
                print(f"micro → {node['desc'] or node['name']} ({node['name']})")
            else:
                print(f"micro introuvable : {arg}")
    elif cmd == "say":
        if not arg:
            print("usage : /say <texte>")
        else:
            _ensure_voice().speak(arg)
    elif cmd in ("tv", "ecran", "écran", "screen"):
        low = arg.strip().lower()
        if not arg:
            print(json.dumps(tools.execute_tool("tv_display", {"mode": "status"}),
                             ensure_ascii=False))
        elif low in ("clear", "efface", "off"):
            print(tools.execute_tool("tv_display", {"mode": "clear"}))
        elif low in ("camera", "cam", "live", "direct"):
            mode = "camera_live" if low in ("live", "direct") else "camera"
            print(tools.execute_tool("tv_display", {"mode": mode}))
        else:
            print(tools.execute_tool("tv_display",
                                     {"mode": "image", "query": arg}))
    elif cmd in ("who", "visage", "reconnais"):
        result = tools.execute_tool("robot_faces", {"action": "who"})
        if not result.get("ok"):
            print(f"échec : {result.get('error')}")
        elif not result.get("count"):
            print("Aucun visage détecté.")
        else:
            for face in result.get("faces", []):
                if face.get("known"):
                    print(f"  {face['name']} (score {face['score']:.3f}, "
                          f"marge {face.get('margin', 0):.3f})")
                else:
                    guess = face.get("guess")
                    extra = (f" — ressemble à {guess} "
                             f"({face['score']:.3f})" if guess else "")
                    print(f"  inconnu{extra}")
    elif cmd == "faces":
        result = tools.execute_tool("robot_faces", {"action": "list"})
        rows = result.get("people") or []
        if not rows:
            print("Aucune personne enregistrée. "
                  "Enrôle avec `python3 faces.py enroll <prénom>`.")
        for row in rows:
            print(f"  {row['name']} — {row['samples']} empreinte(s), "
                  f"maj {str(row['updated_at'])[:16]}")
    elif cmd in ("radio", "musique"):
        try:
            import radio as radio_mod
        except Exception as exc:
            print(f"radio indisponible : {exc}")
        else:
            low = arg.strip().lower()
            if not arg:
                print(radio_mod.describe())
            elif low in ("stop", "off", "coupe", "arrête", "arrete", "0"):
                print(radio_mod.stop())
            else:
                result = radio_mod.play(arg)
                print(result)
                if result.get("ok"):
                    print(f"  → {result['station']} ({result['player']})")
    elif cmd == "reset":
        history.clear()
        print("historique vidé.")
    elif cmd == "debug":
        global DEBUG
        DEBUG = not DEBUG
        print(f"debug {'ON' if DEBUG else 'OFF'}")
    else:
        print(f"commande inconnue : /{cmd} ( /help )")
    return True


# ------------------------------------------------------------------- main ----
def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="pidog agent cli",
        description="PiDog CLI — agent de dev avec fonction calling.",
    )
    parser.add_argument("--debug", "-d", action="store_true",
                        help="trace LLM + outils dans debug_trace.log")
    parser.add_argument("--model", "-m", default=None,
                        help="modèle de départ (défaut : LLM_MODEL_CLI). "
                             "Préfixe possible : gemini/…, allam/…, "
                             "openrouter/… pour forcer un fournisseur")
    parser.add_argument("--no-stream", action="store_true",
                        help="réponse non streamée (diagnostic)")
    parser.add_argument("--voice", "-v", action="store_true",
                        help="prononce les réponses (JBL Flip 4 si connectée, "
                             "sinon la sortie audio par défaut)")
    parser.add_argument("--voice-sink", default=None,
                        help="force un sink audio (nom pactl ou morceau de "
                             "description, ex. « Flip 4 »)")
    parser.add_argument("--voice-profile", default=None,
                        help="profil de voix : glados | tom | siwis | espeak")
    parser.add_argument("--listen", action="store_true",
                        help="entrée vocale : Entrée à vide pour parler "
                             "(implique --voice)")
    parser.add_argument("--mic", default=None,
                        help="force le micro (nom pactl ou description)")
    args, _unknown = parser.parse_known_args(argv)
    return args


def main(argv=None) -> int:
    global DEBUG, VOICE_OUT
    args = parse_args(argv if argv is not None else sys.argv[1:])
    DEBUG = args.debug

    if args.voice or args.listen:
        try:
            _ensure_voice(args.voice_sink, args.voice_profile)
            # Précharge le modèle courant, puis les autres en tâche de fond
            # (commutation de voix instantanée).
            import voice as voice_mod
            # Voix par défaut = espeak (instantané) ; un modèle Piper n'est
            # chargé que si l'utilisateur en a demandé un explicitement.
            if getattr(VOICE_OUT, "engine", "piper") == "piper":
                voice_mod.preload(VOICE_OUT.lang, VOICE_OUT.char)
            voice_mod.preload_all_async()
        except Exception as exc:
            print(_color(f"[voix] indisponible : {exc}", C_RED), flush=True)

    memory.memory_init()
    state = {"model": args.model or MODEL,
             "listen": bool(args.listen),
             "mic": None}
    debug_log("START", f"argv={sys.argv[1:]} cwd={os.getcwd()} model={state['model']}")

    robot = _robot_brief()
    stats = memory.memory_stats()
    print(_color("PiDog CLI — agent de dev", C_CYAN))
    print(f"  modèle : {state['model']}")
    chain = [t.label for t in llm.chain(state["model"]) if t.available()]
    print(f"  chaîne : {' → '.join(chain) if chain else '— (aucune clé)'}")
    print(f"  robot  : {robot}")
    print(f"  mémoire: {stats['active']} faits actifs — {stats['db']}")
    print(f"  outils : {len(tools.TOOLS)} "
          "(robot, mémoire, systemd, shell, code Python, Internet)")
    if VOICE_OUT is not None:
        print(f"  voix   : {VOICE_OUT.describe()}")
    if state["listen"]:
        mic = _resolve_mic(args.mic)
        state["mic"] = mic
        label = mic["desc"] or mic["name"] if mic else "aucun micro"
        if mic is None and args.mic:
            label = f"introuvable ({args.mic})"
        print(f"  micro  : {label} — Entrée à vide pour parler")
    print("  /help pour les commandes, Ctrl+D pour quitter.\n")

    history: list[dict] = []
    while True:
        hint = ("vous (Entrée = parler) › " if state["listen"] else "vous › ")
        try:
            raw = input(_color(hint, C_CYAN)).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAu revoir.")
            break
        voice_input = False
        if not raw:
            if not state["listen"]:
                continue
            raw = _record_voice(state)
            if not raw:
                continue
            voice_input = True
        if raw.startswith("/") and not voice_input:
            if not handle_command(raw, history, state):
                break
            continue
        intent = _voice_intent(raw)
        if intent:
            _apply_voice_intent(intent, history)
            print()
            continue
        radio_payload = _radio_payload(raw)
        if radio_payload:
            _apply_radio(radio_payload, history)
            print()
            continue
        tv_action = _tv_intent(raw)
        if tv_action:
            _apply_tv_intent(tv_action, history)
            print()
            continue
        tv_text = _tv_text_intent(raw)
        try:
            final = run_turn(raw, history, model=state["model"],
                             stream=not args.no_stream, voice_input=voice_input)
            if tv_text:
                _show_text_content(tv_text, final or "")
        except KeyboardInterrupt:
            print(_color("\n[interrompu]", C_YELLOW))
        except Exception as exc:
            debug_log("TURN_ERROR", f"{type(exc).__name__}: {exc}")
            print(_color(f"[erreur] {type(exc).__name__}: {exc}", C_RED))
        print()
    # Sortie franche : le préchargement de fond peut être au milieu d'un appel
    # onnxruntime ; son teardown C++ lèverait un SIGABRT. On quitte sans
    # destructeurs (le daemon et les services restent intacts).
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
