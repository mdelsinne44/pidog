"""Oreilles et musique : quand faut-il ignorer le capteur de son ?"""
import os
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path[:0] = [ROOT, os.path.join(ROOT, "extensions", "pidog-sound")]

from pidog import media_audio as m, service  # noqa: E402
import pidog_sound  # noqa: E402


def flux(nom, corked=False):
    return {"index": 1, "corked": corked, "properties": {"application.name": nom}}


class MediaSource(unittest.TestCase):
    def source(self, inputs, kodi=None):
        m._cache.update(until=0.0, source=None)
        with mock.patch.object(m, "_sink_inputs", return_value=inputs), \
                mock.patch.object(m, "_kodi_playing", return_value=kodi):
            return m.media_source()

    def test_silence(self):
        self.assertIsNone(self.source([]))

    def test_sons_du_chien_ignores(self):
        self.assertIsNone(self.source([flux("PiDog")]))

    def test_kodi_ouvert_mais_a_l_arret(self):
        self.assertIsNone(self.source([flux("PiDog"), flux("Kodi")], kodi=False))

    def test_kodi_joue(self):
        self.assertEqual(self.source([flux("Kodi")], kodi=True), "Kodi")

    def test_kodi_muet_en_json_rpc(self):
        self.assertEqual(self.source([flux("Kodi")], kodi=None), "Kodi")

    def test_jeu(self):
        self.assertEqual(self.source([flux("retroarch")]), "retroarch")
        self.assertIsNone(self.source([flux("retroarch", corked=True)]))

    def test_pactl_absent(self):
        m._cache.update(until=0.0, source=None)
        with mock.patch.object(m, "_sink_inputs", side_effect=FileNotFoundError):
            self.assertIsNone(m.media_source())


class Capteur:
    """Un clap franc toutes les 0,5 s."""
    def isdetected(self):
        return True

    def read(self):
        return 90


class DoubleClap(unittest.TestCase):
    def ecoute(self, source):
        appels = []

        def src():
            appels.append(1)
            if len(appels) >= 2:
                pidog_sound.STOP.set()
            return source
        pidog_sound.STOP.clear()
        self.addCleanup(pidog_sound.STOP.clear)
        with mock.patch.multiple(pidog_sound, SOUND_GRACE=0.0, CLAP_DEBOUNCE=0.0,
                                 SOUND_POLL=0.01, media_source=src,
                                 daemon_ping=lambda **k: None):
            return pidog_sound.wait_for_double_clap(Capteur())

    def test_valide_dans_le_calme(self):
        self.assertEqual(self.ecoute(None), "clap")

    def test_ignore_pendant_la_musique(self):
        self.assertIsNone(self.ecoute("Kodi"))


class FauxChien:
    """Chien immobile, assez pour faire tourner la boucle des oreilles."""
    head_move_seq = tail_move_seq = 0

    def __init__(self):
        self.gestes = []
        self.ears = Capteur()
        self.head_thread_lock = self.tail_thread_lock = threading.Lock()

    def is_legs_done(self):
        return True
    is_head_done = is_tail_done = is_legs_done

    def head_move_raw(self, cibles, **_kw):
        self.gestes.append(cibles)


class BoucleOreilles(unittest.TestCase):
    """Vraie boucle du daemon, faux capteur qui entend un son en permanence."""
    def tourner(self, source):
        s = service.DogService()
        s.dog, s.state = FauxChien(), "ready"
        with mock.patch.object(service.media_audio, "media_source", return_value=source), \
                mock.patch.multiple(service, EARS_QUIET_SEC=0.0, EARS_COOLDOWN=0.1,
                                    HEAD_RELAX_SEC=0, EARS_TRACK=True), \
                mock.patch.object(s, "_publish_ear_event"):
            t = threading.Thread(target=s._body_watch_loop)
            t.start()
            time.sleep(0.6)
            s.stop_event.set()
            t.join(2)
        return s

    def test_calme_tourne_la_tete(self):
        self.assertTrue(self.tourner(None).dog.gestes)

    def test_musique_ne_bouge_pas(self):
        s = self.tourner("Kodi")
        self.assertEqual(s.dog.gestes, [])
        self.assertIsNone(s.last_sound)


if __name__ == "__main__":
    unittest.main()
