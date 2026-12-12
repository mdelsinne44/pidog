#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests de la vision (sans caméra ni réseau).

On remplace la capture et ``requests.post`` par des doublures : la logique
testée est le gate « robot actif », la bascule multi-fournisseurs et le
traitement des réponses vides.

    cd extensions/pidog-agent && python3 tests/test_vision.py -v
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(BASE))
for path in (REPO, BASE):
    if path not in sys.path:
        sys.path.insert(0, path)

import vision


def fake_capture(path=None, **kwargs):
    fd, tmp = tempfile.mkstemp(prefix="pidog_test_", suffix=".jpg")
    os.write(fd, b"\xff\xd8\xff\xd9")   # entête JPEG minimal
    os.close(fd)
    return tmp, None


class FakeResponse:
    def __init__(self, status=200, content="", finish="stop", usage=None):
        self.status_code = status
        self._content = content
        self._finish = finish
        self._usage = usage or {}
        self.text = ""

    def json(self):
        return {
            "choices": [{"message": {"content": self._content},
                         "finish_reason": self._finish}],
            "usage": self._usage,
        }


class VisionTest(unittest.TestCase):
    def test_robot_inactif_refuse(self):
        with mock.patch.object(vision, "robot_active",
                               return_value=(False, "robot inactif (stopped)")):
            result = vision.describe("que vois-tu ?")
        self.assertFalse(result["ok"])
        self.assertFalse(result["robot_active"])
        self.assertIn("inactif", result["error"])

    def test_description_ok(self):
        with mock.patch.object(vision, "capture", fake_capture), \
                mock.patch.object(vision, "_provider_key", return_value="cle"), \
                mock.patch("requests.post",
                           return_value=FakeResponse(content="un chat noir")):
            result = vision.describe("q", models=["openrouter:x:free"],
                                     require_robot=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["seen"], "un chat noir")
        self.assertEqual(result["provider"], "openrouter")

    def test_bascule_si_reponse_vide(self):
        responses = [FakeResponse(content="", finish="length"),
                     FakeResponse(content="une pièce sombre")]
        with mock.patch.object(vision, "capture", fake_capture), \
                mock.patch.object(vision, "_provider_key", return_value="cle"), \
                mock.patch("requests.post", side_effect=responses):
            result = vision.describe(
                "q", models=["openrouter:a:free", "gemini:b"],
                require_robot=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(len(result["attempts"]), 1)

    def test_echec_capture(self):
        with mock.patch.object(vision, "capture",
                               return_value=(None, "caméra occupée")), \
                mock.patch.object(vision, "_provider_key", return_value="cle"):
            result = vision.describe("q", models=["openrouter:x:free"],
                                     require_robot=False)
        self.assertFalse(result["ok"])
        self.assertIn("occupée", result["error"])

    def test_chain_depuis_env(self):
        with mock.patch.dict(os.environ,
                             {"PIDOG_VISION_MODELS":
                              "gemini:g1, openrouter:o1, bad"}):
            chain = vision._vision_chain()
        self.assertEqual(chain, [("gemini", "g1"), ("openrouter", "o1"),
                                 ("openrouter", "bad")])


if __name__ == "__main__":
    unittest.main(verbosity=2)