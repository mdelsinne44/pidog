#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Vision PiDog — capture caméra + description par un modèle multimodal.

Pipeline (un seul aller-retour, côté outil « robot_vision ») :

    1. vérifier que le robot est ACTIF (daemon `pidog start` prêt) ;
    2. capturer UNE image avec la caméra CSI (OV5647) ;
    3. reconnaître LOCALEMENT les visages connus (``faces.py`` : YuNet +
       SFace, aucun envoi de photo) — si un proche est reconnu, son prénom
       est ajouté au prompt, sans laisser le modèle cloud deviner ;
    4. l'envoyer à une chaîne de modèles vision (OpenRouter free → Gemini →
       Groq si un modèle vision y est configuré), avec bascule automatique ;
    5. renvoyer une description courte, prête à être parlée ou affichée.

Choix / garde-fous :
  * **Robot inactif = pas de vision.** On ne prend pas de photo « dans le
    vide » : la fonction refuse tant que le daemon n'est pas prêt, pour rester
    cohérent avec l'idée « PiDog regarde quand il est réveillé ».
  * **Gratuit d'abord** : la chaîne par défaut privilégie les modèles
    ``:free`` d'OpenRouter puis le tier gratuit de Gemini. Groq n'expose
    aujourd'hui aucun modèle vision : il est sauté, mais le chemin existe
    (``provider:model`` dans ``PIDOG_VISION_MODELS``) pour le jour où il en
    proposera un.
  * **Bascule multi-fournisseurs** : si un modèle tombe en 429/503/quota ou
    renvoie du vide, on passe au suivant sans redemander une photo.
  * **Reasoning exclu + budget borné** : Nemotron « réfléchit » avant de
    répondre ; sans ``reasoning.exclude`` le ``content`` reste vide et tout le
    budget part dans le raisonnement. On demande un effort bas et on l'exclut
    (uniquement pour OpenRouter : Gemini/Groq refusent ce champ).
  * **Jamais d'exception** : ``describe()`` renvoie toujours un dict
    ``{"ok": bool, ...}`` que l'agent peut lire (même philosophie que tools.py).

Utilisation :
    from vision import describe, robot_active, capture
    result = describe("Est-ce qu'il y a quelqu'un ?")
    print(result["ok"], result.get("seen") or result.get("error"))
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from personal import OWNER

# Bootstrap des chemins (comme tools.py) : sans ça, lancé depuis
# extensions/pidog-agent, `import pidog` peut tomber sur une vieille copie
# installée dans dist-packages au lieu du dépôt (~/pidog/pidog).
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))      # ~/pidog
for _path in (_REPO, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# ------------------------------------------------------------------ constantes
# Chaîne vision par défaut : « provider:model », dans l'ordre d'essai.
# Surchargeable par PIDOG_VISION_MODELS (même format, séparé par virgules).
DEFAULT_VISION_CHAIN = (
    "openrouter:nvidia/nemotron-3.5-super-vl:free",
    "gemini:gemini-3.5-flash-lite",
    "openrouter:dots-studio/dots-3-note-preview:free",
    "gemini:gemini-3.8-flash",
    "openrouter:google/gemma-4-31b-it:free",
)

# URL des fournisseurs (miroirs de llm_providers.py, sans en dépendre).
PROVIDER_URLS = {
    "openrouter": "https://openrouter.ai/api/v1/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
}
PROVIDER_KEYS = {
    "openrouter": ("OPENROUTER_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "groq": ("GROQ_KEY",),
}

CAPTURE_WIDTH = int(os.getenv("PIDOG_VISION_WIDTH", "1024"))
CAPTURE_HEIGHT = int(os.getenv("PIDOG_VISION_HEIGHT", "768"))
CAPTURE_QUALITY = int(os.getenv("PIDOG_VISION_QUALITY", "80"))
CAPTURE_TIMEOUT = float(os.getenv("PIDOG_VISION_CAPTURE_TIMEOUT", "25"))
CONNECT_TIMEOUT = float(os.getenv("PIDOG_VISION_CONNECT_TIMEOUT", "8"))
READ_TIMEOUT = float(os.getenv("PIDOG_VISION_READ_TIMEOUT", "75"))
VISION_MAX_TOKENS = int(os.getenv("PIDOG_VISION_MAX_TOKENS", "700"))
# Échéance murale globale : au-delà, on rend la main avec la dernière erreur.
VISION_DEADLINE = float(os.getenv("PIDOG_VISION_DEADLINE", "90"))
_CAMERA_BINARIES = ("rpicam-still", "libcamera-still")


def _vision_chain() -> List[Tuple[str, str]]:
    """Liste (provider, model) à essayer, depuis l'env ou les défauts."""
    raw = os.getenv("PIDOG_VISION_MODELS", "").strip()
    items = [x.strip() for x in raw.split(",")] if raw else list(
        DEFAULT_VISION_CHAIN)
    chain: List[Tuple[str, str]] = []
    for item in items:
        provider, sep, model = item.partition(":")
        provider = provider.strip().lower()
        model = model.strip()
        if sep and provider in PROVIDER_URLS and model:
            chain.append((provider, model))
        elif item:                        # rétro-compat : modèle OpenRouter nu
            chain.append(("openrouter", item))
    return chain


def _ensure_env() -> None:
    """Charge ``extensions/pidog-agent/.env`` si les clés ne sont pas déjà là.

    Le CLI et le stream chargent déjà le .env ; ce garde-fou sert quand le
    module est lancé seul (``python3 vision.py``) ou par un outil qui n'a pas
    hérité de l'environnement.
    """
    here = Path(__file__).resolve().parent
    envf = here / ".env"
    if not envf.is_file():
        return
    for line in envf.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and not os.getenv(key):
            os.environ[key] = value.strip()


def _provider_key(provider: str) -> Optional[str]:
    for name in PROVIDER_KEYS.get(provider, ()):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return None


def _key_hint(provider: str) -> str:
    return " / ".join(PROVIDER_KEYS.get(provider, ())) or "?"


def robot_active() -> Tuple[bool, str]:
    """(actif, raison) — vrai seulement si le daemon répond ET est prêt."""
    try:
        import pidog
    except Exception as exc:      # robot_hat absent (dev hors Pi), etc.
        return False, f"module pidog indisponible ({type(exc).__name__}: {exc})"
    try:
        state = pidog.service_state()
    except Exception as exc:
        return False, f"service non interrogeable ({type(exc).__name__}: {exc})"
    if state.get("ready"):
        return True, "daemon prêt"
    detail = state.get("error") or "daemon non prêt"
    return False, f"robot inactif ({state.get('state')}: {detail})"


def _camera_binary() -> Optional[str]:
    for name in _CAMERA_BINARIES:
        for prefix in ("/usr/bin/", "/usr/local/bin/"):
            candidate = os.path.join(prefix, name)
            if os.access(candidate, os.X_OK):
                return candidate
        try:
            found = subprocess.run(["command", "-v", name],
                                   capture_output=True, text=True)
            if found.returncode == 0 and found.stdout.strip():
                return found.stdout.strip()
        except Exception:
            pass
    return None


SNAPSHOT_URL = os.getenv("PIDOG_CAMERA_SNAPSHOT_URL",
                         "http://127.0.0.1:9000/mjpg.jpg")
STREAM_CREDENTIALS = os.path.expanduser(
    os.getenv("PIDOG_STREAM_CREDENTIALS", "~/.config/pidog/stream-credentials"))


def _stream_auth() -> Optional[Tuple[str, str]]:
    """Identifiants du flux vidéo (env, sinon fichier du service caméra)."""
    user = os.getenv("STREAM_USER")
    pwd = os.getenv("STREAM_PASSWORD")
    if not (user and pwd):
        try:
            with open(STREAM_CREDENTIALS, encoding="utf-8") as fh:
                for line in fh:
                    key, _, value = line.strip().partition("=")
                    value = value.strip().strip('"').strip("'")
                    if key.strip() == "STREAM_USER":
                        user = user or value
                    elif key.strip() == "STREAM_PASSWORD":
                        pwd = pwd or value
        except OSError:
            return None
    return (user, pwd) if user and pwd else None


def snapshot_http(path: str, timeout: float = 10.0) -> Optional[str]:
    """Photo via le service caméra (pidog-camera, port 9000).

    Quand ce service tient la caméra (quelqu'un regarde le flux),
    rpicam-still échoue : on prend alors l'image du flux. Retourne une
    erreur (str) ou None si l'image est écrite dans ``path``.
    """
    import base64
    import urllib.request

    auth = _stream_auth()
    if auth is None:
        return "identifiants du flux vidéo introuvables"
    token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
    req = urllib.request.Request(SNAPSHOT_URL,
                                 headers={"Authorization": f"Basic {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except Exception as exc:
        return f"snapshot du flux : {type(exc).__name__}: {exc}"
    if not data:
        return "snapshot du flux vide"
    with open(path, "wb") as fh:
        fh.write(data)
    return None


def capture(path: Optional[str] = None,
            width: Optional[int] = None,
            height: Optional[int] = None,
            quality: Optional[int] = None) -> Tuple[Optional[str], Optional[str]]:
    """Capture une photo JPEG. Retourne ``(chemin, erreur)``.

    La caméra est libérée dès la fin de la commande (process one-shot), donc
    pas de conflit durable avec un flux vidéo. Si la caméra est occupée, le
    message d'erreur le dit explicitement.
    """
    binary = _camera_binary()
    if not binary:
        return None, ("aucun binaire caméra trouvé (rpicam-still / "
                      "libcamera-still). Installe rpicam-apps.")
    if path is None:
        fd, path = tempfile.mkstemp(prefix="pidog_vision_", suffix=".jpg")
        os.close(fd)
    cmd = [
        binary, "-n", "--immediate",
        "--width", str(width or CAPTURE_WIDTH),
        "--height", str(height or CAPTURE_HEIGHT),
        "--quality", str(quality or CAPTURE_QUALITY),
        "--encoding", "jpg",
        "-o", path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=CAPTURE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, f"capture caméra : timeout {CAPTURE_TIMEOUT:.0f} s"
    except Exception as exc:
        return None, f"capture caméra : {type(exc).__name__}: {exc}"
    if proc.returncode != 0 or not os.path.isfile(path) \
            or os.path.getsize(path) == 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        hint = ""
        low = detail.lower()
        if "busy" in low or "in use" in low or "resource" in low:
            # Caméra tenue par le service de flux vidéo : on lui demande
            # une image (même caméra, résolution du flux).
            err = snapshot_http(path)
            if err is None:
                return path, None
            hint = f" (caméra occupée ; {err})"
        return None, f"échec capture (code {proc.returncode}){hint}: {detail}"
    return path, None


def _data_uri(path: str) -> str:
    raw = Path(path).read_bytes()
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def _prompt(question: str, known_people: Sequence[str] = (),
            unknown_faces: int = 0) -> str:
    question = (question or "").strip()
    base = ("Tu es PiDog, un chien robot. Regarde cette photo prise par ta "
            "caméra et décris en français, en 1 à 3 phrases, ce que tu vois "
            "de concret : personnes, objets, pièce, lumière, mouvement. "
            "Reste factuel, pas d'invention : si l'image est floue ou sombre, "
            "dis-le.")
    if known_people:
        if len(known_people) > 1:
            base += ("\nReconnaissance faciale locale (fiable) : "
                     + ", ".join(known_people)
                     + " sont présents sur la photo. Tu peux les nommer.")
        else:
            base += ("\nReconnaissance faciale locale (fiable) : "
                     + known_people[0]
                     + " est présent(e) sur la photo. Tu peux le/la nommer.")
    if unknown_faces:
        base += ("\nUne personne NON reconnue est aussi présente : décris-la "
                 "sans lui inventer d'identité.")
    if question:
        base += f"\nQuestion de {OWNER} : {question}"
    return base


def _payload(provider: str, model: str, question: str, data_uri: str,
             max_tokens: int, include_reasoning: bool,
             known_people: Sequence[str] = (),
             unknown_faces: int = 0) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text",
                 "text": _prompt(question, known_people, unknown_faces)},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ],
        }],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    if provider == "openrouter":
        if include_reasoning:
            # Nemotron raisonne beaucoup : sans exclude, `content` revient vide.
            payload["reasoning"] = {"effort": "low", "exclude": True}
        payload["usage"] = {"include": True}
    return payload


def _headers(provider: str, key: str) -> Dict[str, str]:
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + key}
    if provider == "openrouter":
        headers["HTTP-Referer"] = os.getenv("OPENROUTER_REFERER",
                                            "https://github.com/pidog")
        headers["X-Title"] = os.getenv("OPENROUTER_TITLE", "PiDog Vision")
    return headers


def _try_target(provider: str, model: str, question: str, data_uri: str,
                max_tokens: int, deadline: float,
                known_people: Sequence[str] = (),
                unknown_faces: int = 0) -> Tuple[Optional[str], str]:
    """Essaie un (provider, modèle). Retourne (texte, error)."""
    key = _provider_key(provider)
    if not key:
        return None, f"{provider}:{model} : {_key_hint(provider)} absente"
    try:
        import requests
    except Exception as exc:
        return None, f"requests indisponible : {exc}"

    url = PROVIDER_URLS[provider]
    # 1re tentative avec `reasoning` (OpenRouter), repli sans si 400.
    for include_reasoning in ((True, False) if provider == "openrouter"
                              else (False,)):
        left = deadline - time.monotonic()
        if left <= 1.0:
            return None, "échéance vision dépassée"
        payload = _payload(provider, model, question, data_uri, max_tokens,
                           include_reasoning, known_people, unknown_faces)
        try:
            response = requests.post(
                url, headers=_headers(provider, key), json=payload,
                timeout=(CONNECT_TIMEOUT, min(READ_TIMEOUT, left)))
        except Exception as exc:
            return None, f"{provider}:{model} réseau ({type(exc).__name__}: {exc})"

        if response.status_code == 400 and include_reasoning:
            continue                      # paramètre refusé → sans reasoning
        if response.status_code != 200:
            body = (response.text or "")[:200].replace("\n", " ")
            return None, f"{provider}:{model} HTTP {response.status_code}: {body}"

        try:
            data = response.json()
            choice = data["choices"][0]
            message = choice.get("message") or {}
        except Exception as exc:
            return None, f"{provider}:{model} réponse illisible : {exc}"

        seen = (message.get("content") or "").strip()
        if not seen:      # filet : certains mettent tout dans `reasoning`
            seen = (message.get("reasoning") or "").strip()
        if seen:
            # Statistiques locales (best-effort).
            try:
                import llm_providers as _llm
                usage = data.get("usage") or {}
                if usage:
                    _llm._record_usage(
                        _llm.Target(provider, model, url,
                                    PROVIDER_KEYS[provider]), usage)
            except Exception:
                pass
            return seen, ""
        return None, (f"{provider}:{model} sans texte "
                      f"(finish={choice.get('finish_reason')})")
    return None, f"{provider}:{model} : échec"


def describe(question: str = "", models: Optional[List[str]] = None,
             width: Optional[int] = None, height: Optional[int] = None,
             max_tokens: Optional[int] = None,
             require_robot: bool = True, recognize: bool = True,
             face_threshold: Optional[float] = None) -> Dict[str, Any]:
    """Capture + description. Retourne un dict JSON-sérialisable.

    Champs : ``ok``, ``seen`` (texte), ``model``, ``provider``,
    ``image_bytes``, ``robot_active``, ``attempts``, ``people`` (visages
    connus), ``faces`` (détail) et ``error`` le cas échéant.

    ``recognize=True`` lance la reconnaissance faciale LOCALE sur la même
    photo : son résultat alimente le prompt (prénom fiable) sans qu'aucune
    image ni empreinte ne soit envoyée ailleurs.
    """
    started = time.time()
    deadline = time.monotonic() + VISION_DEADLINE
    _ensure_env()
    max_tokens = max_tokens or VISION_MAX_TOKENS

    if require_robot:
        active, reason = robot_active()
        if not active:
            return {"ok": False, "robot_active": False, "error": reason,
                    "hint": "lance `pidog start` puis réessaie"}

    # Chaîne explicite (`models`) ou par défaut ; format "provider:model".
    if models:
        chain = []
        for item in models:
            provider, sep, model = item.partition(":")
            chain.append((provider.strip().lower(), model.strip())
                         if sep else ("openrouter", item.strip()))
    else:
        chain = _vision_chain()

    path, error = capture(width=width, height=height)
    if error:
        return {"ok": False, "robot_active": True, "error": error}
    attempts: List[str] = []
    try:
        image_bytes = os.path.getsize(path)

        # 1) Identité locale d'abord : pas de cloud, pas de photo stockée.
        face_info: Dict[str, Any] = {}
        if recognize:
            try:
                import faces as _faces
                face_info = _faces.recognize(path, threshold=face_threshold)
            except Exception as exc:
                face_info = {"ok": False,
                             "error": f"{type(exc).__name__}: {exc}"}
        known_people = [str(name) for name in (face_info.get("people") or [])]
        unknown_faces = int(face_info.get("unknown") or 0)
        face_fields: Dict[str, Any] = {
            "people": known_people,
            "unknown_faces": unknown_faces,
            "faces": [{
                "name": item.get("name"),
                "known": bool(item.get("known")),
                "score": item.get("score"),
                "margin": item.get("margin"),
                "box": item.get("box"),
            } for item in (face_info.get("faces") or [])],
        }
        if face_info and not face_info.get("ok"):
            face_fields["face_error"] = face_info.get("error")
        elif face_info.get("hint"):
            face_fields["face_hint"] = face_info.get("hint")

        # 2) Description cloud, enrichie des identités fiables.
        uri = _data_uri(path)
        for provider, model in chain:
            if time.monotonic() >= deadline:
                attempts.append("échéance vision dépassée")
                break
            seen, err = _try_target(provider, model, question, uri,
                                    max_tokens, deadline, known_people,
                                    unknown_faces)
            if seen:
                return {
                    "ok": True,
                    "robot_active": True,
                    "seen": seen,
                    "provider": provider,
                    "model": model,
                    "image_bytes": image_bytes,
                    "attempts": attempts,
                    "elapsed_s": round(time.time() - started, 2),
                    **face_fields,
                }
            attempts.append(err or f"{provider}:{model} : échec")
        return {"ok": False, "robot_active": True, "attempts": attempts,
                "error": "aucun modèle vision n'a répondu — "
                         + " ; ".join(attempts[-3:]),
                **face_fields}
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description="PiDog vision (capture + description)")
    parser.add_argument("question", nargs="?", default="")
    parser.add_argument("--models", default=None,
                        help="liste provider:model séparée par des virgules")
    parser.add_argument("--no-robot", action="store_true",
                        help="ignorer la vérification du daemon (debug)")
    parser.add_argument("--no-faces", action="store_true",
                        help="désactiver la reconnaissance faciale locale")
    args = parser.parse_args()
    chosen = args.models.split(",") if args.models else None
    print(json.dumps(describe(args.question, models=chosen,
                              require_robot=not args.no_robot,
                              recognize=not args.no_faces),
                     ensure_ascii=False, indent=1))