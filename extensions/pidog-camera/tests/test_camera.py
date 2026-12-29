#!/usr/bin/env python3
"""Accès à la caméra : mot de passe, blocage, anonymat. Ni caméra ni réseau.

Exécution : python3 -m unittest discover -s tests -v  (depuis extensions/pidog-camera)
"""
import base64
import os
import re
import sys
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
for name in ("picamera2", "picamera2.encoders", "picamera2.outputs"):
    sys.modules.setdefault(name, mock.MagicMock())
os.environ.pop("NTFY_TOPIC", None)

import pidog_camera as cam  # noqa: E402


def basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


class Acces(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(cam, "STREAM_USER", "exemple"),
                      mock.patch.object(cam, "STREAM_PASS", "secret-de-test"),
                      mock.patch.object(cam, "lockout", cam.Lockout(3, 900, 3600))):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = cam.app.test_client()

    def get(self, headers=None, addr="127.0.0.1", path="/api/status"):
        return self.client.get(path, headers=headers or {},
                               environ_overrides={"REMOTE_ADDR": addr})

    def test_toutes_les_routes_exigent_le_mot_de_passe(self):
        for path in ("/", "/mjpg", "/mjpg.jpg", "/mjpg.png", "/api/status"):
            self.assertEqual(self.get(path=path).status_code, 401, path)

    def test_bon_mot_de_passe(self):
        self.assertEqual(self.get(basic("exemple", "secret-de-test")).status_code, 200)

    def test_sans_mot_de_passe_configure_personne_n_entre(self):
        with mock.patch.object(cam, "STREAM_PASS", ""):
            self.assertEqual(self.get(basic("exemple", "")).status_code, 401)

    def test_blocage_par_visiteur_derriere_tailscale(self):
        faux = {**basic("exemple", "faux"), "X-Forwarded-For": "203.0.113.7"}
        bon = basic("exemple", "secret-de-test")
        for _ in range(3):
            self.get(faux)
        self.assertEqual(self.get({**bon, "X-Forwarded-For": "203.0.113.7"}).status_code, 429)
        self.assertEqual(self.get({**bon, "X-Forwarded-For": "203.0.113.8"}).status_code, 200)

    def test_adresse_falsifiee_ignoree_hors_du_pi(self):
        for i in range(3):
            self.get({**basic("exemple", "faux"), "X-Forwarded-For": f"203.0.113.{i}"},
                     addr="192.0.2.5")
        self.assertEqual(self.get(basic("exemple", "secret-de-test"),
                                  addr="192.0.2.5").status_code, 429)


class Anonymat(unittest.TestCase):
    """Le dépôt est public : rien qui désigne une installation réelle."""
    def test_aucune_adresse_personnelle(self):
        for folder, _dirs, files in os.walk(BASE):
            if "__pycache__" in folder:
                continue
            for name in files:
                with open(os.path.join(folder, name), encoding="utf-8") as handle:
                    text = handle.read()
                hosts = set(re.findall(r"[\w-]+\.[\w-]+\.ts\.net", text))
                self.assertLessEqual(hosts, {"mon-pi.exemple.ts.net"}, name)
                self.assertNotRegex(text, r"/home/[a-z]", name)

    def test_page_de_refus_neutre(self):
        reply = cam.app.test_client().get("/")
        self.assertNotIn("pidog", (str(reply.headers) + reply.text).lower())


if __name__ == "__main__":
    unittest.main()
