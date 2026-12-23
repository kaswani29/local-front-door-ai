import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from local_identity_loop.auto_enroll import AutoEnrollEngine, WebhookNotifier, extract_wifi_sessions
from local_identity_loop.face_gallery import FaceGallery
from local_identity_loop.guard import ArrivalGuard
from local_identity_loop.privacy import ProfileStore, hmac_mac

KEY = hmac_mac(secrets.token_bytes(32), ":".join(["02", "00", "00", "00", "00", "01"]))
VEC = [1.] + [0.]*511


def rows(times, end=None, key=KEY):
    return [(t, {key: {"state": "offline" if end is not None and t >= end else "online",
                       "label": "mobile"}}) for t in times]


class EnrollTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.gallery = FaceGallery(self.root/"gallery.sqlite")
        self.store = ProfileStore(self.root)
        self.notify = Mock()
        self.engine = AutoEnrollEngine(self.root/"enroll.sqlite", self.gallery, self.store,
            stationary_prefixes=["Fixed"], schedules=[dict(label="demo", start="00:00", end="23:59")],
            notifier=self.notify)
        self.samples = rows([0, 60, 120])

    def test_debounce_and_solo_flags(self):
        self.assertFalse(extract_wifi_sessions(rows([0, 60, 89, 99], 89)))
        self.assertFalse(extract_wifi_sessions(rows([0, 60, 119])))
        self.assertFalse(extract_wifi_sessions(rows([0, 60, 211])))
        ongoing, = extract_wifi_sessions(self.samples)
        self.assertTrue(ongoing["solo_arrival"])
        self.assertFalse(ongoing["solo_departure"])
        samples = rows([0, 10, 90, 100], 90)
        done, = extract_wifi_sessions(samples)
        self.assertTrue(done["solo_departure"])
        self.assertEqual(done["departure"], 90)
        second = secrets.token_hex(16)
        for _, devices in samples:
            devices[second] = devices[KEY]
        for s in extract_wifi_sessions(samples):
            self.assertFalse(s["solo_arrival"] or s["solo_departure"])

    def test_graph_approval_and_suppression(self):
        guard = ArrivalGuard(["A"])
        self.gallery.record_sighting(VEC, t=1)
        self.gallery.record_sighting(VEC, t=50)
        ble = [dict(id=secrets.token_hex(16), t=12, label=label) for label in ("Fixed-1", "Mobile")]
        suggestion, = self.engine.scan(self.samples, ble, now=120)
        self.assertEqual(suggestion["person"], "Person #1")
        self.assertEqual(suggestion["schedule"], "demo")
        self.assertEqual(suggestion["status"], "pending")
        self.assertFalse(self.engine.scan(self.samples, ble, now=120))
        self.notify.notify.assert_called_once()
        links = self.engine.graph()["identity_links"]
        self.assertCountEqual([l["kind"] for l in links], ["wifi", "ble", "face", "schedule"])
        self.assertTrue(all(l["evidence"] == 1 for l in links))
        self.gallery.record_sighting(VEC, t=601)
        self.engine.scan(rows([600, 660, 720]), now=720)
        self.assertEqual(next(l for l in self.engine.graph()["identity_links"] if l["kind"] == "face")["evidence"], 2)
        answer = self.engine.approve_suggestion(suggestion["id"], "Sam")
        self.assertFalse(answer["lock_access_granted"])
        self.assertEqual(guard.allowlist, {"A"})
        self.assertEqual(self.store.load()[KEY]["person"], "Sam")
        self.assertEqual(self.gallery.match(VEC)["person"], "Sam")
        for table in ("identity_links", "visits"):
            self.assertEqual({r["person"] for r in self.engine.graph()[table]}, {"Sam"})
        self.assertEqual(self.engine.suggestions()[0]["status"], "approved")
        self.assertFalse(self.engine.scan(self.samples, now=120))

    def test_departure_only_and_dismissal(self):
        self.gallery.record_sighting(VEC, t=600)
        samples = rows(range(0, 721, 120), 600)
        suggestion, = self.engine.scan(samples, now=720)
        self.engine.dismiss_suggestion(suggestion["id"])
        self.assertFalse(self.engine.scan(samples, now=720))
        with self.assertRaises(ValueError):
            self.engine.approve_suggestion(suggestion["id"], "A")
        self.assertFalse(self.store.load())

    def test_ambiguous_faces_are_not_assigned(self):
        self.gallery.record_sighting(VEC, t=1)
        self.gallery.record_sighting([0., 1.] + [0.]*510, t=2)
        self.assertFalse(self.engine.scan(self.samples, now=120))

    def test_numbering_survives_approval(self):
        self.gallery.record_sighting(VEC, t=1)
        first, = self.engine.scan(self.samples, now=120)
        self.engine.approve_suggestion(first["id"], "A")
        self.gallery.record_sighting([0., 1.] + [0.]*510, t=800)
        second, = self.engine.scan(rows([800,860,920], key=secrets.token_hex(16)), now=920)
        self.assertEqual(second["person"], "Person #2")

    def test_approve_blocks_existing_identity_and_webhook_requires_https(self):
        self.gallery.add_embedding("Alex", [0., 1.] + [0.]*510, role="resident")
        self.gallery.record_sighting(VEC, t=1)
        suggestion, = self.engine.scan(self.samples, now=120)
        with self.assertRaises(ValueError):
            self.engine.approve_suggestion(suggestion["id"], "Alex", "friend")
        self.assertEqual(self.engine.suggestions("pending")[0]["id"], suggestion["id"])
        self.assertFalse(self.store.load())
        with self.assertRaises(ValueError):
            WebhookNotifier("file:///etc/passwd")
        with self.assertRaises(ValueError):
            WebhookNotifier("http://192.0.2.10/hook")
        self.assertEqual(WebhookNotifier("https://192.0.2.10/hook").url, "https://192.0.2.10/hook")
        self.assertEqual(WebhookNotifier("http://127.0.0.1:8123/hook").url, "http://127.0.0.1:8123/hook")
