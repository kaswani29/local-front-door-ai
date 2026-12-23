import math
import os
import tempfile
import unittest
from pathlib import Path

from local_identity_loop.face_gallery import (
    AUTO_LEARN_CAP, FaceGallery, cosine, normalize, pack_embedding, select_diverse_batch, unpack_embedding,
)


def vec(x=1, other=1):
    values = [0.] * 512
    values[0], values[other] = x, math.sqrt(1 - x*x)
    return values


class GalleryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.g = FaceGallery(self.root / "gallery.sqlite")

    def test_storage_and_vectors(self):
        with self.g.connect() as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        if os.name == "posix":
            self.assertEqual(self.g.db_path.stat().st_mode & 0o777, 0o600)
        self.assertAlmostEqual(cosine(vec(), unpack_embedding(pack_embedding(vec(.7)))), .7)
        for bad in ([0]*512, [1], [float("nan")]*512):
            with self.assertRaises(ValueError):
                normalize(bad)

    def test_learning_gates(self):
        self.g.add_embedding("A", vec())
        opts = dict(allow_auto_learn=True, face_px=52, sharpness=45, det_score=.72)
        for change in (dict(face_px=51), dict(sharpness=44), dict(det_score=.71),
                       dict(allow_auto_learn=False)):
            self.assertFalse(self.g.record_sighting(vec(.7), **(opts | change))["auto_learned"])
        self.assertFalse(self.g.record_sighting(vec(.82), **opts)["auto_learned"])
        self.assertTrue(self.g.record_sighting(vec(.81), **opts)["auto_learned"])
        self.assertFalse(self.g.record_sighting(vec(.81), **opts)["auto_learned"])

    def test_eviction_preserves_both_anchor_types(self):
        self.g.add_embedding("A", vec())
        self.g.add_embedding("A", vec(), "photo")
        for i in range(AUTO_LEARN_CAP + 3):
            self.g.add_embedding("A", vec(.6, i+1), "auto_learned")
        with self.g.connect() as db:
            self.assertEqual(dict(db.execute("SELECT source,count(*) FROM embeddings GROUP BY source")),
                             {"photo": 1, "enrolled": 1, "auto_learned": 25})
            self.assertEqual(db.execute("SELECT min(id) FROM embeddings WHERE source='auto_learned'").fetchone()[0], 6)

    def test_single_and_multi_margin(self):
        self.g.add_embedding("A", vec(), role="resident")
        self.assertFalse(self.g.match(vec(.43))["matched"])
        self.assertFalse(self.g.match(vec(.48))["high_confidence"])
        self.g.add_embedding("B", vec(0, 2))
        self.assertTrue(self.g.match(vec(.43))["matched"])
        uncertain = self.g.match(vec(.72, 2))
        self.assertFalse(uncertain["matched"])
        self.assertEqual(uncertain["candidate"], "A")
        self.assertLess(uncertain["margin"], .10)
        self.assertEqual(self.g.match(vec())["role"], "resident")

    def test_blend_top_three(self):
        for x in (.9, .6, .3, 0):
            self.g.add_embedding("A", vec(x))
        self.assertAlmostEqual(self.g.match(vec())["score"], .65*.9 + .35*.6)

    def test_cluster_name_merge_delete_relabel(self):
        first = self.g.record_sighting(vec())
        self.assertEqual(first["cluster"], "Visitor-1")
        self.assertEqual(self.g.record_sighting(vec(.97))["cluster"], "Visitor-1")
        self.assertEqual(self.g.record_sighting(vec(.6))["cluster"], "Visitor-1")
        self.assertEqual(self.g.record_sighting(vec(0, 3))["cluster"], "Visitor-2")
        self.assertEqual(self.g.name_cluster(first["sighting_id"], "A"), 2)
        self.g.add_embedding("B", vec(0, 3))
        self.assertEqual(self.g.relabel_unknowns(), 1)
        self.g.merge_person("A", "B")
        self.assertEqual(len(self.g.load_gallery()["B"]["embeddings"]), 3)
        self.assertFalse(self.g.summary()["unnamed_clusters"])
        self.assertEqual({s["person"] for s in self.g.summary()["recent_sightings"]}, {"B"})
        self.g.delete_person("B")
        self.assertFalse(self.g.load_gallery())

    def test_retention_protects_references(self):
        crops = self.root / "crops"
        crops.mkdir()
        keep, remove, external = crops/"a", crops/"b", self.root/"unmanaged"
        for path in (keep, remove, external):
            path.touch()
            self.g.record_sighting(vec(), t=1, crop_path=path)
        self.g.add_embedding("A", vec(), crop_path=keep)
        self.g.record_sighting(vec(), t=31*86400)
        self.assertTrue(keep.exists() and external.exists())
        self.assertFalse(remove.exists())
        self.assertEqual(len(self.g.summary()["recent_sightings"]), 1)

    def test_batch_consensus_collision_diversity(self):
        candidates = [vec(), vec(.99), vec(.65, 2), vec(0, 3), vec(0, 4)]
        selected = select_diverse_batch(candidates, other_people=[vec(0, 4)])
        self.assertEqual(selected, [vec(), vec(.65, 2)])
        self.assertEqual(select_diverse_batch(candidates, [vec()]), [vec(.65, 2)])
        self.assertEqual(select_diverse_batch([vec(), vec(0)]), [])

    def test_delete_person_cleans_unreferenced_managed_crops(self):
        crops = self.root / "crops"
        crops.mkdir()
        managed = crops / "person_a.jpg"
        external = self.root / "outside.jpg"
        managed.touch()
        external.touch()
        self.g.add_embedding("A", vec(), crop_path=managed)
        self.g.add_embedding("A", vec(.8), crop_path=external)
        self.assertEqual(self.g.delete_person("A"), 1)
        self.assertFalse(managed.exists())
        self.assertTrue(external.exists())
