"""Arrival decisions and explicit actuators. No enrollment policy lives here."""
import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import threading
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager

from ._storage import mutex
from .config import get_data_dir
from .presence import AWAY_MIN_SECONDS, FRESH_SAMPLE_AGE, PHONE_ARM_WINDOW, ha_request, validate_http_url
from .privacy import atomic_write_json, atomic_write_text, read_private_text

CAMERA_ROTATION_GRACE = 15
UNLOCK_COOLDOWN = 300
MAX_PERSISTED_RETURNS = 64


class ArrivalGuard:
    def __init__(self, allowlist=(), *, visual_unlock=False, data_dir=None, clock=time.time):
        if isinstance(allowlist, str):
            raise TypeError("Use a collection of names")
        self.allowlist = frozenset(allowlist)
        self.visual_unlock = visual_unlock is True
        self.clock = clock
        self.directory = get_data_dir(data_dir)
        self.last_poll = self.approach = self.pending = None
        self.reset_at = self.last_unlock = -math.inf
        self.consumed_approaches = set()
        self.consumed_returns = set()
        self._state_lock = threading.RLock()

    def _consumed_returns_file(self):
        return self.directory / "consumed-returns.json"

    def _load_persisted_returns(self):
        path = self._consumed_returns_file()
        if not path.exists() and not path.is_symlink():
            return []
        entries = json.loads(read_private_text(path))
        if not isinstance(entries, list):
            raise ValueError("Invalid consumed-returns state")
        return [tuple(item) for item in entries if isinstance(item, list) and len(item) == 2]

    def _record_persisted_return(self, person, episode):
        entries = self._load_persisted_returns()
        pair = (person, episode)
        if pair not in entries:
            entries.append(pair)
        entries = entries[-MAX_PERSISTED_RETURNS:]
        atomic_write_json(self._consumed_returns_file(), [list(item) for item in entries])

    def evaluate(self, now, presence=None, *, approach=None, exit_at=None, visual=None):
        """Poll at least once per minute. An approach is a {kind,t} event."""
        with self._state_lock:
            return self._evaluate_locked(now, presence, approach=approach, exit_at=exit_at, visual=visual)

    def _evaluate_locked(self, now, presence=None, *, approach=None, exit_at=None, visual=None):
        self.pending = None
        previous, self.last_poll = self.last_poll, now
        if previous is not None and not 0 <= now-previous <= 60:
            self.approach, self.reset_at = None, now
            return {"action": "clock_reset"}
        if approach and approach["kind"] in ("strict", "short", "walkway"):
            if self.reset_at < approach["t"] <= now and now-approach["t"] <= CAMERA_ROTATION_GRACE:
                self.approach = dict(approach)
        if not self.approach or not 0 <= now-self.approach["t"] <= CAMERA_ROTATION_GRACE:
            self.approach = None
            return {"action": "idle"}
        stamp, kind = self.approach["t"], self.approach["kind"]
        if stamp in self.consumed_approaches:
            return {"action": "consumed"}
        if exit_at is not None and stamp-10 <= exit_at <= now+2:
            self.consumed_approaches.add(stamp)
            self.approach = None
            return {"action": "departure_conflict"}
        people = (presence or {}).get("people", {})
        arrivals = []
        if (presence and presence.get("status") == "sampled"
                and 0 <= now-presence["last_sample"] <= FRESH_SAMPLE_AGE):
            for person, state in people.items():
                t = state.get("return_at")
                if (state.get("state") == "arriving" and t is not None
                        and state.get("offline_seconds", 0) >= AWAY_MIN_SECONDS
                        and state.get("away_since") is not None
                        and self.reset_at < t <= now and now-t <= PHONE_ARM_WINDOW
                        and (state.get("source") != "lan" or now-t <= 15)
                        and (kind != "walkway" or (state.get("source") == "lan" and now-t <= 15))):
                    arrivals.append((person, t))
        face = visual or {}
        fresh = (face.get("person") and face.get("t", -math.inf) > self.reset_at
                 and 0 <= now-face["t"] <= CAMERA_ROTATION_GRACE)
        if fresh and face["person"] not in self.allowlist:
            self.consumed_approaches.add(stamp)
            return {"action": "observed_arrival", "person": face["person"]}
        if len(arrivals) > 1 or (arrivals and fresh and arrivals[0][0] != face["person"]):
            self.consumed_approaches.add(stamp)
            return {"action": "ambiguous"}
        expires = stamp + CAMERA_ROTATION_GRACE
        episode = None
        if arrivals:
            person, returned = arrivals[0]
            episode = people[person]["away_since"]
            expires = min(expires, presence["last_sample"] + FRESH_SAMPLE_AGE,
                          returned + (15 if people[person].get("source") == "lan" or kind == "walkway" else PHONE_ARM_WINDOW))
        elif (fresh and self.visual_unlock and kind != "walkway" and face.get("role") == "resident"
              and face.get("high_confidence") is True and face.get("frames_matched", 0) >= 2
              and 0.46 <= face.get("confidence", 0) <= 1):
            person, returned = face["person"], None
            expires = min(expires, face["t"] + CAMERA_ROTATION_GRACE)
        else:
            return {"action": "waiting"}
        if person not in self.allowlist:
            self.consumed_approaches.add(stamp)
            return {"action": "observed_arrival", "person": person}
        if episode is not None and (
            (person, episode) in self.consumed_returns
            or (person, episode) in self._load_persisted_returns()
        ):
            return {"action": "consumed"}
        if now-self.last_unlock < UNLOCK_COOLDOWN:
            self.consumed_approaches.add(stamp)
            return {"action": "cooldown"}
        self.pending = dict(action="verify", person=person, approach=stamp, return_at=returned, at=now,
                            episode=episode, expires=expires)
        return self.pending.copy()

    async def actuate_async(self, decision, actuator, revalidate_unlock):
        """Serialize across processes. Reserve cooldown before any physical write."""
        with self._state_lock:
            if decision != self.pending or not self.pending:
                return "denied"
        stamp_file = self.directory / "last-unlock"
        def gate():
            with self._state_lock:
                if decision != self.pending or decision["person"] not in self.allowlist:
                    return False
                if revalidate_unlock() is not True or decision != self.pending:
                    return False
                now = self.clock()
                if not decision["at"] <= now <= decision["expires"]:
                    return False
                if stamp_file.exists() or stamp_file.is_symlink():
                    if not now-float(read_private_text(stamp_file)) >= UNLOCK_COOLDOWN:
                        return False
                if decision["episode"] is not None:
                    pair = (decision["person"], decision["episode"])
                    if pair in self.consumed_returns or pair in self._load_persisted_returns():
                        return False
                atomic_write_text(stamp_file, str(now))
                self.last_unlock = now
                self.consumed_approaches.add(decision["approach"])
                if decision["episode"] is not None:
                    self.consumed_returns.add((decision["person"], decision["episode"]))
                    self._record_persisted_return(decision["person"], decision["episode"])
                self.pending = None
                return True

        try:
            with mutex(self.directory / "actuator.lock", blocking=False):
                return await actuator.unlock_async(gate)
        except BlockingIOError:
            return "busy"

    def actuate(self, decision, actuator, revalidate_unlock):
        return asyncio.run(self.actuate_async(decision, actuator, revalidate_unlock))


class LockActuator(ABC):
    @abstractmethod
    async def unlock_async(self, revalidate_unlock):
        ...

    def unlock(self, revalidate_unlock):
        return asyncio.run(self.unlock_async(revalidate_unlock))


class DryRunLockActuator(LockActuator):
    async def unlock_async(self, revalidate_unlock):
        if revalidate_unlock() is not True:
            return "denied"
        logging.getLogger(__name__).info("dry_run_would_unlock")
        return "dry_run_would_unlock"


class HomeAssistantLockActuator(LockActuator):
    def __init__(self, base_url, entity_id, bearer_env="HA_TOKEN", *, confirm=True,
                 mqtt_host=None, mqtt_topic=None, mqtt_auth=None, mqtt_tls=None,
                 allow_insecure_http=False):
        validate_http_url(base_url, allow_insecure_http=allow_insecure_http)
        if not re.fullmatch(r"lock\.[a-z0-9_]+", entity_id) or bool(mqtt_host) != bool(mqtt_topic):
            raise ValueError("Configure a valid lock entity and, optionally, both MQTT settings")
        if mqtt_host and mqtt_host not in ("127.0.0.1", "localhost", "::1") and (not mqtt_tls or not mqtt_auth):
            raise ValueError("Remote MQTT lock actuation requires both mqtt_tls and mqtt_auth")
        self.base_url, self.entity_id, self.bearer_env = base_url, entity_id, bearer_env
        self.confirm, self.mqtt_host, self.mqtt_topic = confirm, mqtt_host, mqtt_topic
        self.mqtt_auth, self.mqtt_tls = mqtt_auth, mqtt_tls
        self.allow_insecure_http = allow_insecure_http

    def _state(self):
        return ha_request(self.base_url, "/api/states/" + self.entity_id, self.bearer_env,
                          allow_insecure_http=self.allow_insecure_http)["state"]

    async def unlock_async(self, revalidate_unlock):
        if self.mqtt_host:
            from paho.mqtt.publish import single
        if self._state() != "locked":
            return "not_locked"
        if revalidate_unlock() is not True:
            return "denied"
        if self.mqtt_host:
            single(self.mqtt_topic, payload="UNLOCK", hostname=self.mqtt_host,
                   auth=self.mqtt_auth, tls=self.mqtt_tls, retain=False)
        else:
            ha_request(self.base_url, "/api/services/lock/unlock", self.bearer_env,
                       {"entity_id": self.entity_id}, allow_insecure_http=self.allow_insecure_http)
        if not self.confirm:
            return "sent"
        for _ in range(5):
            if self._state() == "unlocked":
                return "unlocked"
            await asyncio.sleep(0.4)
        return "unconfirmed"


class HomeKitLockActuator(LockActuator):
    """Use a live aiohomekit pairing and (accessory, characteristic) tuples."""
    def __init__(self, pairing, fingerprint, current, target):
        self.pairing, self.fingerprint = pairing, fingerprint
        self.current, self.target = tuple(current), tuple(target)

    @classmethod
    @asynccontextmanager
    async def from_pairing_data(cls, pairing_data, fingerprint, current, target):
        from aiohomekit.controller import Controller
        controller = Controller()
        await controller.async_start()
        try:
            pairing = controller.load_pairing("lock", pairing_data)
            yield cls(pairing, fingerprint, current, target)
        finally:
            await controller.async_stop()

    @staticmethod
    def pairing_fingerprint(pairing):
        data = getattr(pairing, "pairing_data", None) or pairing._pairing_data
        key = bytes.fromhex(data["AccessoryLTPK"])
        if len(key) != 32:
            raise ValueError("Invalid accessory public key")
        return hashlib.sha256(key).hexdigest()

    def _bound(self):
        return hmac.compare_digest(self.pairing_fingerprint(self.pairing), self.fingerprint)

    async def _state(self):
        values = await self.pairing.get_characteristics([self.current])
        entry = values.get(self.current, {})
        return entry.get("value") if not entry.get("status") else None

    async def unlock_async(self, revalidate_unlock):
        if not self._bound():
            return "pairing_mismatch"
        if await self._state() != 1:
            return "not_locked"
        if not self._bound() or revalidate_unlock() is not True:
            return "denied"
        errors = await self.pairing.put_characteristics([(*self.target, 0)])
        if errors:
            return "write_failed"
        for _ in range(5):
            if self._bound() and await self._state() == 0:
                return "unlocked"
            await asyncio.sleep(0.4)
        return "unconfirmed"
