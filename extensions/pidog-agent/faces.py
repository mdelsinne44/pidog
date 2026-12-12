#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconnaissance faciale locale — PiDog reconnaît les visages connus.

Principe
--------
Tout est **local** : aucune photo ni empreinte ne part chez un fournisseur
cloud. Deux modèles ONNX d'OpenCV Zoo suffisent et tournent sur le Pi 4 :

  1. **YuNet** (``face_detection_yunet_2023mar.onnx``, ~230 Ko) détecte les
     visages et leurs 5 points de repère ;
  2. **SFace** (``face_recognition_sface_2021dec.onnx``, ~37 Mo) aligne le
     visage et le projette en un vecteur de 128 nombres. Deux vecteurs de la
     même personne sont proches (similarité cosinus), deux personnes
     différentes beaucoup moins.

La galerie vit dans ``~/pidog/data/faces.db`` (SQLite). On ne stocke **que
des vecteurs**, jamais les photos : une photo de passage est analysée en
mémoire puis supprimée. ``faces.db`` est dans ``data/``, déjà ignoré par git.

Seuil : ``PIDOG_FACE_THRESHOLD`` (défaut 0,40 ; SFace documente 0,363).
Plus haut = moins de faux positifs, plus de « je ne te reconnais pas ».

Utilisation
-----------
    python3 faces.py download                  # modèles ONNX (une fois)
    python3 faces.py enroll camille             # 4 photos via la caméra
    python3 faces.py enroll camille --from ~/photos/camille
    python3 faces.py import                    # visages_connus/<prénom>/*.jpg
    python3 faces.py who                       # qui est devant le chien ?
    python3 faces.py list
    python3 faces.py forget camille
    python3 faces.py purge --yes               # retrait de consentement

    from faces import who, recognize, enroll_camera, import_tree, purge
    result = who()                # {"ok": True, "people": ["Camille"], …}
    result = recognize("/tmp/photo.jpg")

Choix / garde-fous
------------------
  * **Jamais d'exception** : les fonctions publiques renvoient un dict
    ``{"ok": bool, ...}`` lisible par l'agent (même philosophie que tools.py).
  * **Coût maîtrisé** : YuNet (~230 Ko) est chargé pour détecter ; SFace
    (37 Mo) n'est chargé que si un visage existe réellement. La galerie est
    gardée en mémoire et invalidée par le mtime de la base.
  * **Qualité avant quantité** : une photo d'enrôlement floue, trop sombre ou
    surexposée est refusée (netteté = variance du Laplacien sur le visage).
  * **Enrôlement explicite** : l'outil ``robot_faces`` exige
    ``explicit=true`` pour ajouter ou supprimer une personne. Un LLM ne doit
    pas décider tout seul d'enregistrer quelqu'un.
  * **Une seule personne par photo d'enrôlement** : une image de groupe est
    refusée, pour ne pas étiqueter un visage au hasard.
  * **Le robot doit être actif** pour la capture caméra (cohérent avec
    ``vision.py``) ; ``--no-robot`` existe pour les tests et les photos
    fournies depuis un fichier.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))      # ~/pidog
for _path in (_REPO, _HERE):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import numpy as np


def _load_env() -> None:
    """Charge ``extensions/pidog-agent/.env`` (sans écraser l'existant).

    Le CLI et le stream chargent déjà le .env ; ce garde-fou rend
    ``python3 faces.py`` autonome, avec les mêmes seuils que l'agent.
    """
    envf = Path(_HERE) / ".env"
    if not envf.is_file():
        return
    try:
        lines = envf.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and not os.getenv(key):
            os.environ[key] = value.strip()


_load_env()

# ------------------------------------------------------------------ config --
DATA_DIR = os.path.expanduser(os.getenv("PIDOG_DATA_DIR", "~/pidog/data"))
DB_PATH = os.path.expanduser(
    os.getenv("PIDOG_FACE_DB", os.path.join(DATA_DIR, "faces.db")))
MODELS_DIR = os.path.expanduser(
    os.getenv("PIDOG_FACE_MODELS_DIR", os.path.join(_HERE, "models", "faces")))

DETECTOR_NAME = "face_detection_yunet_2023mar.onnx"
RECOGNIZER_NAME = "face_recognition_sface_2021dec.onnx"
DETECTOR_PATH = os.path.join(MODELS_DIR, DETECTOR_NAME)
RECOGNIZER_PATH = os.path.join(MODELS_DIR, RECOGNIZER_NAME)

MODEL_URLS = {
    DETECTOR_NAME: ("https://github.com/opencv/opencv_zoo/raw/main/"
                    "models/face_detection_yunet/" + DETECTOR_NAME),
    RECOGNIZER_NAME: ("https://github.com/opencv/opencv_zoo/raw/main/"
                      "models/face_recognition_sface/" + RECOGNIZER_NAME),
}

# YuNet : score minimal de détection. 0,6 est le réglage de la démo OpenCV.
DETECT_THRESHOLD = float(os.getenv("PIDOG_FACE_DETECT_THRESHOLD", "0.6"))
# Similarité cosinus minimale pour dire « c'est Camille » (SFace : 0,363).
MATCH_THRESHOLD = float(os.getenv("PIDOG_FACE_THRESHOLD", "0.40"))
# Un visage plus petit que ça est trop pauvre pour enrôler/identifier.
MIN_FACE_PX = int(os.getenv("PIDOG_FACE_MIN_PX", "70"))
# Photos plus grandes : réduites AVANT analyse (RAM + latence). 1024 = la
# résolution de capture par défaut, donc aucune perte en usage normal.
MAX_IMAGE_SIDE = int(os.getenv("PIDOG_FACE_MAX_SIDE", "1024"))
# Qualité minimale d'une photo d'enrôlement (visage net et bien exposé).
MIN_SHARPNESS = float(os.getenv("PIDOG_FACE_MIN_SHARPNESS", "12"))
MIN_BRIGHTNESS = float(os.getenv("PIDOG_FACE_MIN_BRIGHTNESS", "35"))
MAX_BRIGHTNESS = float(os.getenv("PIDOG_FACE_MAX_BRIGHTNESS", "225"))
# Dossier pratique : un sous-dossier par personne, photos de référence.
IMPORT_DIR = os.path.expanduser(
    os.getenv("PIDOG_FACE_IMPORT_DIR", "~/pidog/visages_connus"))
EMBED_DIM = 128
SHOTS_DEFAULT = int(os.getenv("PIDOG_FACE_SHOTS", "4"))

# Score de détection + taille : un visage net et assez grand vaut mieux qu'un
# visage lointain. Sert uniquement à choisir le meilleur cadre d'une rafale.
POSE_HINTS = (
    "Regarde la caméra, visage de face.",
    "Tourne très légèrement la tête à gauche.",
    "Tourne très légèrement la tête à droite.",
    "Lève un peu le menton.",
    "Baisse un peu le menton.",
    "Approche-toi ou recule pour cadrer le visage entier.",
)

_DETECTOR: Optional[Any] = None
_RECOGNIZER: Optional[Any] = None
_MODEL_ERRORS: Dict[str, str] = {}
# Cache de la galerie : éviter de relire/normaliser les BLOB à chaque photo.
_GALLERY_CACHE: Dict[str, Any] = {"signature": None, "rows": []}


# ------------------------------------------------------------------- utils --
def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _say(message: str) -> None:
    """Progression par défaut : sur stderr, pour ne pas polluer --json."""
    print(message, file=sys.stderr, flush=True)


def _clean_name(name: str) -> str:
    return " ".join(str(name or "").split())[:60]


def _round(value: Optional[float], digits: int = 3) -> Optional[float]:
    return None if value is None else round(float(value), digits)


# ------------------------------------------------------------------ modèle --
def ensure_models() -> Tuple[bool, str]:
    """Vérifie la présence des deux ONNX. Ne télécharge rien."""
    missing = []
    for path in (DETECTOR_PATH, RECOGNIZER_PATH):
        try:
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                missing.append(os.path.basename(path))
        except OSError:
            missing.append(os.path.basename(path))
    if missing:
        return False, ("modèles de reconnaissance absents : "
                       + ", ".join(missing)
                       + " — lance `python3 faces.py download`")
    return True, ""


def download_models(force: bool = False,
                    progress: Callable[[str], None] = _say) -> Dict[str, Any]:
    """Télécharge YuNet + SFace depuis OpenCV Zoo (une seule fois)."""
    os.makedirs(MODELS_DIR, exist_ok=True)
    downloaded, skipped, errors = [], [], []
    for name, url in MODEL_URLS.items():
        target = os.path.join(MODELS_DIR, name)
        if os.path.isfile(target) and os.path.getsize(target) > 0 and not force:
            skipped.append(name)
            continue
        tmp = target + ".part"
        try:
            import urllib.request
            progress(f"Téléchargement {name} …")
            request = urllib.request.Request(
                url, headers={"User-Agent": "PiDogAgent/1.0"})
            with urllib.request.urlopen(request, timeout=30) as response, \
                    open(tmp, "wb") as handle:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                last_step = -1
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    if total:
                        step = 10 * done // total
                        if step > last_step:
                            last_step = step
                            progress(f"  {name} : {min(step * 10, 100)} %")
            os.replace(tmp, target)
            downloaded.append(name)
        except Exception as exc:
            errors.append(f"{name} : {type(exc).__name__}: {exc}")
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    global _DETECTOR, _RECOGNIZER
    if downloaded:
        _DETECTOR, _RECOGNIZER = None, None      # force le rechargement
        _MODEL_ERRORS.clear()
    ok = ensure_models()[0] and not errors
    result: Dict[str, Any] = {
        "ok": ok, "downloaded": downloaded, "skipped": skipped,
        "models_dir": MODELS_DIR,
    }
    if errors:
        result["error"] = " ; ".join(errors)
    return result


def _model_ready(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def _ensure_detector() -> Tuple[Optional[Any], str]:
    """Charge YuNet seul (~230 Ko). Appelé même sans visage : peu coûteux."""
    global _DETECTOR
    if _DETECTOR is not None:
        return _DETECTOR, ""
    error = _MODEL_ERRORS.get("detector")
    if error:
        if "absent" in error and _model_ready(DETECTOR_PATH):
            _MODEL_ERRORS.pop("detector", None)
        else:
            return None, error
    if not _model_ready(DETECTOR_PATH):
        _MODEL_ERRORS["detector"] = (
            f"modèle YuNet absent : {DETECTOR_PATH} — "
            "lance `python3 faces.py download`")
        return None, _MODEL_ERRORS["detector"]
    try:
        import cv2
        _DETECTOR = cv2.FaceDetectorYN.create(
            DETECTOR_PATH, "", (320, 320), DETECT_THRESHOLD, 0.3, 5000)
    except Exception as exc:
        _MODEL_ERRORS["detector"] = (
            f"chargement YuNet impossible ({type(exc).__name__}: {exc})")
        return None, _MODEL_ERRORS["detector"]
    return _DETECTOR, ""


def _ensure_recognizer() -> Tuple[Optional[Any], str]:
    """Charge SFace (37 Mo) à la demande, seulement si un visage existe."""
    global _RECOGNIZER
    if _RECOGNIZER is not None:
        return _RECOGNIZER, ""
    error = _MODEL_ERRORS.get("recognizer")
    if error:
        if "absent" in error and _model_ready(RECOGNIZER_PATH):
            _MODEL_ERRORS.pop("recognizer", None)
        else:
            return None, error
    if not _model_ready(RECOGNIZER_PATH):
        _MODEL_ERRORS["recognizer"] = (
            f"modèle SFace absent : {RECOGNIZER_PATH} — "
            "lance `python3 faces.py download`")
        return None, _MODEL_ERRORS["recognizer"]
    try:
        import cv2
        _RECOGNIZER = cv2.FaceRecognizerSF.create(RECOGNIZER_PATH, "")
    except Exception as exc:
        _MODEL_ERRORS["recognizer"] = (
            f"chargement SFace impossible ({type(exc).__name__}: {exc})")
        return None, _MODEL_ERRORS["recognizer"]
    return _RECOGNIZER, ""


def _load_image(image: Any) -> Tuple[Optional[Any], str]:
    """Charge un chemin ou accepte un ndarray BGR. Retourne (image, erreur)."""
    try:
        import cv2
    except Exception as exc:
        return None, f"OpenCV indisponible ({type(exc).__name__}: {exc})"
    if isinstance(image, np.ndarray):
        return image, ""
    try:
        raw = np.fromfile(str(image), dtype=np.uint8)
    except Exception as exc:
        return None, f"image illisible ({type(exc).__name__}: {exc})"
    if raw.size == 0:
        return None, f"image vide : {image}"
    frame = cv2.imdecode(raw, cv2.IMREAD_COLOR)
    if frame is None:
        return None, f"format d'image non reconnu : {image}"
    return frame, ""


def _shrink(frame: Any) -> Any:
    """Réduit une image trop grande avant détection (RAM + latence)."""
    try:
        height, width = frame.shape[:2]
        longest = max(height, width)
        if longest <= MAX_IMAGE_SIDE:
            return frame
        import cv2
        scale = MAX_IMAGE_SIDE / float(longest)
        return cv2.resize(frame, (int(width * scale), int(height * scale)),
                          interpolation=cv2.INTER_AREA)
    except Exception:
        return frame


def _detect(frame: Any) -> List[Any]:
    """Détecte les visages. Retourne des lignes YuNet (15 valeurs)."""
    detector, _error = _ensure_detector()
    if detector is None:
        return []
    height, width = frame.shape[:2]
    detector.setInputSize((int(width), int(height)))
    try:
        _retval, faces = detector.detect(frame)
    except Exception:
        return []
    if faces is None:
        return []
    rows = [row for row in faces if float(row[-1]) >= DETECT_THRESHOLD]
    # Du plus grand au plus petit : l'humain devant le chien passe d'abord.
    rows.sort(key=lambda row: float(row[2]) * float(row[3]), reverse=True)
    return rows


def _embed(frame: Any, face: Any) -> Optional[np.ndarray]:
    """Vecteur L2-normalisé (128 dims) d'un visage aligné, ou None."""
    recognizer, _error = _ensure_recognizer()
    if recognizer is None:
        return None
    try:
        aligned = recognizer.alignCrop(frame, face)
        feature = recognizer.feature(aligned)
    except Exception:
        return None
    vector = np.asarray(feature, dtype=np.float32).reshape(-1)
    if vector.size != EMBED_DIM:
        return None
    norm = float(np.linalg.norm(vector))
    if norm <= 1e-9:
        return None
    vector /= norm
    return vector


def _face_box(face: Any) -> List[int]:
    return [int(round(float(face[0]))), int(round(float(face[1]))),
            max(0, int(round(float(face[2])))),
            max(0, int(round(float(face[3]))))]


def _face_landmarks(face: Any) -> List[List[int]]:
    points = []
    for index in range(5):
        points.append([int(round(float(face[4 + 2 * index]))),
                       int(round(float(face[5 + 2 * index])))])
    return points


def _quality(frame: Any, face: Any) -> Dict[str, Any]:
    """Mesure la netteté et l'exposition du visage (photo d'enrôlement).

    Un visage flou ou sous/sur-exposé produit une empreinte instable : mieux
    vaut le refuser à l'enrôlement que polluer la galerie. On travaille sur le
    recadrage du visage en niveaux de gris : variance du Laplacien (netteté)
    et moyenne (exposition). Aucun coût notable : quelques milliers de pixels.
    """
    try:
        import cv2
        height, width = frame.shape[:2]
        x = max(0, int(round(float(face[0]))))
        y = max(0, int(round(float(face[1]))))
        w = max(1, int(round(float(face[2]))))
        h = max(1, int(round(float(face[3]))))
        x2, y2 = min(width, x + w), min(height, y + h)
        crop = frame[y:y2, x:x2]
        if crop.size == 0:
            return {"ok": False, "sharpness": 0.0, "brightness": 0.0,
                    "reasons": ["visage hors cadre"]}
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        brightness = float(gray.mean())
    except Exception as exc:
        return {"ok": True, "sharpness": None, "brightness": None,
                "reasons": [], "error": f"{type(exc).__name__}: {exc}"}
    reasons: List[str] = []
    if sharpness < MIN_SHARPNESS:
        reasons.append(f"flou (netteté {sharpness:.0f} < {MIN_SHARPNESS:.0f})")
    if brightness < MIN_BRIGHTNESS:
        reasons.append(f"trop sombre (luminosité {brightness:.0f})")
    elif brightness > MAX_BRIGHTNESS:
        reasons.append(f"trop clair (luminosité {brightness:.0f})")
    return {"ok": not reasons, "sharpness": round(sharpness, 1),
            "brightness": round(brightness, 1), "reasons": reasons}


# ------------------------------------------------------------------- galerie --
def _connect() -> sqlite3.Connection:
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS persons (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS face_samples (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            person_id  INTEGER NOT NULL
                       REFERENCES persons(id) ON DELETE CASCADE,
            vector     BLOB NOT NULL,
            dim        INTEGER NOT NULL,
            source     TEXT,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_face_samples_person
            ON face_samples(person_id);
        """
    )
    return conn


@contextlib.contextmanager
def _db():
    """Connexion courte : commit en sortie, fermeture garantie."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _insert_samples(conn: sqlite3.Connection, person_id: int,
                    vectors: Sequence[np.ndarray],
                    source: str) -> int:
    stamp = _now()
    added = 0
    for vector in vectors:
        vector = np.asarray(vector, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vector))
        if vector.size != EMBED_DIM or norm <= 1e-9:
            continue
        vector = vector / norm
        conn.execute(
            "INSERT INTO face_samples(person_id, vector, dim, source, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (person_id, vector.astype("<f4").tobytes(), EMBED_DIM,
             source[:200], stamp),
        )
        added += 1
    conn.commit()
    return added


def _db_signature() -> str:
    """Empreinte bon marché de la base (fichier + WAL) pour le cache."""
    parts = []
    for path in (DB_PATH, DB_PATH + "-wal"):
        try:
            stat = os.stat(path)
            parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def _invalidate_gallery() -> None:
    _GALLERY_CACHE["signature"] = None
    _GALLERY_CACHE["rows"] = []


def _gallery() -> List[Tuple[str, np.ndarray]]:
    """Toutes les empreintes : [(nom, vecteur normalisé), …].

    Mise en cache en mémoire, invalidée par le mtime/taille de la base et de
    son WAL : un enrôlement fait dans un autre processus est vu tout de suite,
    sans relire les BLOB à chaque photo.
    """
    signature = _db_signature()
    if _GALLERY_CACHE["signature"] == signature:
        return _GALLERY_CACHE["rows"]
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT p.name, f.vector, f.dim FROM face_samples f "
                "JOIN persons p ON p.id = f.person_id"
            ).fetchall()
    except Exception:
        return []
    gallery: List[Tuple[str, np.ndarray]] = []
    for row in rows:
        try:
            vector = np.frombuffer(row["vector"], dtype="<f4")
        except Exception:
            continue
        if vector.size != EMBED_DIM:
            continue
        norm = float(np.linalg.norm(vector))
        if norm <= 1e-9:
            continue
        gallery.append((str(row["name"]), vector / norm))
    _GALLERY_CACHE["signature"] = signature
    _GALLERY_CACHE["rows"] = gallery
    return gallery


def _rank(vector: np.ndarray, gallery: Iterable[Tuple[str, np.ndarray]],
          threshold: float) -> Dict[str, Any]:
    """Meilleure correspondance par personne (similarité cosinus).

    Les vecteurs sont normalisés : cosinus = produit scalaire. On garde le
    maximum par personne (plusieurs photos = plusieurs empreintes), puis on
    trie. ``margin`` = écart avec la 2e personne : petit écart = ambigu.
    """
    best: Dict[str, float] = {}
    for name, other in gallery:
        try:
            score = float(np.dot(vector, other))
        except Exception:
            continue
        if name not in best or score > best[name]:
            best[name] = score
    if not best:
        return {"known": False, "name": None, "guess": None, "score": 0.0,
                "margin": 0.0, "matches": []}
    ranked = sorted(best.items(), key=lambda item: item[1], reverse=True)
    top_name, top_score = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    known = top_score >= threshold
    return {
        "known": bool(known),
        "name": top_name if known else None,
        "guess": top_name,
        "score": _round(top_score),
        "margin": _round(top_score - second),
        "matches": [{"name": name, "score": _round(score)}
                    for name, score in ranked[:3]],
    }


# ----------------------------------------------------------------- personnes --
def persons() -> List[Dict[str, Any]]:
    """Personnes enregistrées, avec le nombre d'empreintes."""
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT p.name, p.created_at, p.updated_at, "
                "COUNT(f.id) AS samples FROM persons p "
                "LEFT JOIN face_samples f ON f.person_id = p.id "
                "GROUP BY p.id ORDER BY p.name COLLATE NOCASE"
            ).fetchall()
    except Exception:
        return []
    return [{"name": row["name"], "samples": int(row["samples"]),
             "created_at": row["created_at"],
             "updated_at": row["updated_at"]} for row in rows]


def _person_id(conn: sqlite3.Connection, name: str,
               create: bool = False) -> Optional[int]:
    row = conn.execute("SELECT id FROM persons WHERE name = ?",
                       (name,)).fetchone()
    if row is not None:
        return int(row["id"])
    if not create:
        return None
    stamp = _now()
    cursor = conn.execute(
        "INSERT INTO persons(name, created_at, updated_at) VALUES (?, ?, ?)",
        (name, stamp, stamp))
    return int(cursor.lastrowid)


def forget(name: str) -> Dict[str, Any]:
    """Supprime une personne et toutes ses empreintes."""
    name = _clean_name(name)
    if not name:
        return {"ok": False, "error": "prénom manquant"}
    try:
        with _db() as conn:
            person_id = _person_id(conn, name)
            if person_id is None:
                return {"ok": False, "error": f"personne inconnue : {name}",
                        "people": [p["name"] for p in persons()]}
            count = conn.execute(
                "SELECT COUNT(*) FROM face_samples WHERE person_id = ?",
                (person_id,)).fetchone()[0]
            conn.execute("DELETE FROM persons WHERE id = ?", (person_id,))
            conn.commit()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _invalidate_gallery()
    return {"ok": True, "name": name, "removed_samples": int(count)}


def rename(old: str, new: str) -> Dict[str, Any]:
    old, new = _clean_name(old), _clean_name(new)
    if not old or not new:
        return {"ok": False, "error": "ancien et nouveau prénom requis"}
    try:
        with _db() as conn:
            if _person_id(conn, new) is not None:
                return {"ok": False, "error": f"existe déjà : {new}"}
            person_id = _person_id(conn, old)
            if person_id is None:
                return {"ok": False, "error": f"personne inconnue : {old}"}
            conn.execute("UPDATE persons SET name = ?, updated_at = ? "
                         "WHERE id = ?", (new, _now(), person_id))
            conn.commit()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _invalidate_gallery()
    return {"ok": True, "old": old, "new": new}


# ---------------------------------------------------------------- analyse ----
def recognize(image: Any, threshold: Optional[float] = None,
              include_landmarks: bool = False) -> Dict[str, Any]:
    """Détecte et identifie les visages d'une image (chemin ou ndarray).

    Champs : ``ok``, ``count``, ``faces`` (boîte, nom si connu, score,
    meilleure hypothèse), ``people`` (noms uniques connus), ``unknown``.
    """
    started = time.time()
    threshold = MATCH_THRESHOLD if threshold is None else float(threshold)
    detector, error = _ensure_detector()
    if detector is None:
        return {"ok": False, "error": error,
                "hint": "python3 faces.py download"}
    frame, error = _load_image(image)
    if frame is None:
        return {"ok": False, "error": error}
    frame = _shrink(frame)
    rows = _detect(frame)
    gallery = _gallery()
    if not rows:
        # Aucun visage : on n'a pas chargé SFace (37 Mo) pour rien.
        return {"ok": True, "count": 0, "faces": [], "people": [],
                "unknown": 0, "threshold": threshold,
                "gallery_size": len(gallery),
                "elapsed_s": round(time.time() - started, 2)}
    recognizer, rec_error = _ensure_recognizer()
    if recognizer is None:
        return {"ok": False, "error": rec_error,
                "faces_detected": len(rows),
                "hint": "python3 faces.py download"}
    faces: List[Dict[str, Any]] = []
    for face in rows:
        vector = _embed(frame, face)
        if vector is None:
            continue
        rank = _rank(vector, gallery, threshold)
        entry: Dict[str, Any] = {
            "known": rank["known"],
            "name": rank["name"],
            "guess": rank["guess"],
            "score": rank["score"],
            "margin": rank["margin"],
            "matches": rank["matches"],
            "detection": _round(float(face[-1])),
            "box": _face_box(face),
        }
        if include_landmarks:
            entry["landmarks"] = _face_landmarks(face)
        faces.append(entry)
    people: List[str] = []
    for entry in faces:
        if entry["known"] and entry["name"] not in people:
            people.append(entry["name"])
    unknown = sum(1 for entry in faces if not entry["known"])
    result: Dict[str, Any] = {
        "ok": True,
        "count": len(faces),
        "faces": faces,
        "people": people,
        "unknown": unknown,
        "threshold": threshold,
        "gallery_size": len(gallery),
        "elapsed_s": round(time.time() - started, 2),
    }
    if faces and not gallery:
        result["hint"] = ("aucune personne enregistrée — lance "
                          "`python3 faces.py enroll <prénom>`")
    return result


def who(image: Optional[str] = None, require_robot: bool = True,
        threshold: Optional[float] = None) -> Dict[str, Any]:
    """Photo (caméra ou fichier) + identification des visages présents."""
    started = time.time()
    if image:
        result = recognize(image, threshold=threshold)
        result.setdefault("captured", False)
        return result

    try:
        import vision
    except Exception as exc:
        return {"ok": False,
                "error": f"module vision indisponible ({type(exc).__name__}: "
                         f"{exc})"}
    if require_robot:
        active, reason = vision.robot_active()
        if not active:
            return {"ok": False, "robot_active": False, "error": reason,
                    "hint": "lance `pidog start` puis réessaie"}
    width = int(os.getenv("PIDOG_FACE_WIDTH", "1024"))
    height = int(os.getenv("PIDOG_FACE_HEIGHT", "768"))
    path, error = vision.capture(width=width, height=height)
    if error:
        return {"ok": False, "robot_active": True, "error": error}
    try:
        result = recognize(path, threshold=threshold)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    result["captured"] = True
    result["elapsed_s"] = round(time.time() - started, 2)
    return result


# --------------------------------------------------------------- enrôlement --
def _pick_face(rows: Sequence[Any], largest: bool = False) -> Any:
    """Visage à enrôler : unique, assez grand ; sinon None (silencieux)."""
    if not rows:
        return None
    if len(rows) > 1 and not largest:
        return None
    face = rows[0]
    try:
        width, height = float(face[2]), float(face[3])
    except Exception:
        return None
    if width < MIN_FACE_PX or height < MIN_FACE_PX:
        return None
    return face


def enroll(name: str, images: Sequence[str], replace: bool = False,
           largest: bool = False,
           progress: Callable[[str], None] = _say) -> Dict[str, Any]:
    """Enrôle une personne depuis des fichiers image (embeddings seulement)."""
    name = _clean_name(name)
    if not name:
        return {"ok": False, "error": "prénom manquant"}
    detector, error = _ensure_detector()
    recognizer, rec_error = _ensure_recognizer()
    if detector is None or recognizer is None:
        return {"ok": False, "error": error or rec_error,
                "hint": "python3 faces.py download"}
    vectors: List[np.ndarray] = []
    used: List[str] = []
    skipped: List[Dict[str, str]] = []
    for path in images:
        frame, error = _load_image(path)
        if frame is None:
            skipped.append({"image": str(path), "reason": error})
            continue
        frame = _shrink(frame)
        rows = _detect(frame)
        face = _pick_face(rows, largest=largest)
        if face is None:
            reason = ("aucun visage" if not rows else
                      f"{len(rows)} visages (une seule personne par photo)" if
                      len(rows) > 1 else
                      f"visage trop petit (min {MIN_FACE_PX} px)")
            skipped.append({"image": str(path), "reason": reason})
            progress(f"ignoré : {os.path.basename(str(path))} — {reason}")
            continue
        quality = _quality(frame, face)
        if not quality["ok"]:
            reason = "photo refusée : " + " ; ".join(quality["reasons"])
            skipped.append({"image": str(path), "reason": reason})
            progress(f"ignoré : {os.path.basename(str(path))} — {reason}")
            continue
        vector = _embed(frame, face)
        if vector is None:
            skipped.append({"image": str(path), "reason": "empreinte échouée"})
            continue
        vectors.append(vector)
        used.append(os.path.basename(str(path)))
        progress(f"ok : {os.path.basename(str(path))} "
                 f"(détection {float(face[-1]):.2f}, netteté "
                 f"{quality['sharpness']}, lumière {quality['brightness']})")
    if not vectors:
        return {"ok": False, "name": name, "error": "aucun visage exploitable",
                "skipped": skipped}
    try:
        with _db() as conn:
            person_id = _person_id(conn, name, create=True)
            if replace:
                conn.execute("DELETE FROM face_samples WHERE person_id = ?",
                             (person_id,))
            added = _insert_samples(conn, person_id, vectors, "fichier")
            conn.execute("UPDATE persons SET updated_at = ? WHERE id = ?",
                         (_now(), person_id))
            conn.commit()
            total = conn.execute(
                "SELECT COUNT(*) FROM face_samples WHERE person_id = ?",
                (person_id,)).fetchone()[0]
    except Exception as exc:
        return {"ok": False, "name": name,
                "error": f"{type(exc).__name__}: {exc}"}
    _invalidate_gallery()
    return {"ok": True, "name": name, "added": added, "used": used,
            "skipped": skipped, "samples_total": int(total),
            "replaced": bool(replace)}


def enroll_camera(name: str, shots: int = SHOTS_DEFAULT, delay: float = 1.0,
                  replace: bool = False, require_robot: bool = True,
                  progress: Callable[[str], None] = _say) -> Dict[str, Any]:
    """Enrôle une personne en prenant plusieurs photos à la caméra.

    On demande des poses légèrement différentes : plusieurs empreintes par
    personne rendent la reconnaissance plus tolérante à l'angle et à la
    lumière. Une photo de groupe est refusée (une personne à la fois).
    """
    name = _clean_name(name)
    if not name:
        return {"ok": False, "error": "prénom manquant"}
    detector, error = _ensure_detector()
    recognizer, rec_error = _ensure_recognizer()
    if detector is None or recognizer is None:
        return {"ok": False, "error": error or rec_error,
                "hint": "python3 faces.py download"}
    try:
        import vision
    except Exception as exc:
        return {"ok": False,
                "error": f"module vision indisponible ({type(exc).__name__}: "
                         f"{exc})"}
    if require_robot:
        active, reason = vision.robot_active()
        if not active:
            return {"ok": False, "robot_active": False, "error": reason,
                    "hint": "lance `pidog start` puis réessaie"}

    shots = max(1, min(int(shots or SHOTS_DEFAULT), 10))
    delay = max(0.0, min(float(delay or 0.0), 5.0))
    width = int(os.getenv("PIDOG_FACE_WIDTH", "1024"))
    height = int(os.getenv("PIDOG_FACE_HEIGHT", "768"))
    vectors: List[np.ndarray] = []
    skipped: List[Dict[str, str]] = []
    attempts = 0
    max_attempts = shots * 3

    while len(vectors) < shots and attempts < max_attempts:
        pose = POSE_HINTS[attempts % len(POSE_HINTS)]
        progress(f"Photo {len(vectors) + 1}/{shots} — {pose}")
        if delay:
            time.sleep(delay)
        attempts += 1
        path, error = vision.capture(width=width, height=height)
        if error:
            skipped.append({"image": f"essai {attempts}", "reason": error})
            continue
        try:
            frame, error = _load_image(path)
            if frame is None:
                skipped.append({"image": f"essai {attempts}", "reason": error})
                continue
            frame = _shrink(frame)
            rows = _detect(frame)
            face = _pick_face(rows)
            if face is None:
                reason = ("aucun visage" if not rows else
                          f"{len(rows)} visages (une seule personne à la fois)" if
                          len(rows) > 1 else
                          f"visage trop petit (min {MIN_FACE_PX} px)")
                skipped.append({"image": f"essai {attempts}", "reason": reason})
                progress(f"  raté : {reason}")
                continue
            quality = _quality(frame, face)
            if not quality["ok"]:
                reason = "photo refusée : " + " ; ".join(quality["reasons"])
                skipped.append({"image": f"essai {attempts}", "reason": reason})
                progress(f"  raté : {reason}")
                continue
            vector = _embed(frame, face)
            if vector is None:
                skipped.append({"image": f"essai {attempts}",
                                "reason": "empreinte échouée"})
                continue
            vectors.append(vector)
            progress(f"  ok (détection {float(face[-1]):.2f}, netteté "
                     f"{quality['sharpness']}, lumière {quality['brightness']})")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    if not vectors:
        return {"ok": False, "name": name, "robot_active": True,
                "error": "aucun visage exploitable", "skipped": skipped}

    try:
        with _db() as conn:
            person_id = _person_id(conn, name, create=True)
            if replace:
                conn.execute("DELETE FROM face_samples WHERE person_id = ?",
                             (person_id,))
            added = _insert_samples(conn, person_id, vectors, "caméra")
            conn.execute("UPDATE persons SET updated_at = ? WHERE id = ?",
                         (_now(), person_id))
            conn.commit()
            total = conn.execute(
                "SELECT COUNT(*) FROM face_samples WHERE person_id = ?",
                (person_id,)).fetchone()[0]
    except Exception as exc:
        return {"ok": False, "name": name,
                "error": f"{type(exc).__name__}: {exc}"}
    _invalidate_gallery()
    return {"ok": True, "name": name, "added": added,
            "samples_total": int(total), "shots_requested": shots,
            "attempts": attempts, "skipped": skipped,
            "replaced": bool(replace)}


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


def import_tree(root: str, replace: bool = False, largest: bool = False,
                progress: Callable[[str], None] = _say) -> Dict[str, Any]:
    """Enrôle tout un dossier ``visages_connus/<prénom>/*.jpg``.

    Un sous-dossier = une personne. Pratique pour préparer la galerie depuis
    le PC puis la copier sur le Pi. On ne garde que les empreintes : les
    photos restent où elles sont, sous la responsabilité de l'utilisateur.
    """
    root = os.path.expanduser(str(root or ""))
    if not root or not os.path.isdir(root):
        return {"ok": False, "root": root,
                "error": f"dossier introuvable : {root}"}
    try:
        entries = sorted(os.listdir(root), key=str.lower)
    except OSError as exc:
        return {"ok": False, "root": root,
                "error": f"{type(exc).__name__}: {exc}"}

    people: List[Dict[str, Any]] = []
    imported: List[str] = []
    failed: List[Dict[str, str]] = []
    ignored: List[str] = []
    total_images = 0

    for entry in entries:
        folder = os.path.join(root, entry)
        if not os.path.isdir(folder):
            ignored.append(entry)
            continue
        name = _clean_name(entry)
        if not name:
            ignored.append(entry)
            continue
        try:
            files = [os.path.join(folder, item)
                     for item in sorted(os.listdir(folder), key=str.lower)
                     if item.lower().endswith(IMAGE_SUFFIXES)
                     and os.path.isfile(os.path.join(folder, item))]
        except OSError as exc:
            failed.append({"name": name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if not files:
            failed.append({"name": name, "error": "aucune image dans le dossier"})
            continue
        total_images += len(files)
        progress(f"{name} : {len(files)} image(s)…")
        result = enroll(name, files, replace=replace, largest=largest,
                        progress=progress)
        if result.get("ok"):
            imported.append(name)
            people.append({
                "name": name, "added": result.get("added", 0),
                "samples_total": result.get("samples_total", 0),
                "skipped": result.get("skipped", []),
            })
        else:
            failed.append({"name": name,
                           "error": result.get("error") or "échec"})
            people.append({"name": name, "ok": False,
                           "error": result.get("error") or "échec"})

    if not people:
        return {"ok": False, "root": root,
                "error": "aucun sous-dossier de personne à importer",
                "ignored": ignored}
    result: Dict[str, Any] = {
        "ok": bool(imported),
        "root": root, "people": people, "imported": imported,
        "failed": failed, "ignored": ignored,
        "images": total_images, "replaced": bool(replace),
    }
    if not imported:
        result["error"] = "aucune personne importée"
    return result


def purge() -> Dict[str, Any]:
    """Vide entièrement la galerie (retrait de consentement collectif)."""
    try:
        with _db() as conn:
            people = conn.execute(
                "SELECT COUNT(*) FROM persons").fetchone()[0]
            samples = conn.execute(
                "SELECT COUNT(*) FROM face_samples").fetchone()[0]
            conn.execute("DELETE FROM face_samples")
            conn.execute("DELETE FROM persons")
            conn.commit()
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _invalidate_gallery()
    return {"ok": True, "removed_people": int(people),
            "removed_samples": int(samples)}


# ------------------------------------------------------------------ diagnostic --
def doctor() -> Dict[str, Any]:
    """Vérifie modèles, base, caméra et API OpenCV, avec un chrono."""
    report: Dict[str, Any] = {"ok": True, "checks": {}}

    def check(label: str, ok: bool, detail: str = "") -> None:
        report["checks"][label] = {"ok": bool(ok), "detail": detail}
        if not ok:
            report["ok"] = False

    try:
        import cv2
        check("opencv", True, cv2.__version__)
        check("FaceDetectorYN", hasattr(cv2, "FaceDetectorYN_create"))
        check("FaceRecognizerSF", hasattr(cv2, "FaceRecognizerSF_create"))
    except Exception as exc:
        check("opencv", False, f"{type(exc).__name__}: {exc}")
    try:
        import numpy
        check("numpy", True, numpy.__version__)
    except Exception as exc:
        check("numpy", False, str(exc))

    models_ok, models_error = ensure_models()
    check("modeles", models_ok, models_error or MODELS_DIR)
    detector, detector_error = _ensure_detector()
    recognizer, recognizer_error = _ensure_recognizer()
    check("yuNet", detector is not None, detector_error)
    check("sFace", recognizer is not None, recognizer_error)

    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        with _db() as conn:
            conn.execute("SELECT 1").fetchone()
        check("base", True, f"{DB_PATH} ({len(persons())} personne(s))")
    except Exception as exc:
        check("base", False, f"{type(exc).__name__}: {exc}")

    try:
        import vision
        binary = vision._camera_binary()
        check("camera", bool(binary), binary or "rpicam-still absent")
        active, reason = vision.robot_active()
        report["checks"]["robot"] = {"ok": bool(active), "detail": reason}
    except Exception as exc:
        check("camera", False, str(exc))

    # Chrono réel : détection sur une image synthétique vide.
    if detector is not None:
        try:
            started = time.time()
            detector.setInputSize((640, 480))
            detector.detect(np.zeros((480, 640, 3), dtype=np.uint8))
            report["detect_ms_empty"] = int((time.time() - started) * 1000)
        except Exception as exc:
            check("detection", False, f"{type(exc).__name__}: {exc}")
    report["threshold"] = MATCH_THRESHOLD
    report["db"] = DB_PATH
    return report


# ---------------------------------------------------------------------- CLI --
def _print_result(result: Dict[str, Any], as_json: bool) -> None:
    action = result.pop("_action", "")
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return
    if not result.get("ok"):
        print(f"échec : {result.get('error') or result}")
        for key in ("hint", "skipped"):
            if result.get(key):
                print(f"  {key} : {result[key]}")
        return
    if action == "who":
        if not result.get("count"):
            print("Aucun visage détecté.")
        for face in result.get("faces", []):
            if face.get("known"):
                print(f"  {face['name']} (score {face['score']:.3f}, "
                      f"marge {face['margin']:.3f})")
            else:
                guess = face.get("guess")
                suffix = (f" — ressemble à {guess} "
                          f"({face['score']:.3f})" if guess else "")
                print(f"  inconnu{suffix}")
        if result.get("count") and not result.get("people"):
            print("Aucune personne reconnue.")
    elif action == "list":
        rows = result.get("people", [])
        if not rows:
            print("Aucune personne enregistrée.")
        for row in rows:
            print(f"  {row['name']} — {row['samples']} empreinte(s), "
                  f"maj {row['updated_at']}")
    elif action == "enroll":
        print(f"{result['name']} : {result['added']} empreinte(s) ajoutée(s), "
              f"{result['samples_total']} au total.")
        for item in result.get("skipped", []):
            print(f"  ignoré {item.get('image')} : {item.get('reason')}")
    elif action == "forget":
        print(f"{result['name']} supprimé "
              f"({result['removed_samples']} empreinte(s)).")
    elif action == "import":
        print(f"Import depuis {result.get('root')} : "
              f"{len(result.get('imported', []))} personne(s), "
              f"{result.get('images', 0)} image(s).")
        for name in result.get("imported", []):
            print(f"  ok : {name}")
        for item in result.get("failed", []):
            print(f"  échec {item.get('name')} : {item.get('error')}")
        for item in result.get("ignored", []):
            print(f"  ignoré : {item}")
    elif action == "purge":
        print(f"Galerie vidée : {result['removed_people']} personne(s), "
              f"{result['removed_samples']} empreinte(s) supprimée(s).")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=1))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reconnaissance faciale locale PiDog (YuNet + SFace)")
    parser.add_argument("--json", action="store_true",
                        help="sortie JSON brute (pour l'agent)")
    sub = parser.add_subparsers(dest="command")

    p_download = sub.add_parser("download", help="télécharge les modèles ONNX")
    p_doctor = sub.add_parser("doctor", help="diagnostic complet")

    p_who = sub.add_parser("who", help="qui est devant le chien ?")
    p_who.add_argument("--image", help="analyser une photo au lieu de la caméra")
    p_who.add_argument("--threshold", type=float, default=None)
    p_who.add_argument("--no-robot", action="store_true",
                       help="ignorer le daemon (photo/fichier ou debug)")

    p_list = sub.add_parser("list", help="personnes enregistrées")

    p_enroll = sub.add_parser("enroll", help="enregistre un visage")
    p_enroll.add_argument("name")
    p_enroll.add_argument("--shots", type=int, default=SHOTS_DEFAULT)
    p_enroll.add_argument("--delay", type=float, default=1.0)
    p_enroll.add_argument("--from", dest="sources", action="append",
                          default=[], metavar="FICHIER_OU_DOSSIER",
                          help="photo ou dossier (répétable) au lieu de la caméra")
    p_enroll.add_argument("--replace", action="store_true",
                          help="remplace les empreintes existantes")
    p_enroll.add_argument("--largest", action="store_true",
                          help="sur une photo de groupe, prend le plus grand visage")
    p_enroll.add_argument("--no-robot", action="store_true")

    p_forget = sub.add_parser("forget", help="supprime une personne")
    p_forget.add_argument("name")
    p_forget.add_argument("--yes", action="store_true",
                          help="ne pas demander confirmation")

    p_rename = sub.add_parser("rename", help="renomme une personne")
    p_rename.add_argument("old")
    p_rename.add_argument("new")

    p_import = sub.add_parser(
        "import", help="importe visages_connus/<prénom>/*.jpg")
    p_import.add_argument("--dir", default=IMPORT_DIR, metavar="DOSSIER",
                          help=f"racine des sous-dossiers (défaut : {IMPORT_DIR})")
    p_import.add_argument("--replace", action="store_true",
                          help="remplace les empreintes existantes")
    p_import.add_argument("--largest", action="store_true",
                          help="sur une photo de groupe, prend le plus grand visage")

    p_purge = sub.add_parser("purge", help="vide toute la galerie")
    p_purge.add_argument("--yes", action="store_true",
                         help="ne pas demander confirmation")

    # --json accepté avant ET après la sous-commande (`who --json`).
    for subparser in (p_download, p_doctor, p_who, p_list, p_enroll, p_forget,
                      p_rename, p_import, p_purge):
        subparser.add_argument(
            "--json", action="store_true", default=argparse.SUPPRESS,
            help="sortie JSON brute (aussi accepté avant la commande)")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2

    if args.command == "download":
        result = download_models()
    elif args.command == "doctor":
        result = doctor()
    elif args.command == "who":
        result = who(image=args.image, require_robot=not args.no_robot,
                     threshold=args.threshold)
        result["_action"] = "who"
    elif args.command == "list":
        result = {"ok": True, "people": persons(), "_action": "list"}
    elif args.command == "enroll":
        sources: List[str] = []
        for source in args.sources:
            source = os.path.expanduser(source)
            if os.path.isdir(source):
                for name in sorted(os.listdir(source)):
                    if name.lower().endswith((".jpg", ".jpeg", ".png",
                                              ".webp", ".bmp")):
                        sources.append(os.path.join(source, name))
            else:
                sources.append(source)
        if sources:
            result = enroll(args.name, sources, replace=args.replace,
                            largest=args.largest)
        else:
            result = enroll_camera(args.name, shots=args.shots,
                                   delay=args.delay, replace=args.replace,
                                   require_robot=not args.no_robot)
        result["_action"] = "enroll"
    elif args.command == "forget":
        if not args.yes:
            try:
                answer = input(f"Supprimer {args.name} de la galerie ? [o/N] ")
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer.strip().lower() not in ("o", "oui", "y", "yes"):
                print("annulé")
                return 1
        result = forget(args.name)
        result["_action"] = "forget"
    elif args.command == "rename":
        result = rename(args.old, args.new)
        result["_action"] = "rename"
    elif args.command == "import":
        result = import_tree(args.dir, replace=args.replace,
                             largest=args.largest)
        result["_action"] = "import"
    elif args.command == "purge":
        if not args.yes:
            try:
                answer = input("Vider toute la galerie faciale ? [o/N] ")
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer.strip().lower() not in ("o", "oui", "y", "yes"):
                print("annulé")
                return 1
        result = purge()
        result["_action"] = "purge"
    else:  # pragma: no cover
        parser.print_help()
        return 2

    _print_result(result, args.json)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
