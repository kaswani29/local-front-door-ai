"""An offline walkthrough. All people and devices are fictional."""
import random
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from local_identity_loop.auto_enroll import AutoEnrollEngine
from local_identity_loop.face_gallery import FaceGallery, normalize
from local_identity_loop.guard import ArrivalGuard, DryRunLockActuator
from local_identity_loop.presence import evaluate_history, merge_lan_fast_path
from local_identity_loop.privacy import ProfileStore, hmac_mac, load_or_create_hmac_key
from local_identity_loop.scorecard import SignalScorecard, format_report


def demo(directory):
    rng = random.Random(417)
    def vector():
        return normalize(rng.gauss(0, 1) for _ in range(512))

    alex, jordan, visitor = vector(), vector(), vector()
    gallery = FaceGallery(directory / "gallery.sqlite")
    for name, anchor in (("Alex", alex), ("Jordan", jordan)):
        gallery.add_embedding(name, anchor, role="resident")
    print("Enrolled Alex and Jordan with resident anchors")
    now = 10000
    for weight, expected in [(0.1, False), (1.1, True)]:
        pose = normalize(x + weight*y for x, y in zip(alex, vector()))
        result = gallery.record_sighting(pose, t=now-600, allow_auto_learn=True,
                                        det_score=0.98, face_px=100, sharpness=80)
        assert result["high_confidence"] and result["auto_learned"] == expected
        print(f"Alex high-confidence match {result['max_person_sim']:.3f} · " +
              ("novel angle auto-learned" if expected else "near-duplicate skipped"))
    assert len(gallery.load_gallery()["Alex"]["embeddings"]) == 2
    print("Original anchors preserved")
    profiles = ProfileStore(directory)
    key = load_or_create_hmac_key(directory / "identity.key")
    def phone(number):
        return hmac_mac(key, ":".join(["02", "00", "00", "00", "00", number]))

    device = phone("01")
    rows = [(now-d, {device: dict(state="online", label="iPhone-Demo")}) for d in (480, 420, 360)]
    gallery.record_sighting(visitor, t=now-480)
    engine = AutoEnrollEngine(directory / "enrollment.sqlite", gallery, profiles)
    suggestion, = engine.scan(rows, now=now-360)
    print(suggestion["person"], suggestion["cluster"], suggestion["label"], "pending · no lock access")
    approval = engine.approve_suggestion(suggestion["id"], "Sam", "friend")
    assert not approval["lock_access_granted"] and gallery.match(visitor)["person"] == "Sam"
    assert {r["person"] for r in engine.graph()["identity_links"]} == {"Sam"}
    print("Approved Sam as friend · phone, face and graph linked · no lock access")

    resident = phone("02")
    profiles.link(resident, "Alex", "Demo")
    history = [(now-d, {resident: {"state": "offline"}}) for d in (300, 150, 0)]
    presence = evaluate_history(history, profiles.load(), now)
    assert presence["people"]["Alex"]["state"] == "away"
    merge_lan_fast_path(presence, {resident: dict(t=now, live=True, state="online")}, now)
    guard = ArrivalGuard(["Alex"], data_dir=directory, clock=lambda: now)
    decision = guard.evaluate(now, presence, approach=dict(t=now-1, kind="strict"))
    assert decision["action"] == "verify"
    status = guard.actuate(decision, DryRunLockActuator(),
                           lambda: presence["people"]["Alex"]["state"] == "arriving")
    print("Alex away -> arriving via LAN -> verify ->", status)
    card = SignalScorecard(directory / "scorecard.sqlite")
    trip = card.record_trip("Alex", now, {
        "camera": dict(t=now-1, kind="strict"),
        "lan": dict(t=now, method="ARP + probe"),
        "primary": dict(t=now+8, provider="demo"),
        "ble": dict(t=now+1.5, rssi=-55, surge=12),
        "indoor": dict(t=now+4, presence_flip=True, lux=50, temp=21, heartbeat=True),
        "face": dict(t=now+2, confidence=result["score"], margin=result["margin"],
                     frames_matched=2, face_px=100, high_confidence=True),
    }, status)
    print(format_report(trip, card.compute_trends()))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        demo(Path(temp))
