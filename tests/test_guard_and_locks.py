import secrets
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from local_identity_loop.guard import (
    ArrivalGuard, DryRunLockActuator, HomeAssistantLockActuator, HomeKitLockActuator,
)
from local_identity_loop.presence import evaluate_history, merge_lan_fast_path


def arrival(t=300, person="A"):
    key = secrets.token_hex(16)
    history = [(t-d, {key: {"state": "offline"}}) for d in (300, 150, 0)]
    result = evaluate_history(history, {key: {"person": person}}, t)
    return merge_lan_fast_path(result, {key: dict(t=t, live=True, state="online")}, t)


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 300
        self.guard = ArrivalGuard(["A"], data_dir=temp.name, clock=lambda: self.now)
        self.camera = dict(t=300, kind="strict")

    def test_presence_rotation_and_dry_run(self):
        self.assertEqual(self.guard.evaluate(300, approach=self.camera)["action"], "waiting")
        decision = self.guard.evaluate(315, arrival())
        self.now = 315
        self.assertEqual(decision["action"], "verify")
        dry = DryRunLockActuator()
        self.assertEqual(self.guard.actuate(decision, dry, lambda: False), "denied")
        self.assertEqual(self.guard.actuate(decision, dry, lambda: True), "dry_run_would_unlock")
        self.assertEqual(self.guard.actuate(decision, dry, lambda: True), "denied")
        self.assertEqual(self.guard.evaluate(315, arrival())["action"], "consumed")
        same_episode = arrival()
        same_episode["people"]["A"]["return_at"] = 316
        self.assertEqual(self.guard.evaluate(316, same_episode, approach=dict(t=316, kind="short"))["action"], "consumed")
        self.assertEqual(self.guard.evaluate(317, arrival(317), approach=dict(t=317, kind="short"))["action"], "cooldown")

    def test_grace_and_clock_recovery(self):
        self.guard.evaluate(300, approach=self.camera)
        self.assertEqual(self.guard.evaluate(316, arrival())["action"], "idle")
        self.assertEqual(self.guard.evaluate(377, arrival(377))["action"], "clock_reset")
        self.assertEqual(self.guard.evaluate(310, arrival())["action"], "clock_reset")
        self.assertEqual(self.guard.evaluate(311, arrival(), approach=self.camera)["action"], "idle")

    def test_departure_invalidates_pending(self):
        decision = self.guard.evaluate(300, arrival(), approach=self.camera)
        self.assertEqual(self.guard.evaluate(301, arrival(), exit_at=290)["action"], "departure_conflict")
        self.assertEqual(self.guard.actuate(decision, DryRunLockActuator(), lambda: True), "denied")
        self.assertEqual(self.guard.evaluate(302, arrival(), approach=self.camera)["action"], "consumed")

    def test_walkway_and_observed(self):
        self.assertEqual(self.guard.evaluate(300, arrival(), approach=dict(t=300, kind="walkway"))["action"], "verify")
        result = self.guard.evaluate(301, arrival(301, "B"), approach=dict(t=301, kind="short"))
        self.assertEqual(result["action"], "observed_arrival")

    def test_visual_requires_opt_in_and_resident(self):
        face = dict(person="A", t=300, high_confidence=True, role="resident", frames_matched=2, confidence=.46)
        self.assertEqual(self.guard.evaluate(300, approach=self.camera, visual=face)["action"], "waiting")
        guard = ArrivalGuard(["A"], visual_unlock=True)
        for change in (dict(frames_matched=1), dict(confidence=.45), dict(role="friend"), dict(high_confidence=False)):
            self.assertEqual(guard.evaluate(300, approach=self.camera, visual=face | change)["action"], "waiting")
        self.assertEqual(guard.evaluate(300, visual=face)["action"], "verify")
        self.assertEqual(guard.evaluate(300, visual=face | dict(person="B"))["action"], "observed_arrival")

    @patch("local_identity_loop.guard.ha_request")
    def test_home_assistant_order(self, request):
        lock = HomeAssistantLockActuator("https://192.0.2.5", "lock.entry")
        request.side_effect = [dict(state="unknown"), dict(state="locked"), dict(state="locked"),
                               [], dict(state="unlocked")]
        self.assertEqual(lock.unlock(lambda: True), "not_locked")
        self.assertEqual(lock.unlock(lambda: False), "denied")
        self.assertEqual(lock.unlock(lambda: True), "unlocked")
        self.assertEqual(request.call_args_list[3].args[1], "/api/services/lock/unlock")
        self.assertEqual(request.call_count, 5)

    def test_homekit_binding_and_gate(self):
        pairing = Mock(pairing_data={"AccessoryLTPK": secrets.token_hex(32)})
        pairing.get_characteristics = AsyncMock(side_effect=[{(1,2): dict(value=v)} for v in (0,1,1,0)])
        pairing.put_characteristics = AsyncMock(return_value={})
        create = lambda digest: HomeKitLockActuator(pairing, digest, (1,2), (1,3))
        self.assertEqual(create(secrets.token_hex(32)).unlock(lambda: True), "pairing_mismatch")
        pairing.get_characteristics.assert_not_called()
        lock = create(HomeKitLockActuator.pairing_fingerprint(pairing))
        self.assertEqual(lock.unlock(lambda: True), "not_locked")
        self.assertEqual(lock.unlock(lambda: False), "denied")
        pairing.put_characteristics.assert_not_called()
        self.assertEqual(lock.unlock(lambda: True), "unlocked")
        pairing.put_characteristics.assert_awaited_once_with([(1,3,0)])

    def test_repeated_lan_replies_same_absence_and_shared_cooldown(self):
        first = self.guard.evaluate(300, arrival(), approach=self.camera)
        dry = DryRunLockActuator()
        self.assertEqual(self.guard.actuate(first, dry, lambda: True), "dry_run_would_unlock")
        same = arrival()
        same["people"]["A"]["return_at"] = 305
        next_approach = dict(t=305, kind="strict")
        self.assertEqual(self.guard.evaluate(305, same, approach=next_approach)["action"], "consumed")
        other = ArrivalGuard(["A"], data_dir=self.guard.directory, clock=lambda: 305)
        pending = other.evaluate(305, arrival(305), approach=next_approach)
        self.assertEqual(other.actuate(pending, dry, lambda: True), "denied")

    def test_freshness_rechecked_at_write(self):
        visual = dict(person="A", t=285, role="resident", confidence=.8,
                      high_confidence=True, frames_matched=2)
        guard = ArrivalGuard(["A"], visual_unlock=True, data_dir=self.guard.directory, clock=lambda: 301)
        pending = guard.evaluate(300, approach=self.camera, visual=visual)
        self.assertEqual(pending["action"], "verify")
        self.assertEqual(guard.actuate(pending, DryRunLockActuator(), lambda: True), "denied")

    def test_incomplete_return_evidence(self):
        data = arrival()
        data["people"]["A"]["offline_seconds"] = 299
        self.assertEqual(self.guard.evaluate(300, data, approach=self.camera)["action"], "waiting")

    def test_persisted_consumed_return_survives_restart_and_lock_transport_validation(self):
        first = self.guard.evaluate(300, arrival(300), approach=self.camera)
        self.assertEqual(self.guard.actuate(first, DryRunLockActuator(), lambda: True), "dry_run_would_unlock")
        # Even after cooldown expires on a restarted guard, the same away_since=0 episode stays consumed.
        restarted = ArrivalGuard(["A"], data_dir=self.guard.directory, clock=lambda: 700)
        replayed = arrival(300)
        replayed["last_sample"] = 700
        replayed["people"]["A"]["return_at"] = 700
        self.assertEqual(restarted.evaluate(700, replayed, approach=dict(t=700, kind="strict"))["action"], "consumed")
        for bad_url in ("http://192.0.2.5", "file:///etc/hosts"):
            with self.assertRaises(ValueError):
                HomeAssistantLockActuator(bad_url, "lock.entry")
        for bad_entity in ("lock.entry/../other", "lock.entry?x=1", "switch.entry"):
            with self.assertRaises(ValueError):
                HomeAssistantLockActuator("https://192.0.2.5", bad_entity)
        with self.assertRaises(ValueError):
            HomeAssistantLockActuator("https://192.0.2.5", "lock.entry", mqtt_host="192.0.2.6", mqtt_topic="lock/cmd")
