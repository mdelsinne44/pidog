#!/usr/bin/env python3
"""Caméra du PiDog à distance : serveur web MJPEG à la demande.

- Une page (plein écran possible) et un flux MJPEG.
- Mot de passe (HTTP Basic) sur toutes les routes : STREAM_USER / STREAM_PASSWORD,
  lus dans ACCESS_FILE, relu dès qu'il change. Un autre service peut partager ce fichier.
  Sans mot de passe configuré, personne n'entre.
- Facultatif : TRUSTED_NETS, réseaux (maison, Tailscale) qui entrent sans mot de passe.
- Trop de mauvais mots de passe depuis une adresse : elle est bloquée un moment
  (AUTH_MAX_FAILS / AUTH_WINDOW / AUTH_BLOCK, en secondes).
- Notification facultative sur le téléphone par ntfy (NTFY_TOPIC, secret) :
  connexion réussie hors de la maison, adresse bloquée. Du texte, jamais d'image.
- La caméra n'est allumée que si quelqu'un regarde ou demande une photo ; elle
  est rendue dès le départ du dernier, l'agent du PiDog peut alors s'en servir.

DÉPÔT PUBLIC : aucun nom d'hôte, identifiant, adresse ni sujet ntfy ici.
Tout vient de l'environnement (voir README.md).

Routes :
  /           -> page avec la vidéo
  /mjpg       -> flux MJPEG (multipart/x-mixed-replace)
  /mjpg.jpg   -> photo JPEG
  /mjpg.png   -> photo PNG
  /api/status -> JSON {camera, clients, error}
"""
import io
import ipaddress
import logging
import os
import secrets
import threading
import time
import urllib.request

import cv2
import numpy as np
from flask import Flask, Response, jsonify, request

from picamera2 import Picamera2
from picamera2.encoders import JpegEncoder
from picamera2.outputs import FileOutput

# ----------------------------------------------------------------- config
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "9000"))
ACCESS_FILE = os.path.expanduser(os.environ.get("PIDOG_ACCESS_FILE", "~/.config/pidog-services/access"))
VFLIP = os.environ.get("VFLIP", "false").lower() in ("1", "true", "yes")
HFLIP = os.environ.get("HFLIP", "false").lower() in ("1", "true", "yes")
WIDTH = int(os.environ.get("WIDTH", "640"))
HEIGHT = int(os.environ.get("HEIGHT", "480"))
FPS = int(os.environ.get("FPS", "30"))
JPEG_Q = int(os.environ.get("JPEG_QUALITY", "80"))
AUTH_MAX_FAILS = int(os.environ.get("AUTH_MAX_FAILS", "5"))
AUTH_WINDOW = int(os.environ.get("AUTH_WINDOW", "900"))      # fails counted over 15 min
AUTH_BLOCK = int(os.environ.get("AUTH_BLOCK", "3600"))       # blocked for 1 h
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()        # empty = no notification
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_EVERY = int(os.environ.get("NTFY_EVERY", "3600"))       # same address: once per hour
FRAME_TIMEOUT = 15.0          # seconds to wait for a camera frame

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("pidog-stream")

PAGE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PiDog · Flux vidéo</title>
<script>
// servie sous un chemin (/camera) : le / final fait suivre les adresses relatives
if (!location.pathname.endsWith('/'))
  history.replaceState(null, '', location.pathname + '/' + location.search + location.hash);
</script>
<style>
  html, body { margin:0; padding:0; height:100%; background:#000; overflow:hidden;
               font-family:system-ui,sans-serif; }
  #stage { position:fixed; inset:0; display:flex; align-items:center;
           justify-content:center; background:#000; }
  #stage img { width:100%; height:100%; object-fit:contain; }
  #bar { position:fixed; left:0; right:0; bottom:0; display:flex; align-items:center;
         gap:12px; padding:12px 16px; background:linear-gradient(transparent, rgba(0,0,0,.8));
         color:#fff; font-size:13px; z-index:10; }
  #status::before { content:''; display:inline-block; width:9px; height:9px; border-radius:50%;
                    margin-right:7px; vertical-align:middle; background:#f44336; }
  #status.on::before { background:#4caf50; box-shadow:0 0 8px #4caf50; }
  #cam { opacity:.75; }
  #spacer { flex:1; }
  .ts { opacity:.4; }
  button { background:rgba(255,255,255,.16); color:#fff; border:1px solid rgba(255,255,255,.3);
           border-radius:7px; padding:7px 14px; cursor:pointer; font-size:13px; }
  button:hover { background:rgba(255,255,255,.28); }
  @media (max-width:640px){ #bar { font-size:12px; } .ts { display:none; } }
</style>
</head>
<body>
  <div id="stage"><img id="stream" src="mjpg" alt="Flux vidéo PiDog"></div>
  <div id="bar">
    <span id="status" class="off">Connexion au flux…</span>
    <span id="cam"></span>
    <div id="spacer"></div>
    <span class="ts" id="host"></span>
    <button id="fsbtn" title="Plein écran (touche F / double-clic)">⛶ Plein écran</button>
  </div>
<script>
const img = document.getElementById('stream');
const status = document.getElementById('status');
const camEl  = document.getElementById('cam');
document.getElementById('host').textContent = location.hostname;

img.addEventListener('load',  () => { status.className = 'on';  status.textContent = 'En direct'; });
img.addEventListener('error', () => { status.className = 'off'; status.textContent = 'Reconnexion au flux…'; });

function toggleFS() {
  if (!document.fullscreenElement) {
    document.documentElement.requestFullscreen().catch(() => {});
  } else {
    document.exitFullscreen().catch(() => {});
  }
}
document.getElementById('fsbtn').addEventListener('click', toggleFS);
document.addEventListener('dblclick', toggleFS);
document.addEventListener('keydown', (e) => {
  if (e.key === 'f' || e.key === 'F') toggleFS();
});

if (new URLSearchParams(location.search).has('fs') || location.hash === '#fs') {
  document.documentElement.requestFullscreen().catch(() => {});
}

setInterval(async () => {
  try {
    const d = await (await fetch('api/status')).json();
    camEl.textContent = 'Caméra ' + (d.camera ? 'ON' : 'OFF') + ' · ' + d.clients + ' client(s)';
  } catch (e) {}
}, 3000);
</script>
</body>
</html>
"""


class StreamingOutput(io.BufferedIOBase):
    """Collects JPEG chunks from picamera2's JpegEncoder and shares the
    latest frame with all connected stream consumers."""

    def __init__(self):
        self.frame = None
        self.condition = threading.Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.condition.notify_all()
        return len(buf)


class CameraManager:
    """Starts/stops the camera based on the number of active consumers."""

    def __init__(self):
        self.lock = threading.RLock()
        self.picam = None
        self.out = None
        self.recording = False
        self.clients = 0
        self.last_error = ""

    # -- picamera2 lifecycle -------------------------------------------
    def _open_and_record(self):
        """Start the camera + JPEG encoder. Caller holds self.lock."""
        try:
            from libcamera import Transform
            if self.picam is None:
                self.picam = Picamera2()
            cfg = self.picam.create_video_configuration(
                main={"size": (WIDTH, HEIGHT), "format": "YUV420"},
                transform=Transform(vflip=VFLIP, hflip=HFLIP),
                controls={"FrameRate": FPS},
            )
            self.picam.configure(cfg)
            self.out = StreamingOutput()
            self.picam.start_recording(JpegEncoder(q=JPEG_Q), FileOutput(self.out))
            self.recording = True
            self.last_error = ""
            # wait for the very first frame so consumers get data quickly
            with self.out.condition:
                self.out.condition.wait(FRAME_TIMEOUT)
            return self.out.frame is not None
        except Exception as e:
            self.last_error = str(e)
            log.error("camera start failed: %s", e)
            try:
                if self.picam is not None:
                    self.picam.close()
            except Exception:
                pass
            self.picam = None
            self.recording = False
            return False

    def _close(self):
        """Release the camera so other processes can use it."""
        if self.picam is None:
            return
        try:
            self.picam.stop_recording()
        except Exception:
            pass
        try:
            self.picam.close()
        except Exception:
            pass
        self.picam = None
        self.out = None
        self.recording = False
        log.info("cam OFF (last client left)")

    # -- public API ------------------------------------------------------
    def client_joined(self):
        """Called by a stream consumer when it starts. Returns True if the
        camera ended up running."""
        with self.lock:
            was_first = self.clients == 0
            self.clients += 1
            if was_first:
                log.info("cam ON (camera powered for first client)")
                return self._open_and_record()
            return self.recording or self.clients > 0

    def client_left(self):
        with self.lock:
            if self.clients > 0:
                self.clients -= 1
            if self.clients == 0 and self.recording:
                self._close()

    def stream_gen(self):
        running = self.client_joined()
        try:
            if not running:
                log.warning("no stream: camera unavailable")
                return
            with self.lock:
                out = self.out
            while True:
                with out.condition:
                    if not out.condition.wait(FRAME_TIMEOUT):
                        log.warning("camera stalled, ending stream")
                        break
                    frame = out.frame
                if frame is None:
                    break
                yield (b"--frame\r\n"
                       b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n")
        finally:
            self.client_left()

    def snapshot(self, fmt):
        with self.lock:
            running = self.client_joined()
            if not running:
                return None
            try:
                with self.out.condition:
                    if not self.out.condition.wait(FRAME_TIMEOUT):
                        return None
                    jpeg = self.out.frame
            finally:
                self.client_left()
            if jpeg is None:
                return None
            if fmt == "jpg":
                return jpeg
            arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            ok, png = cv2.imencode(".png", arr)
            return png.tobytes() if ok else None


cm = CameraManager()
app = Flask(__name__)


# ----------------------------------------------------------------- auth
_access_cache = (None, ("", "", []))


def _access():
    """(user, password, trusted networks) from ACCESS_FILE, read again when it changes.
    Missing or unreadable file: no password, no trusted network, so nobody gets in."""
    global _access_cache
    try:
        st = os.stat(ACCESS_FILE)
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        if stamp != _access_cache[0]:
            with open(ACCESS_FILE, encoding="utf-8") as handle:
                pairs = (line.strip().partition("=") for line in handle if not line.startswith("#"))
                conf = {key.strip(): value.strip().strip("\"'") for key, _, value in pairs}
            nets = [ipaddress.ip_network(n.strip()) for n in conf.get("TRUSTED_NETS", "").split(",") if n.strip()]
            _access_cache = (stamp, (conf.get("STREAM_USER", ""), conf.get("STREAM_PASSWORD", ""), nets))
    except (OSError, ValueError) as e:
        log.error("accès : %s illisible (%s), tout est refusé", ACCESS_FILE, type(e).__name__)
        return "", "", []
    return _access_cache[1]


def _auth_ok(user, pwd):
    good_user, good_pwd, _nets = _access()
    if not good_pwd:              # no password configured: nobody gets in
        return False
    # bytes: compare_digest refuses non-ASCII str
    ok_user = secrets.compare_digest((user or "").encode(), good_user.encode())
    ok_pwd = secrets.compare_digest((pwd or "").encode(), good_pwd.encode())
    return ok_user and ok_pwd


class Lockout:
    """Counts wrong passwords per address and blocks after too many."""

    def __init__(self, max_fails, window, block, max_entries=2000):
        self.max_fails, self.window, self.block = max_fails, window, block
        self.max_entries = max_entries
        self.lock = threading.Lock()
        self.fails = {}          # address -> [times of recent failures]
        self.until = {}          # address -> end of block

    def remaining(self, addr):
        with self.lock:
            left = self.until.get(addr, 0) - time.monotonic()
            if left <= 0:
                self.until.pop(addr, None)
                return 0
            return int(left) + 1

    def failed(self, addr):
        """Returns True if this failure triggers the block."""
        now = time.monotonic()
        with self.lock:
            recent = [t for t in self.fails.pop(addr, []) if now - t < self.window]
            recent.append(now)
            blocked = len(recent) >= self.max_fails
            if blocked:
                self.until[addr] = now + self.block
            else:
                self.fails[addr] = recent
            for d in (self.fails, self.until):    # bounded memory: drop the oldest
                while len(d) > self.max_entries:
                    d.pop(next(iter(d)))
            return blocked

    def succeeded(self, addr):
        with self.lock:
            self.fails.pop(addr, None)


class Notifier:
    """Sends a short message to the owner's phone, never blocking a request."""

    def __init__(self, every, max_entries=500, max_per_hour=20):
        self.every, self.max_entries, self.max_per_hour = every, max_entries, max_per_hour
        self.lock = threading.Lock()
        self.last = {}           # (kind, address) -> time last seen
        self.sent = []

    def due(self, kind, addr):
        """True if this event deserves a message. The delay restarts at each
        request, so one long viewing session = one message."""
        now = time.monotonic()
        with self.lock:
            before = self.last.pop((kind, addr), None)
            self.last[(kind, addr)] = now
            while len(self.last) > self.max_entries:
                self.last.pop(next(iter(self.last)))
            if before is not None and now - before < self.every:
                return False
            self.sent = [t for t in self.sent if now - t < 3600]
            # a flood of blocked addresses must never hide a real login
            if kind != "login" and len(self.sent) >= self.max_per_hour:
                return False
            self.sent.append(now)
            return True

    def notify(self, kind, addr, text, priority="default"):
        if NTFY_TOPIC and not _at_home(addr) and self.due(kind, addr):
            threading.Thread(target=self._send, args=(text, priority), daemon=True).start()

    @staticmethod
    def _send(text, priority):
        req = urllib.request.Request("%s/%s" % (NTFY_SERVER, NTFY_TOPIC), data=text.encode(),
                                     headers={"Title": "Camera", "Priority": priority, "Tags": "camera"})
        for wait in (0, 5, 30):
            time.sleep(wait)
            try:
                urllib.request.urlopen(req, timeout=10).close()
                return
            except Exception as e:      # never log the URL: the topic is a secret
                log.warning("notification not sent (%s)", type(e).__name__)


def _at_home(addr):
    """Home network or the Pi itself (Tailscale addresses, 100.x, are not)."""
    try:
        net = ipaddress.ip_network(addr, strict=False)
    except ValueError:
        return False
    return net.is_loopback or net.is_link_local or any(
        net.version == 4 and net.subnet_of(ipaddress.ip_network(n))
        for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"))


notifier = Notifier(NTFY_EVERY)
lockout = Lockout(AUTH_MAX_FAILS, AUTH_WINDOW, AUTH_BLOCK)


def _client_addr():
    """Real client address. Tailscale (Funnel) connects from 127.0.0.1 and gives
    the visitor in X-Forwarded-For; that header is ignored from anyone else,
    otherwise an attacker on the LAN could pick an address."""
    addr = request.remote_addr or "?"
    if addr in ("127.0.0.1", "::1"):
        forwarded = request.headers.get("X-Forwarded-For", "")
        addr = forwarded.split(",")[-1].strip() or addr
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr[:64]
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))   # one home = one /64
    return str(ip)


def _trusted():
    """No password: direct connection from TRUSTED_NETS, or a Tailscale account.
    Tailscale adds X-Forwarded-For to everything it relays, and Tailscale-User-Login
    only for its own devices (it removes a forged one coming from the Internet)."""
    nets = _access()[2]
    if not nets:
        return False
    if "X-Forwarded-For" in request.headers:
        return (request.remote_addr == "127.0.0.1" and "Tailscale-User-Login" in request.headers
                and "Tailscale-Funnel-Request" not in request.headers)
    try:
        ip = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    return any(ip in net for net in nets)


@app.before_request
def _require_auth():
    if _trusted():
        return None
    addr = _client_addr()
    left = lockout.remaining(addr)
    if left:
        return Response("Too many attempts", 429, {"Retry-After": str(left)})
    auth = request.authorization
    if auth and _auth_ok(auth.username, auth.password):
        lockout.succeeded(addr)
        notifier.notify("login", addr, "Connexion réussie depuis %s" % addr)
        return None
    if auth:     # a wrong password counts; merely opening the page does not
        if lockout.failed(addr):
            log.warning("auth: %s blocked for %d s (%d wrong passwords)", addr, AUTH_BLOCK, AUTH_MAX_FAILS)
            notifier.notify("blocked", addr, "Adresse bloquée après %d mauvais mots de passe : %s" % (
                AUTH_MAX_FAILS, addr), "high")
        else:
            log.warning("auth: wrong password from %s", addr)
    return Response("Authentication required", 401,
                    {"WWW-Authenticate": 'Basic realm="Restricted"'})


# ---------------------------------------------------------------- routes
@app.route("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.route("/mjpg")
def mjpg():
    resp = Response(cm.stream_gen(),
                    mimetype="multipart/x-mixed-replace; boundary=frame")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Connection"] = "keep-alive"
    return resp


@app.route("/mjpg.jpg")
def snapshot_jpg():
    data = cm.snapshot("jpg")
    if data is None:
        return ("Camera unavailable", 503)
    return Response(data, mimetype="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.route("/mjpg.png")
def snapshot_png():
    data = cm.snapshot("png")
    if data is None:
        return ("Camera unavailable", 503)
    return Response(data, mimetype="image/png",
                    headers={"Cache-Control": "no-store"})


@app.route("/api/status")
def api_status():
    return jsonify({"camera": cm.recording, "clients": cm.clients,
                    "error": cm.last_error})


if __name__ == "__main__":
    log.info("pidog-camera : démarrage (port %s)", PORT)
    if not _access()[1]:
        log.warning("STREAM_PASSWORD absent : tous les accès seront refusés")
    app.run(host=HOST, port=PORT, threaded=True, debug=False)
