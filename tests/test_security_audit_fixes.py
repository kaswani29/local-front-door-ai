"""Regression tests for dual-model security and bug audit fixes."""
import hashlib
import io
import runpy
import secrets
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from local_identity_loop import _dashboard, cli
from local_identity_loop.auto_enroll import AutoEnrollEngine
from local_identity_loop.config import load_config
from local_identity_loop.face_gallery import FaceGallery
from local_identity_loop.guard import ArrivalGuard
from local_identity_loop.presence import evaluate_history, merge_lan_fast_path
from local_identity_loop.privacy import ProfileStore, hmac_mac, safe_label
from local_identity_loop.scorecard import FIELDS, SignalScorecard, compute_trends

ROOT = Path(__file__).resolve().parents[1]
FETCH_SOURCE = ROOT / "addon/local-front-door-ai/fetch_source.py"


class SecurityAuditRegressionTests(unittest.TestCase):
    def test_dashboard_handles_multiple_missing_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            card = SignalScorecard(Path(tmp) / "scorecard.sqlite")
            # Only 1 of 6 signals present -> 5 signals have t=None (must not raise TypeError in sort).
            card.record_trip("Alex", 1000.0, {"camera": {"t": 1000.0, "kind": "strict"}}, "dry_run_would_unlock")
            trip = card.recent()[0]
            state = dict(
                demo=False,
                posture=dict(actuator="dry_run", visual_unlock=False, allowlist=1,
                             permissions="0600 Owner-Only", hmac_ready=True),
                pending=[],
                people=[dict(name="Alex", role="resident", anchors=2, learned=30)],
                clusters=[],
                trip=trip,
                trends=compute_trends([trip]),
                trip_count=1,
            )
            html = _dashboard.render(state, "0" * 64, ("friend",))
            self.assertIn("0.0s FIRST", html)
            self.assertIn("miss", html)
            self.assertIn("width:100.0%", html)

    def test_auto_enroll_blocks_reserved_names_and_isolates_dismissed_clusters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gallery = FaceGallery(root / "gallery.sqlite")
            profiles = ProfileStore(root)
            engine = AutoEnrollEngine(
                root / "enroll.sqlite", gallery, profiles, reserved_names=["ResidentA"],
            )
            key = hmac_mac(secrets.token_bytes(32), ":".join(["02", "00", "00", "00", "00", "01"]))
            vec1 = [1.0] + [0.0] * 511
            vec2 = [0.0, 1.0] + [0.0] * 510

            gallery.record_sighting(vec1, t=10)
            s1, = engine.scan([(0, {key: {"state": "online"}}), (60, {key: {"state": "online"}}),
                               (120, {key: {"state": "online"}})], now=120)
            with self.assertRaisesRegex(ValueError, "reserved"):
                engine.approve_suggestion(s1["id"], "ResidentA", "friend")

            engine.dismiss_suggestion(s1["id"])
            # Second distinct cluster seen later with same device -> approving s2 must NOT carry s1's dismissed face link.
            gallery.record_sighting(vec2, t=2010)
            s2, = engine.scan([(2000, {key: {"state": "online"}}), (2060, {key: {"state": "online"}}),
                               (2120, {key: {"state": "online"}})], now=2120)
            engine.approve_suggestion(s2["id"], "GuestB", "friend")
            face_links = [
                row["value"] for row in engine.graph()["identity_links"]
                if row["person"] == "GuestB" and row["kind"] == "face"
            ]
            self.assertEqual(face_links, [s2["cluster"]])
            self.assertNotIn(s1["cluster"], face_links)

    def test_guard_enforces_15s_lan_freshness_for_strict_and_short(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard = ArrivalGuard(["A"], data_dir=tmp, clock=lambda: 330)
            key = secrets.token_hex(16)
            history = [(300 - d, {key: {"state": "offline"}}) for d in (300, 150, 0)]
            res = evaluate_history(history, {key: {"person": "A"}}, 300)
            merged = merge_lan_fast_path(res, {key: dict(t=300, live=True, state="online")}, 300)
            # 30 seconds after LAN reply: strict and short approaches must NOT accept stale LAN fast-path.
            for kind in ("strict", "short", "walkway"):
                out = guard.evaluate(330, merged, approach=dict(t=330, kind=kind))
                self.assertEqual(out["action"], "waiting")

    def test_fetch_source_rejects_traversal_and_unsafe_urls(self):
        mod = runpy.run_path(str(FETCH_SOURCE))
        unpack = mod["unpack"]
        download_archive = mod["download_archive"]
        data = b"hello"
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as tmp, ZipFile(io.BytesIO(), "w") as archive:
            archive.writestr("local-front-door-ai-main/../escape.txt", data)
            with self.assertRaisesRegex(ValueError, "Unsafe manifest path"):
                unpack(archive, Path(tmp), f"{digest}  ../escape.txt")
            with self.assertRaisesRegex(ValueError, "Unsafe manifest path"):
                unpack(archive, Path(tmp), f"{digest}  /etc/passwd")
            with self.assertRaisesRegex(ValueError, "Invalid manifest entry"):
                unpack(archive, Path(tmp), "not-a-sha  LICENSE")
        with self.assertRaisesRegex(ValueError, "Unsupported archive URL"):
            download_archive("http://codeload.github.com/kaswani29/local-front-door-ai/zip/refs/heads/main")
        with self.assertRaisesRegex(ValueError, "Unsupported archive URL"):
            download_archive("https://example.com/archive.zip")

    def test_safe_label_pin_suffix_and_config_sanitization(self):
        with self.assertRaises(ValueError):
            safe_label("dev_020000000001")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                cli._confined_pin_path(root, "identity.key")
            self.assertEqual(cli._confined_pin_path(root, "camera.pin").name, "camera.pin")
            bad_json = root / "bad.json"
            bad_json.write_text('{"guard": "not-a-dict"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "mapping"):
                load_config(bad_json)


if __name__ == "__main__":
    unittest.main()
