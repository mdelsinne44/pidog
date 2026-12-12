#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests de la reconnaissance faciale (sans caméra ni OpenCV).

On teste la logique qui décide « c'est Camille » : similarité cosinus, seuil,
marge, galerie SQLite et intégration au prompt de ``vision.describe``.

    cd extensions/pidog-agent && python3 tests/test_faces.py -v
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

try:
    import numpy as np
except Exception:                     # pragma: no cover - Pi sans numpy
    np = None

if np is not None:
    import faces


def _unit(*values):
    vector = np.asarray(values, dtype=np.float32)
    return vector / float(np.linalg.norm(vector))


@unittest.skipIf(np is None, "numpy absent")
class RankTest(unittest.TestCase):
    def test_personne_connue(self):
        gallery = [("Camille", _unit(1.0, 0.0)),
                   ("Autre", _unit(0.0, 1.0))]
        result = faces._rank(_unit(0.95, 0.05), gallery, 0.40)
        self.assertTrue(result["known"])
        self.assertEqual(result["name"], "Camille")
        self.assertGreater(result["score"], 0.9)
        self.assertGreater(result["margin"], 0.5)

    def test_personne_inconnue(self):
        gallery = [("Camille", _unit(1.0, 0.0))]
        result = faces._rank(_unit(0.0, 1.0), gallery, 0.40)
        self.assertFalse(result["known"])
        self.assertIsNone(result["name"])
        self.assertEqual(result["guess"], "Camille")   # hypothèse, pas un nom
        self.assertLess(result["score"], 0.40)

    def test_galerie_vide(self):
        result = faces._rank(_unit(1.0, 0.0), [], 0.40)
        self.assertFalse(result["known"])
        self.assertIsNone(result["guess"])
        self.assertEqual(result["matches"], [])

    def test_maximum_par_personne(self):
        # Deux empreintes pour Camille : on garde la meilleure.
        gallery = [("Camille", _unit(0.4, 0.9)),
                   ("Camille", _unit(1.0, 0.0))]
        result = faces._rank(_unit(1.0, 0.0), gallery, 0.40)
        self.assertEqual(result["name"], "Camille")
        self.assertAlmostEqual(result["score"], 1.0, places=3)


@unittest.skipIf(np is None, "numpy absent")
class GalleryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = faces.DB_PATH
        faces.DB_PATH = os.path.join(self.tmp.name, "faces.db")
        faces._invalidate_gallery()

    def tearDown(self):
        faces.DB_PATH = self.old_db
        faces._invalidate_gallery()
        self.tmp.cleanup()

    def _add(self, name, vectors):
        with faces._db() as conn:
            person_id = faces._person_id(conn, name, create=True)
            added = faces._insert_samples(conn, person_id, vectors, "test")
        return added

    def test_ajout_liste_et_galerie(self):
        vector = np.zeros(faces.EMBED_DIM, dtype=np.float32)
        vector[0] = 3.0                  # non normalisé : doit être normalisé
        self.assertEqual(self._add("Camille", [vector]), 1)
        self.assertEqual(self._add("Camille", [vector]), 1)

        rows = faces.persons()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Camille")
        self.assertEqual(rows[0]["samples"], 2)

        gallery = faces._gallery()
        self.assertEqual(len(gallery), 2)
        for name, item in gallery:
            self.assertEqual(name, "Camille")
            self.assertAlmostEqual(float(np.linalg.norm(item)), 1.0, places=5)

    def test_forget_supprime_tout(self):
        vector = np.zeros(faces.EMBED_DIM, dtype=np.float32)
        vector[0] = 1.0
        self._add("Camille", [vector])
        result = faces.forget("Camille")
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed_samples"], 1)
        self.assertEqual(faces.persons(), [])
        self.assertEqual(faces._gallery(), [])

    def test_forget_inconnu(self):
        result = faces.forget("Personne")
        self.assertFalse(result["ok"])
        self.assertIn("inconnue", result["error"])

    def test_who_refuse_si_robot_inactif(self):
        import vision
        with mock.patch.object(vision, "robot_active",
                               return_value=(False,
                                             "robot inactif (stopped)")):
            result = faces.who()
        self.assertFalse(result["ok"])
        self.assertFalse(result["robot_active"])
        self.assertIn("inactif", result["error"])

    def test_rename(self):
        vector = np.zeros(faces.EMBED_DIM, dtype=np.float32)
        vector[0] = 1.0
        self._add("Camille", [vector])
        self.assertTrue(faces.rename("Camille", "Camille D.")["ok"])
        self.assertEqual(faces.persons()[0]["name"], "Camille D.")
        self.assertFalse(faces.rename("Camille", "X")["ok"])

    def test_cache_galerie_invalide(self):
        # La galerie est mise en cache : un ajout doit être visible aussitôt.
        vector = np.zeros(faces.EMBED_DIM, dtype=np.float32)
        vector[0] = 1.0
        self._add("Camille", [vector])
        self.assertEqual(len(faces._gallery()), 1)
        self.assertEqual(len(faces._gallery()), 1)      # cache chaud
        self._add("Camille", [vector])
        self.assertEqual(len(faces._gallery()), 2)
        # Un enrôlement simulé hors processus change la signature du fichier.
        before = faces._gallery()
        self._add("Autre", [vector])
        after = faces._gallery()
        self.assertEqual(len(before), 2)
        self.assertEqual(len(after), 3)

    def test_purge_vide_tout(self):
        vector = np.zeros(faces.EMBED_DIM, dtype=np.float32)
        vector[0] = 1.0
        self._add("Camille", [vector, vector])
        self._add("Autre", [vector])
        self.assertEqual(len(faces._gallery()), 3)
        result = faces.purge()
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed_people"], 2)
        self.assertEqual(result["removed_samples"], 3)
        self.assertEqual(faces.persons(), [])
        self.assertEqual(faces._gallery(), [])


@unittest.skipIf(np is None, "numpy absent")
class QualityTest(unittest.TestCase):
    """Contrôle qualité des photos d'enrôlement (net + bien exposé)."""

    def setUp(self):
        try:
            import cv2
        except Exception:
            self.skipTest("OpenCV absent")
        self.cv2 = cv2

    def _face(self):
        return [20, 20, 100, 80, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0.9]

    def test_visage_net_accepte(self):
        rng = np.random.default_rng(0)
        frame = rng.integers(80, 180, (120, 160, 3), dtype=np.uint8)
        result = faces._quality(frame, self._face())
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["sharpness"], faces.MIN_SHARPNESS)
        self.assertEqual(result["reasons"], [])

    def test_visage_flou_refuse(self):
        rng = np.random.default_rng(1)
        frame = rng.integers(80, 180, (120, 160, 3), dtype=np.uint8)
        blurred = self.cv2.GaussianBlur(frame, (31, 31), 0)
        result = faces._quality(blurred, self._face())
        self.assertFalse(result["ok"])
        self.assertTrue(any("flou" in item for item in result["reasons"]))

    def test_visage_sombre_refuse(self):
        frame = np.full((120, 160, 3), 10, dtype=np.uint8)
        result = faces._quality(frame, self._face())
        self.assertFalse(result["ok"])
        self.assertTrue(any("sombre" in item for item in result["reasons"]))

    def test_visage_hors_cadre(self):
        frame = np.zeros((50, 50, 3), dtype=np.uint8)
        result = faces._quality(frame, [100, 100, 40, 40, 0, 0, 0, 0, 0,
                                        0, 0, 0, 0, 0, 0.9])
        self.assertFalse(result["ok"])


@unittest.skipIf(np is None, "numpy absent")
class ImportTest(unittest.TestCase):
    """``visages_connus/<prénom>/*.jpg`` → galerie (sans toucher aux photos)."""

    def test_import_tree(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "Camille"))
            os.makedirs(os.path.join(root, "Alice"))
            os.makedirs(os.path.join(root, "Vide"))
            for name in ("a.JPG", "b.png", "notes.txt"):
                open(os.path.join(root, "Camille", name), "wb").close()
            open(os.path.join(root, "Alice", "alice.jpg"), "wb").close()
            open(os.path.join(root, "readme.txt"), "wb").close()

            calls = []

            def fake_enroll(name, images, replace=False, largest=False,
                            progress=None):
                calls.append((name, len(images), replace, largest))
                return {"ok": True, "name": name, "added": len(images),
                        "samples_total": len(images), "skipped": []}

            with mock.patch.object(faces, "enroll", side_effect=fake_enroll):
                result = faces.import_tree(root, replace=True,
                                           progress=lambda _m: None)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["imported"], ["Alice", "Camille"])
        self.assertEqual(result["images"], 3)
        self.assertIn("readme.txt", result["ignored"])
        self.assertEqual([item["name"] for item in result["failed"]], ["Vide"])
        self.assertEqual(calls, [("Alice", 1, True, False),
                                 ("Camille", 2, True, False)])

    def test_import_dossier_absent(self):
        result = faces.import_tree(os.path.join(tempfile.gettempdir(),
                                                "absent_visages_xyz"))
        self.assertFalse(result["ok"])
        self.assertIn("introuvable", result["error"])


@unittest.skipIf(np is None, "numpy absent")
class VisionIntegrationTest(unittest.TestCase):
    """``vision.describe`` ajoute les visages connus sans les inventer."""

    def setUp(self):
        import vision
        self.vision = vision
        fd, self.photo = tempfile.mkstemp(prefix="pidog_face_", suffix=".jpg")
        os.write(fd, b"\xff\xd8\xff\xd9")
        os.close(fd)

    def tearDown(self):
        try:
            os.unlink(self.photo)
        except OSError:
            pass

    def _describe(self, face_result, answer="Camille devant la caméra"):
        class FakeResponse:
            status_code = 200
            text = ""

            def json(self):
                return {"choices": [{"message": {"content": answer},
                                     "finish_reason": "stop"}],
                        "usage": {}}

        posted = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            posted["payload"] = json
            return FakeResponse()

        with mock.patch.object(self.vision, "capture",
                               return_value=(self.photo, None)), \
                mock.patch.object(self.vision, "_provider_key",
                                  return_value="cle"), \
                mock.patch("faces.recognize", return_value=face_result), \
                mock.patch("requests.post", side_effect=fake_post):
            result = self.vision.describe("qui est là ?",
                                          models=["openrouter:x:free"],
                                          require_robot=False)
        return result, posted

    def test_people_et_prompt(self):
        faces_result = {
            "ok": True,
            "people": ["Camille"],
            "unknown": 1,
            "faces": [{"name": "Camille", "known": True, "score": 0.72,
                       "box": [10, 10, 120, 120]},
                      {"name": None, "known": False, "score": 0.21,
                       "box": [200, 10, 80, 80]}],
        }
        result, posted = self._describe(faces_result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["people"], ["Camille"])
        self.assertEqual(result["unknown_faces"], 1)
        self.assertEqual(len(result["faces"]), 2)
        prompt = posted["payload"]["messages"][0]["content"][0]["text"]
        self.assertIn("Camille", prompt)
        self.assertIn("NON reconnue", prompt)

    def test_echec_reconnaissance_non_bloquant(self):
        result, posted = self._describe(
            {"ok": False, "error": "modèles absents"})
        # La description cloud fonctionne quand même.
        self.assertTrue(result["ok"])
        self.assertEqual(result["people"], [])
        self.assertEqual(result["face_error"], "modèles absents")
        prompt = posted["payload"]["messages"][0]["content"][0]["text"]
        self.assertNotIn("Reconnaissance faciale", prompt)


class ToolsSchemaTest(unittest.TestCase):
    def test_outils_visage_exposes(self):
        import tools
        names = {item["function"]["name"] for item in tools.TOOLS}
        self.assertIn("robot_vision", names)
        self.assertIn("robot_faces", names)
        schema = next(item for item in tools.TOOLS
                      if item["function"]["name"] == "robot_faces")
        actions = schema["function"]["parameters"]["properties"]["action"]["enum"]
        self.assertEqual(set(actions), {"who", "list", "enroll", "forget"})
        vision_schema = next(item for item in tools.TOOLS
                             if item["function"]["name"] == "robot_vision")
        self.assertIn("recognize",
                      vision_schema["function"]["parameters"]["properties"])

    def test_robot_vision_compacte_les_visages(self):
        import tools
        faces = [{"name": "Camille", "known": True, "score": 0.7,
                  "box": [1, 2, 3, 4], "matches": [{"name": "Camille"}]}
                 for _ in range(8)]
        fake = {"ok": True, "seen": "Camille devant la caméra",
                "people": ["Camille"], "unknown_faces": 0, "faces": faces}
        with mock.patch("vision.describe", return_value=fake) as described:
            result = tools.execute_tool("robot_vision", {"question": "qui ?"})
        self.assertEqual(result["people"], ["Camille"])
        self.assertEqual(len(result["faces"]), 6)          # borné pour le LLM
        self.assertEqual(set(result["faces"][0]),
                         {"name", "known", "score", "margin", "box"})
        self.assertTrue(described.call_args.kwargs["recognize"])

    def test_robot_vision_recognize_false(self):
        import tools
        fake = {"ok": True, "seen": "une pièce vide", "people": []}
        with mock.patch("vision.describe", return_value=fake) as described:
            tools.execute_tool("robot_vision", {"recognize": "false"})
        self.assertFalse(described.call_args.kwargs["recognize"])


@unittest.skipIf(np is None, "numpy absent")
class EnrollGuardTest(unittest.TestCase):
    def test_enroll_exige_explicit(self):
        import tools
        result = tools.execute_tool("robot_faces",
                                    {"action": "enroll", "name": "Camille"})
        self.assertFalse(result["ok"])
        self.assertIn("explicit", result["error"])

    def test_forget_exige_explicit(self):
        import tools
        result = tools.execute_tool("robot_faces",
                                    {"action": "forget", "name": "Camille"})
        self.assertFalse(result["ok"])
        self.assertIn("explicit", result["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
