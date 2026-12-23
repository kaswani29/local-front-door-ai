import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from local_identity_loop.providers import PRIORITY, augment_image_variants, select_onnx_providers

ROOT = Path(__file__).resolve().parents[1]


class ProviderTests(unittest.TestCase):
    def test_priority(self):
        self.assertEqual(select_onnx_providers(PRIORITY[::-1]), PRIORITY)
        self.assertEqual(select_onnx_providers([]), ["CPUExecutionProvider"])
        self.assertEqual(select_onnx_providers(PRIORITY, "CoreMLExecutionProvider"), PRIORITY[1:])

    @unittest.skipUnless(importlib.util.find_spec("cv2") and importlib.util.find_spec("numpy"),
                         "optional vision packages unavailable")
    def test_variants(self):
        import numpy as np
        image = np.arange(60, dtype=np.uint8).reshape(4, 5, 3)
        variants = augment_image_variants(image)
        self.assertEqual(set(variants), {"orig", "flip", "ir_gray", "shadow"})
        np.testing.assert_array_equal(variants["flip"], image[:, ::-1])
        np.testing.assert_array_equal(variants["ir_gray"][:,:,0], variants["ir_gray"][:,:,2])
        np.testing.assert_array_equal(variants["shadow"], (image*.78).astype(np.uint8))

    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, LOCAL_IDENTITY_DATA_DIR=tmp, PYTHONPATH=str(ROOT/"src"))
            for command in ("providers", "gallery summary", "gallery relabel", "enroll scan",
                            "enroll list", "enroll graph", "scorecard status", "rtsp --help"):
                run = subprocess.run([sys.executable, "-m", "local_identity_loop", *command.split()],
                                     env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertTrue(run.stdout)

    def test_demo(self):
        run = subprocess.run([sys.executable, "examples/demo_synthetic.py"], cwd=ROOT,
                             capture_output=True, text=True, timeout=20, env=dict(os.environ, PYTHONPATH=""))
        self.assertEqual(run.returncode, 0, run.stderr)
        for phrase in ("near-duplicate skipped", "novel angle auto-learned", "Person #1 Visitor-1",
                       "Approved Sam", "no lock access", "dry_run_would_unlock", "**0.0s (FIRST)**"):
            self.assertIn(phrase, run.stdout)

    def test_confined_pin_path_rejects_traversal(self):
        from local_identity_loop.cli import _confined_pin_path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(_confined_pin_path(root, "camera.pin"), root / "camera.pin")
            for bad in ("../outside.pin", "/tmp/outside.pin", "sub/camera.pin", "..", ""):
                with self.assertRaises(ValueError):
                    _confined_pin_path(root, bad)
