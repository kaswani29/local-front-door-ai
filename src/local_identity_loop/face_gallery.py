"""A small, transactional ArcFace gallery. Scores are cosine similarities."""
import math
import struct
import time
from pathlib import Path
from statistics import mean

from ._storage import Database
from .privacy import safe_label

EMBED_DIM = 512
PACK_FMT = "<512f"
VALID_ROLES = ("resident", "household", "relative", "helper", "friend", "visitor")
MATCH_THRESHOLD_MULTI = 0.40
MATCH_THRESHOLD_SINGLE = 0.46
HIGH_CONF_THRESHOLD = 0.46
HIGH_CONF_SINGLE = 0.50
MIN_MARGIN = 0.10
HIGH_CONF_MARGIN = 0.12
CLUSTER_THRESHOLD = 0.36
AUTO_LEARN_MIN_SCORE = 0.48
AUTO_LEARN_MIN_MARGIN = 0.14
AUTO_LEARN_MAX_REDUNDANCY = 0.82
AUTO_LEARN_CAP = 25
SIGHTING_RETENTION_DAYS = 30


def normalize(vec):
    values = tuple(map(float, vec))
    size = math.hypot(*values)
    if len(values) != EMBED_DIM or not size or not math.isfinite(size):
        raise ValueError("Expected a finite nonzero 512-dimensional vector")
    return tuple(v / size for v in values)


def pack_embedding(vec):
    return struct.pack(PACK_FMT, *normalize(vec))


def unpack_embedding(blob):
    return struct.unpack(PACK_FMT, blob)


def cosine(a, b):
    return _dot(normalize(a), normalize(b))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def select_diverse_batch(candidates, existing_anchors=None, other_people=None, max_photos=8):
    """Return original vectors. Both reference inputs are flat iterables of vectors."""
    refs = [normalize(v) for v in ([] if existing_anchors is None else existing_anchors)]
    others = [normalize(v) for v in ([] if other_people is None else other_people)]
    pool = [(v, normalize(v)) for v in candidates]
    pool = [(v, x) for v, x in pool if all(_dot(x, o) < MATCH_THRESHOLD_MULTI for o in others)]
    if not pool:
        return []
    if refs:
        centers = refs
    else:
        # Prefer the most connected face, breaking ties by total similarity.
        def support(item):
            sims = [_dot(item[1], x) for _, x in pool]
            return sum(s >= CLUSTER_THRESHOLD for s in sims), sum(sims)
        center = max(pool, key=support)
        if len(pool) > 1 and support(center)[0] < 2:
            return []
        centers = [center[1]]
        pool = [center] + [item for item in pool if item is not center]
    pool = [(v, x) for v, x in pool if any(_dot(x, c) >= CLUSTER_THRESHOLD for c in centers)]
    selected = []
    while pool and len(selected) < max_photos:
        def redundancy(item):
            return max((_dot(item[1], r) for r in refs), default=-1)
        best = min(range(len(pool)), key=lambda i: redundancy(pool[i]))
        if redundancy(pool[best]) > 0.84:
            break
        original, unit = pool.pop(best)
        selected.append(original)
        refs.append(unit)
    return selected


class FaceGallery(Database):
    select_diverse_batch = staticmethod(select_diverse_batch)
    schema = """
    CREATE TABLE IF NOT EXISTS people(name TEXT PRIMARY KEY, role TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS embeddings(
        id INTEGER PRIMARY KEY, person TEXT REFERENCES people(name) ON DELETE CASCADE,
        vec BLOB NOT NULL, source TEXT NOT NULL, crop_path TEXT);
    CREATE TABLE IF NOT EXISTS sightings(
        id INTEGER PRIMARY KEY, t REAL NOT NULL, vec BLOB NOT NULL,
        person TEXT REFERENCES people(name) ON DELETE CASCADE, cluster TEXT,
        crop_path TEXT, det_score REAL, face_px REAL, sharpness REAL);
    CREATE INDEX IF NOT EXISTS seen ON sightings(t);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value INTEGER);
    INSERT OR IGNORE INTO meta VALUES('next_cluster', 1);
    """

    @staticmethod
    def _ensure(db, name, role):
        if not safe_label(name).strip() or role not in VALID_ROLES:
            raise ValueError("Invalid name or role")
        db.execute("INSERT OR IGNORE INTO people VALUES (?,?)", (name, role))

    def ensure_person(self, name, role="friend"):
        with self.connect(True) as db:
            self._ensure(db, name, role)
        return name

    @staticmethod
    def _cap(db, person):
        db.execute("""DELETE FROM embeddings WHERE id IN (
            SELECT id FROM embeddings WHERE person=? AND source='auto_learned'
            ORDER BY id DESC LIMIT -1 OFFSET ?)""", (person, AUTO_LEARN_CAP))

    def merge_person(self, source, target, role=None):
        if source == target:
            return
        with self.connect(True) as db:
            row = db.execute("SELECT role FROM people WHERE name=?", (source,)).fetchone()
            if not row:
                raise KeyError(source)
            self._ensure(db, target, role or row[0])
            for table in ("embeddings", "sightings"):
                db.execute(f"UPDATE {table} SET person=? WHERE person=?", (target, source))
            self._cap(db, target)
            db.execute("DELETE FROM people WHERE name=?", (source,))

    def _unlink_managed_crops(self, db, candidates):
        root = self.db_path.parent / "crops"
        if root.is_symlink() or not root.is_dir():
            return
        resolved_root = root.resolve()
        for (old,) in candidates:
            if not old:
                continue
            if db.execute("""SELECT 1 FROM embeddings WHERE crop_path=?
                              UNION ALL SELECT 1 FROM sightings WHERE crop_path=?""", (old, old)).fetchone():
                continue
            path = Path(old)
            if not path.is_symlink() and path.resolve().is_relative_to(resolved_root) and path.is_file():
                path.unlink(missing_ok=True)

    def delete_person(self, name):
        with self.connect(True) as db:
            crops = db.execute("""SELECT DISTINCT crop_path FROM embeddings WHERE person=? AND crop_path IS NOT NULL
                                  UNION SELECT DISTINCT crop_path FROM sightings WHERE person=? AND crop_path IS NOT NULL""",
                               (name, name)).fetchall()
            deleted = db.execute("DELETE FROM people WHERE name=?", (name,)).rowcount
            if deleted and crops:
                self._unlink_managed_crops(db, crops)
            return deleted

    def _add(self, db, person, vec, source, crop_path):
        if source not in ("enrolled", "photo", "auto_learned"):
            raise ValueError("Invalid source")
        cursor = db.execute("INSERT INTO embeddings(person,vec,source,crop_path) VALUES(?,?,?,?)",
                            (person, pack_embedding(vec), source, str(Path(crop_path).absolute()) if crop_path else None))
        if source == "auto_learned":
            self._cap(db, person)
        return cursor.lastrowid

    def add_embedding(self, person, vec, source="enrolled", crop_path=None, role="friend"):
        with self.connect(True) as db:
            self._ensure(db, person, role)
            return self._add(db, person, vec, source, crop_path)

    @staticmethod
    def _load(db):
        result = {}
        for name, role, blob in db.execute(
            "SELECT name,role,vec FROM people JOIN embeddings ON person=name ORDER BY id"
        ):
            result.setdefault(name, {"role": role, "embeddings": []})["embeddings"].append(
                normalize(unpack_embedding(blob)))
        return result

    def load_gallery(self):
        with self.connect() as db:
            return self._load(db)

    def match(self, vec, gallery=None):
        gallery = self.load_gallery() if gallery is None else gallery
        unit = normalize(vec)
        scores = []
        for name, entry in gallery.items():
            top = sorted((_dot(unit, e) for e in entry["embeddings"]), reverse=True)[:3]
            if top:
                scores.append((0.65 * top[0] + 0.35 * mean(top), name, top[0]))
        scores.sort(reverse=True)
        score, candidate, peak = scores[0] if scores else (0., None, 0.)
        multi = len(scores) >= 2
        second = scores[1][0] if multi else 0.
        margin = score - second
        matched = score >= (MATCH_THRESHOLD_MULTI if multi else MATCH_THRESHOLD_SINGLE)
        matched = matched and (not multi or margin >= MIN_MARGIN)
        high = score >= (HIGH_CONF_THRESHOLD if multi else HIGH_CONF_SINGLE)
        return dict(person=candidate if matched else None,
                    role=gallery[candidate]["role"] if matched else None,
                    candidate=candidate, score=score, second_score=second,
                    margin=margin, matched=matched,
                    high_confidence=matched and high and (not multi or margin >= HIGH_CONF_MARGIN),
                    max_person_sim=peak)

    def _assign_cluster(self, db, vec):
        rows = db.execute("SELECT cluster,vec FROM sightings WHERE person IS NULL AND cluster IS NOT NULL")
        score, cluster = max(((_dot(vec, unpack_embedding(b)), c) for c, b in rows),
                             default=(-1, None))
        if score >= CLUSTER_THRESHOLD:
            return cluster
        number = db.execute("SELECT value FROM meta WHERE key='next_cluster'").fetchone()[0]
        db.execute("UPDATE meta SET value=value+1 WHERE key='next_cluster'")
        return f"Visitor-{number}"

    def record_sighting(self, vec, *, t=None, det_score=0., face_px=0, sharpness=0.,
                        allow_auto_learn=False, crop_path=None):
        t = time.time() if t is None else t
        vec = normalize(vec)
        crop = str(Path(crop_path).absolute()) if crop_path else None
        with self.connect(True) as db:
            cutoff = t - SIGHTING_RETENTION_DAYS * 86400
            expired = db.execute("SELECT DISTINCT crop_path FROM sightings WHERE t<? AND crop_path IS NOT NULL",
                                 (cutoff,)).fetchall()
            db.execute("DELETE FROM sightings WHERE t<?", (cutoff,))
            result = self.match(vec, self._load(db))
            cluster = None if result["matched"] else self._assign_cluster(db, vec)
            row = db.execute("""INSERT INTO sightings(t,vec,person,cluster,crop_path,det_score,face_px,sharpness)
                                VALUES(?,?,?,?,?,?,?,?)""",
                             (t, pack_embedding(vec), result["person"], cluster, crop, det_score, face_px, sharpness))
            learn = (allow_auto_learn is True and result["matched"]
                     and result["score"] >= AUTO_LEARN_MIN_SCORE
                     and result["margin"] >= AUTO_LEARN_MIN_MARGIN
                     and result["max_person_sim"] < AUTO_LEARN_MAX_REDUNDANCY
                     and det_score >= 0.72 and face_px >= 52 and sharpness >= 45.)
            if learn:
                self._add(db, result["person"], vec, "auto_learned", crop)
            self._unlink_managed_crops(db, expired)
            return dict(result, cluster=cluster, sighting_id=row.lastrowid, auto_learned=learn)

    def name_cluster(self, cluster_or_id, name, role="friend", max_samples=12):
        with self.connect(True) as db:
            cluster = str(cluster_or_id)
            if cluster.isdigit():
                row = db.execute("SELECT cluster FROM sightings WHERE id=?", (int(cluster),)).fetchone()
                cluster = row[0] if row else None
            samples = db.execute("""SELECT vec,crop_path FROM sightings WHERE cluster=? AND person IS NULL
                                    ORDER BY det_score DESC,face_px DESC,sharpness DESC""", (cluster,)).fetchall()
            if not samples or max_samples < 1:
                raise ValueError("No unnamed samples to enroll")
            self._ensure(db, name, role)
            anchors = self._load(db).get(name, {}).get("embeddings", [])
            count = 0
            for blob, crop in samples:
                vec = unpack_embedding(blob)
                if all(_dot(vec, a) <= 0.92 for a in anchors):
                    self._add(db, name, vec, "enrolled", crop)
                    anchors.append(vec)
                    count += 1
                    if count >= max_samples:
                        break
            db.execute("UPDATE sightings SET person=? WHERE cluster=? AND person IS NULL", (name, cluster))
            return count

    def relabel_unknowns(self):
        with self.connect(True) as db:
            gallery = self._load(db)
            updates = []
            for row_id, blob in db.execute("SELECT id,vec FROM sightings WHERE person IS NULL"):
                match = self.match(unpack_embedding(blob), gallery)
                if match["matched"]:
                    updates.append((match["person"], row_id))
            db.executemany("UPDATE sightings SET person=? WHERE id=?", updates)
            return len(updates)

    def summary(self):
        with self.connect() as db:
            def rows(query):
                return [dict(row) for row in db.execute(query)]
            return dict(people=rows("""SELECT name,role,count(id) AS embeddings FROM people
                                       LEFT JOIN embeddings ON person=name GROUP BY name"""),
                        unnamed_clusters=rows("""SELECT cluster,count(*) AS sightings,max(t) AS last_seen
                            FROM sightings WHERE person IS NULL GROUP BY cluster ORDER BY last_seen DESC"""),
                        recent_sightings=rows("SELECT id,t,person,cluster FROM sightings ORDER BY t DESC LIMIT 20"))
