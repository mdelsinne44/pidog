"""Réarmement de la veille : ne pas ouvrir le capteur tant que le daemon vit."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path[:0] = [ROOT, os.path.join(ROOT, "extensions", "pidog-sound")]

import pidog_sound  # noqa: E402
import pidog.sound_direction as capteur  # noqa: E402


class Rearmement(unittest.TestCase):
    def daemon(self, secondes):
        """Faux daemon : même nom de script, ne fait que dormir."""
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        script = os.path.join(dossier.name, "pidog_service_daemon.py")
        with open(script, "w", encoding="ascii") as handle:
            handle.write(f"import time; time.sleep({secondes})\n")
        proc = subprocess.Popen([sys.executable, script])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        verrou = os.path.join(dossier.name, "lock")
        with open(verrou, "w", encoding="ascii") as handle:
            handle.write(str(proc.pid))
        patch = mock.patch.object(pidog_sound, "LOCK_PATH", verrou)
        patch.start()
        self.addCleanup(patch.stop)
        time.sleep(0.1)                 # le temps que le script soit lancé

    def test_attend_la_fin_du_daemon(self):
        self.daemon(1)
        debut = time.monotonic()
        self.assertTrue(pidog_sound.wait_for_daemon_exit(timeout=10))
        self.assertGreater(time.monotonic() - debut, 0.5)

    def test_daemon_bloque(self):
        self.daemon(30)
        self.assertFalse(pidog_sound.wait_for_daemon_exit(timeout=0.5))

    def test_pid_reutilise_ou_verrou_absent(self):
        self.assertFalse(pidog_sound._daemon_process(os.getpid()))
        with mock.patch.object(pidog_sound, "LOCK_PATH", "/nonexistent"):
            self.assertTrue(pidog_sound.wait_for_daemon_exit(timeout=0.5))

    def test_capteur_rendu_en_retard(self):
        essais = [OSError("GPIO busy"), OSError("GPIO busy"), "capteur"]
        with mock.patch.object(capteur, "SoundDirection", side_effect=essais), \
                mock.patch.object(pidog_sound.STOP, "wait"):
            self.assertEqual(pidog_sound.open_sensor(), "capteur")

    def test_capteur_vraiment_absent(self):
        with mock.patch.object(capteur, "SoundDirection", side_effect=OSError("absent")), \
                mock.patch.object(pidog_sound.STOP, "wait"), self.assertRaises(OSError):
            pidog_sound.open_sensor()


if __name__ == "__main__":
    unittest.main()
