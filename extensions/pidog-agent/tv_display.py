#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Affichage sur l'écran HDMI (framebuffer) : images et texte.

Le Pi est en console (pas de X). On écrit directement des pixels RGB565 dans
``/dev/fb0`` : l'utilisateur est dans le groupe ``video``, donc **aucun sudo**
n'est nécessaire. Utile pour « montre-moi la tour Eiffel » → image sur la TV.

API principale :
    show_image(img)          affiche une image PIL
    show_file(path)          affiche un fichier image
    show_text(texte)         affiche du texte pleine page
    show_topic(requête)      cherche une image (Wikipédia) et l'affiche
    show_url(url)            télécharge une image et l'affiche
    clear()                  écran noir
    status()                 géométrie du framebuffer + disponibilité
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import time
from typing import Any, Dict, Optional, Tuple

FB_PATH = os.getenv("PIDOG_FB", "/dev/fb0")
FONT_REGULAR = os.getenv(
    "PIDOG_FB_FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

USER_AGENT = ("PiDog/1.0 (Raspberry Pi robot dog; "
              "https://github.com/pidog)")
_BG = (12, 14, 20)
_FG = (235, 235, 235)
_ACCENT = (255, 190, 60)


# ------------------------------------------------------------ framebuffer ---
def _read_int(path: str, default: int = 0) -> int:
    try:
        with open(path) as fh:
            return int(fh.read().strip())
    except Exception:
        return default


def fb_geometry() -> Tuple[int, int, int, int]:
    """(largeur, hauteur, bits_par_pixel, stride) du framebuffer."""
    base = f"/sys/class/graphics/{os.path.basename(FB_PATH)}"
    vs = ""
    try:
        with open(f"{base}/virtual_size") as fh:
            vs = fh.read().strip()
    except Exception:
        pass
    parts = vs.split(",")
    width = int(parts[0]) if len(parts) == 2 and parts[0].isdigit() else 1920
    height = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 1080
    bpp = _read_int(f"{base}/bits_per_pixel", 16)
    stride = _read_int(f"{base}/stride", width * max(1, bpp // 8))
    return width, height, bpp, stride


def available() -> bool:
    return os.path.exists(FB_PATH) and os.access(FB_PATH, os.W_OK)


def status() -> Dict[str, Any]:
    w, h, bpp, stride = fb_geometry()
    return {"ok": True, "framebuffer": FB_PATH, "width": w, "height": h,
            "bits_per_pixel": bpp, "stride": stride, "writable": available()}


def _to_fb_bytes(img) -> bytes:
    """Convertit une image PIL au format brut du framebuffer."""
    import numpy as np
    _, _, bpp, stride = fb_geometry()
    if bpp == 16:
        a = np.asarray(img.convert("RGB"), dtype=np.uint16)
        packed = (((a[:, :, 0] >> 3) << 11)
                  | ((a[:, :, 1] >> 2) << 5)
                  | (a[:, :, 2] >> 3)).astype("<u2")
        return packed.tobytes()
    if bpp == 32:
        return img.convert("RGBA").tobytes("raw", "BGRA")
    if bpp == 24:
        return img.convert("RGB").tobytes("raw", "BGR")
    # Repli : 16 bpp supposé.
    a = np.asarray(img.convert("RGB"), dtype=np.uint16)
    packed = (((a[:, :, 0] >> 3) << 11)
              | ((a[:, :, 1] >> 2) << 5)
              | (a[:, :, 2] >> 3)).astype("<u2")
    return packed.tobytes()


def _write_fb(img) -> None:
    data = _to_fb_bytes(img)
    with open(FB_PATH, "wb") as fh:
        fh.write(data)


# -------------------------------------------------------------- console -----
def _active_tty() -> Optional[str]:
    try:
        with open("/sys/class/tty/tty0/active") as fh:
            name = fh.read().strip()
    except Exception:
        return None
    return f"/dev/{name}" if name.startswith("tty") else None


def prep_console() -> None:
    """Cache le curseur et désactive l'écran de veille du terminal (tty)."""
    tty = _active_tty()
    if not tty:
        return
    try:
        with open(tty, "wb") as fh:
            fh.write(b"\033[?25l\033[2J\033[H")  # curseur off + efface
    except Exception:
        pass
    try:
        subprocess.run(["setterm", "-blank", "0", "-powersave", "off",
                        "-cursor", "off"],
                       stdout=open(tty, "wb"), stderr=subprocess.DEVNULL,
                       timeout=5)
    except Exception:
        pass


# ------------------------------------------------------------- rendu image --
def _fit(img, width: int, height: int, bg=_BG):
    """Redimensionne l'image pour tenir dans l'écran (letterbox centré)."""
    from PIL import Image
    canvas = Image.new("RGB", (width, height), bg)
    if img.width <= 0 or img.height <= 0:
        return canvas
    scale = min(width / img.width, height / img.height)
    new_size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
    resized = img.convert("RGB").resize(new_size, Image.LANCZOS)
    canvas.paste(resized, ((width - new_size[0]) // 2,
                           (height - new_size[1]) // 2))
    return canvas


def show_image(img, prep: bool = True) -> Dict[str, Any]:
    """Affiche une image PIL sur l'écran HDMI."""
    if not available():
        return {"ok": False, "error": f"{FB_PATH} non inscriptible"}
    width, height, _, _ = fb_geometry()
    if prep:
        prep_console()
    _write_fb(_fit(img, width, height))
    return {"ok": True, "width": width, "height": height}


def show_file(path: str) -> Dict[str, Any]:
    from PIL import Image
    if not os.path.exists(path):
        return {"ok": False, "error": f"fichier absent : {path}"}
    try:
        with Image.open(path) as img:
            return show_image(img.copy())
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def show_bytes(data: bytes) -> Dict[str, Any]:
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as img:
            return show_image(img.copy())
    except Exception as exc:
        return {"ok": False, "error": f"image illisible : {exc}"}


def clear() -> Dict[str, Any]:
    from PIL import Image
    width, height, _, _ = fb_geometry()
    _write_fb(Image.new("RGB", (width, height), (0, 0, 0)))
    return {"ok": True}


# -------------------------------------------------------------- rendu texte --
def _font(size: int):
    from PIL import ImageFont
    for candidate in (FONT_REGULAR, FONT_BOLD):
        try:
            return ImageFont.truetype(candidate, size)
        except Exception:
            continue
    return ImageFont.load_default()


_MD_EM = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_CODE = re.compile(r"`([^`]*)`")
_MD_HEAD = re.compile(r"^[ \t]*#{1,6}[ \t]*", re.M)
_MD_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}[^\n]*$", re.M)
_MD_ROW = re.compile(r"^[ \t]*\|(.+)\|[ \t]*$", re.M)
_MD_BULLET = re.compile(r"^[ \t]*[-*+][ \t]+", re.M)
_MD_NUM = re.compile(r"^[ \t]*(\d+)[.)][ \t]+", re.M)


def _plain(text: str) -> str:
    """Nettoie un léger markdown pour un rendu TV lisible."""
    out = str(text or "")
    out = _MD_SEP.sub("", out)          # retire les lignes |---|---|
    out = _MD_BOLD.sub(r"\1", out)
    out = _MD_EM.sub(r"\1", out)
    out = _MD_CODE.sub(r"\1", out)
    out = _MD_HEAD.sub("", out)

    def table_row(match):
        cells = [c.strip() for c in match.group(1).split("|")]
        cells = [c for c in cells if c]
        if len(cells) >= 2:
            return "  •  ".join(cells)
        return cells[0] if cells else ""

    out = _MD_ROW.sub(table_row, out)
    out = _MD_BULLET.sub("• ", out)
    out = _MD_NUM.sub(r"\1. ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _wrap(text: str, font, max_width: int) -> list:
    lines = []
    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            probe = f"{current} {word}"
            if font.getlength(probe) <= max_width:
                current = probe
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines


def show_text(text: str, title: str = "", footer: str = "",
              accent=_ACCENT) -> Dict[str, Any]:
    """Affiche du texte pleine page (titre + corps), ajusté automatiquement.

    Le corps est redimensionné (de 5,5 % à 2 % de la hauteur) jusqu'à tenir
    entièrement à l'écran : recettes, listes d'étapes et notes longues passent.
    """
    from PIL import Image, ImageDraw
    if not available():
        return {"ok": False, "error": f"{FB_PATH} non inscriptible"}
    width, height, _, _ = fb_geometry()
    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    margin = int(width * 0.06)
    max_width = width - 2 * margin

    # -- titre (2 lignes max) --
    y = int(height * 0.075)
    if title:
        tsize = int(height * 0.07)
        tfont = _font(tsize)
        tlines = _wrap(_plain(title), tfont, max_width)[:2]
        for line in tlines:
            draw.text((margin, y), line, font=tfont, fill=accent)
            y += int(tsize * 1.2)
        y += int(height * 0.03)

    # -- corps : cherche la plus grande taille qui tient --
    body_text = _plain(text)
    footer_h = int(height * 0.10) if footer else int(height * 0.05)
    budget = height - y - footer_h
    chosen = None
    for size in range(int(height * 0.055), int(height * 0.018) - 1, -2):
        font = _font(size)
        line_h = int(size * 1.32)
        lines = _wrap(body_text, font, max_width)
        if len(lines) * line_h <= budget:
            chosen = (font, lines, line_h)
            break
    if chosen is None:
        font = _font(int(height * 0.018))
        line_h = int(font.size * 1.32)
        max_lines = max(1, budget // line_h)
        lines = _wrap(body_text, font, max_width)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = lines[-1].rstrip(" .") + "…"
        chosen = (font, lines, line_h)

    font, lines, line_h = chosen
    for line in lines:
        if y + line_h > height - footer_h + line_h:
            break
        draw.text((margin, y), line, font=font, fill=_FG)
        y += line_h

    if footer:
        ffont = _font(int(height * 0.038))
        draw.text((margin, height - int(height * 0.085)), footer,
                  font=ffont, fill=(150, 150, 160))

    prep_console()
    _write_fb(img)
    return {"ok": True, "width": width, "height": height,
            "font_px": font.size, "lines": len(lines)}


# ------------------------------------------------------- images Internet ----
def _http_get(url: str, timeout: int = 20):
    import requests
    return requests.get(url, headers={"User-Agent": USER_AGENT,
                                      "Accept-Language": "fr-FR,fr;q=0.9"},
                        timeout=(8, timeout), allow_redirects=True)


def _wiki_page_image(query: str, lang: str = "fr") -> Optional[Dict[str, str]]:
    """Trouve une image d'illustration Wikipédia pour `query`.

    Renvoie {"url", "title", "thumb", "original"} — l'appelant choisit la
    taille. On privilégie une miniature (~1280 px) aux images originales qui
    peuvent peser plusieurs mégaoctets.
    """
    api = f"https://{lang}.wikipedia.org"

    def from_summary(data: Dict[str, Any]) -> Optional[Dict[str, str]]:
        thumb = (data.get("thumbnail") or {}).get("source")
        original = (data.get("originalimage") or {}).get("source")
        if not thumb and not original:
            return None
        return {"title": data.get("title") or query,
                "thumb": thumb or "", "original": original or ""}

    # 1) Résumé direct (suit les redirections).
    try:
        resp = _http_get(
            f"{api}/api/rest_v1/page/summary/{query.replace(' ', '_')}")
        if resp.status_code == 200:
            found = from_summary(resp.json())
            if found:
                return found
    except Exception:
        pass
    # 2) Recherche plein texte puis résumé.
    try:
        import requests
        resp = requests.get(
            f"{api}/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query,
                    "srlimit": 1, "format": "json"},
            headers={"User-Agent": USER_AGENT}, timeout=(8, 20))
        hits = resp.json().get("query", {}).get("search", [])
        if hits:
            title = hits[0]["title"]
            resp2 = _http_get(
                f"{api}/api/rest_v1/page/summary/{title.replace(' ', '_')}")
            if resp2.status_code == 200:
                found = from_summary(resp2.json())
                if found:
                    found["title"] = title
                    return found
    except Exception:
        pass
    return None


def _scaled_thumb(thumb_url: str, width: int = 1280) -> str:
    """Réécrit « .../320px-X.jpg » en « .../1280px-X.jpg »."""
    return re.sub(r"/\d+px-", f"/{width}px-", thumb_url or "", count=1)


def _download_image(candidates: list) -> Optional[bytes]:
    """Essaie chaque URL dans l'ordre, avec un repli sur 429/5xx."""
    for url in candidates:
        if not url:
            continue
        for attempt, delay in enumerate((0, 1.5, 3.0)):
            if delay:
                time.sleep(delay)
            try:
                resp = _http_get(url)
            except Exception:
                continue
            if resp.status_code == 200 and resp.content:
                return resp.content
            if resp.status_code not in (429, 500, 502, 503):
                break
    return None


def show_url(url: str) -> Dict[str, Any]:
    """Télécharge une image depuis une URL et l'affiche."""
    if not re.match(r"^https?://", url or "", re.I):
        return {"ok": False, "error": "URL http(s) uniquement"}
    data = _download_image([url])
    if not data:
        return {"ok": False, "error": f"téléchargement impossible ({url})"}
    result = show_bytes(data)
    result["source_url"] = url
    return result


def show_topic(query: str, footer: str = "") -> Dict[str, Any]:
    """Cherche une image pour `query` (Wikipédia) et l'affiche."""
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "requête vide"}
    found = _wiki_page_image(query)
    if not found:
        return {"ok": False,
                "error": f"aucune image trouvée pour « {query} »"}
    # Miniature 1280 px d'abord (rapide), puis original en repli.
    candidates = []
    if found.get("thumb"):
        candidates += [_scaled_thumb(found["thumb"], 1280), found["thumb"]]
    if found.get("original"):
        candidates.append(found["original"])
    data = _download_image(candidates)
    if not data:
        return {"ok": False, "error": f"image indisponible pour « {query} »"}
    result = show_bytes(data)
    if not result.get("ok"):
        return result
    result["query"] = query
    result["title"] = found.get("title", query)
    return result


def show_html_page(title: str, body: str = "") -> Dict[str, Any]:
    """Raccourci : affiche un titre et un texte (alias de show_text)."""
    return show_text(body, title=title)


# --------------------------------------------------------------- caméra -----
def show_camera(footer: str = "") -> Dict[str, Any]:
    """Capture une photo (caméra CSI) et l'affiche sur l'écran HDMI."""
    try:
        import vision
    except Exception as exc:
        return {"ok": False, "error": f"module vision indisponible : {exc}"}
    path, error = vision.capture()
    if not path:
        return {"ok": False, "error": error or "capture échouée"}
    try:
        result = show_file(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if result.get("ok") and footer:
        # Ajoute une légende discrète sans recapturer.
        pass
    result["source"] = "camera"
    return result


def show_camera_live(seconds: float = 12.0, interval: float = 1.0,
                     footer: str = "") -> Dict[str, Any]:
    """Vue « directe » : capture et affiche une photo en boucle.

    La caméra CSI se capture en one-shot ; cette boucle donne un aperçu quasi
    temps réel (1 image par seconde environ).
    """
    try:
        import vision
    except Exception as exc:
        return {"ok": False, "error": f"module vision indisponible : {exc}"}
    seconds = max(2.0, min(60.0, float(seconds)))
    interval = max(0.3, min(5.0, float(interval)))
    frames = 0
    errors = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        path, error = vision.capture()
        if not path:
            errors.append(error or "capture échouée")
            if len(errors) >= 3:
                break
            time.sleep(interval)
            continue
        try:
            show_file(path)
            frames += 1
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        time.sleep(interval)
    if frames == 0:
        return {"ok": False, "error": errors[-1] if errors else "aucune image",
                "source": "camera"}
    return {"ok": True, "frames": frames, "seconds": seconds, "source": "camera"}
