import tempfile
import unittest
from pathlib import Path

from local_identity_loop.scorecard import SignalScorecard, format_report


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.card = SignalScorecard(Path(tmp.name)/"scorecard.sqlite")

    def test_collection_and_dedup(self):
        trip = self.card.record_trip("A", 100, {
            "camera": dict(t=95, kind="walkway"), "lan": dict(t=96, method="NDP"),
            "primary": dict(t=105, provider="router"), "ble": dict(t=99, rssi=-45),
            "indoor": dict(t=106, presence_flip=True, heartbeat=True, temp=20, lux=11),
            "face": dict(t=98, confidence=.6, margin=.2, frames_matched=3, face_px=60, high_confidence=True),
        })
        self.assertEqual(len(trip["signals"]), 6)
        self.assertEqual(trip["signals"]["lan"]["lead_seconds"], 9)
        upgraded = self.card.record_trip("A", 190, {}, "unlocked")
        self.assertEqual(upgraded["id"], trip["id"])
        self.card.record_trip("A", 101, {}, "shadow_only")
        self.assertEqual(self.card.recent()[0]["unlock_result"], "unlocked")
        self.card.record_trip("A", 191, {})
        self.card.record_trip("B", 100, {})
        self.assertEqual(len(self.card.recent()), 3)

    def test_trends_and_report(self):
        for i in range(20):
            t = i*100
            trip = self.card.record_trip("A", t, {
                "lan": dict(t=t-3 if i >= 15 else t),
                "camera": dict(t=t-1), "primary": dict(t=t+4 if i >= 15 else t+2)})
            if i == 4:
                self.assertEqual(set(self.card.compute_trends().values()), {"baseline"})
        trends = self.card.compute_trends()
        self.assertEqual([trends[k] for k in ("lan", "camera", "primary")],
                         ["improving", "steady", "worse"])
        report = format_report(trip, trends)
        self.assertIn("| lan | **0.0s (FIRST)**", report)
        self.assertIn("+2.0s", report)
        self.assertLess(report.index("+7.0s"), report.index("miss"))
        self.assertEqual(report.count("miss"), 3)
