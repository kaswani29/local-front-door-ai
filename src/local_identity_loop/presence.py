"""Presence observations. Missing or stale evidence cannot establish absence."""
import errno
import ipaddress
import json
import os
import re
import socket
import time
import urllib.request
from abc import ABC, abstractmethod
from collections import defaultdict
from urllib.parse import urlsplit

from ._storage import Database
from .privacy import hmac_mac, is_stable_id, safe_label
from .secure_rtsp import neighbor_table, parse_neighbors, ping

AWAY_MIN_SECONDS = 300
AWAY_MIN_SAMPLES = 3
MAX_SAMPLE_GAP = 150
FRESH_SAMPLE_AGE = 45
PHONE_ARM_WINDOW = 180
HISTORY_LOOKBACK = 86400


def _validate(devices):
    clean = {}
    for key, item in devices.items():
        if not is_stable_id(key) or item["state"] not in ("online", "offline"):
            raise ValueError("Expected keyed online/offline observations")
        clean[key] = {"state": item["state"], "label": safe_label(item.get("label", ""))}
    return clean


class PresenceHistoryStore(Database):
    schema = "CREATE TABLE IF NOT EXISTS samples(t REAL PRIMARY KEY, json_devices TEXT NOT NULL)"

    def record(self, t, devices):
        with self.connect(True) as db:
            db.execute("INSERT OR REPLACE INTO samples VALUES(?,?)", (t, json.dumps(_validate(devices))))

    def rows(self, since=0):
        with self.connect() as db:
            return [(t, json.loads(raw)) for t, raw in db.execute(
                "SELECT * FROM samples WHERE t>=? ORDER BY t", (since,))]


def evaluate_history(rows, profiles, now, arm_window=PHONE_ARM_WINDOW):
    samples = sorted((t, d) for t, d in dict(rows).items() if now-HISTORY_LOOKBACK <= t <= now)
    last = samples[-1][0] if samples else None
    status = "no_data" if last is None else "stale" if now-last > FRESH_SAMPLE_AGE else "sampled"
    people = {}
    groups = defaultdict(list)
    for key, profile in profiles.items():
        groups[profile["person"]].append(key)
    for person, keys in groups.items():
        start = previous = returned = episode = None
        count = duration = 0
        state = "unknown"
        for t, devices in samples:
            if previous is not None and t-previous > MAX_SAMPLE_GAP:
                start = returned = episode = None
                count = duration = 0
                state = "unknown"
            previous = t
            states = [devices.get(k, {}).get("state") for k in keys]
            if "online" in states:
                if state == "away":
                    returned, episode = t, start
                state = "arriving" if returned is not None and now-returned <= arm_window else "home"
                start = None
                count = 0
            elif all(s == "offline" for s in states):
                returned = episode = None
                if start is None:
                    start = t
                count += 1
                duration = t-start
                state = "away" if duration >= AWAY_MIN_SECONDS and count >= AWAY_MIN_SAMPLES else "home"
            else:
                state, start, returned, episode, count, duration = "unknown", None, None, None, 0, 0
        people[person] = dict(state=state if status == "sampled" else "unknown", keys=keys,
                              offline_seconds=duration, offline_samples=count, return_at=returned,
                              away_since=start if state == "away" else episode)
    return dict(status=status, last_sample=last, people=people)


def merge_lan_fast_path(result, lan_data, now, arm_window=PHONE_ARM_WINDOW):
    """Use only active replies. A passive neighbor-table record is insufficient."""
    if result["status"] != "sampled" or not 0 <= now-result["last_sample"] <= FRESH_SAMPLE_AGE:
        return result
    for info in result["people"].values():
        if (info["state"] != "away" or info["offline_seconds"] < AWAY_MIN_SECONDS
                or info["offline_samples"] < AWAY_MIN_SAMPLES):
            continue
        for key in info["keys"]:
            reply = lan_data.get(key, {})
            stamp = reply.get("t")
            if (reply.get("live") is True and reply.get("state") == "online"
                    and stamp is not None and 0 <= now-stamp <= min(15, arm_window)):
                info.update(state="arriving", return_at=stamp, source="lan")
                break
    return result


class AsymmetricPresenceTracker:
    evaluate_history = staticmethod(evaluate_history)
    merge_lan_fast_path = staticmethod(merge_lan_fast_path)


class PresenceProvider(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @abstractmethod
    def observe(self, now) -> dict[str, dict]:
        ...


def probe_ip_live(ip_str, timeout=0.35):
    ip = str(ipaddress.ip_address(ip_str))
    try:
        with socket.create_connection((ip, 62078), timeout=timeout):
            return True
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED:
            return True
    return ping(ip, timeout)


class LanArpPresenceProvider(PresenceProvider):
    """On-link ARP/NDP live probes. Use for fast-return acceleration and visit review,
    not as the sole authoritative absence source for physical lock actuation."""
    name = "lan"
    parse = staticmethod(parse_neighbors)

    def __init__(self, key_bytes, tracked=None, table=neighbor_table, probe=probe_ip_live):
        self.key_bytes, self.tracked = key_bytes, tracked or {}
        self.table, self.probe = table, probe

    def observe(self, now):
        # A configured device with no current neighbor is unknown, never assumed offline.
        def neighbors():
            by_ip = defaultdict(set)
            for ip, mac in self.table():
                by_ip[ip].add(hmac_mac(self.key_bytes, mac))
            return by_ip

        observations = []
        for ip, keys in neighbors().items():
            if len(keys) != 1:
                continue
            key = next(iter(keys))
            if not self.tracked or key in self.tracked:
                observations.append((ip, key, self.probe(ip)))
        # A stale entry may have directed the probe to a new DHCP lease.
        refreshed = neighbors()
        devices = {}
        for ip, key, live in observations:
            if refreshed[ip] != {key} or devices.get(key, {}).get("live"):
                continue
            devices[key] = dict(state="online" if live else "offline", live=live,
                                t=now, label=safe_label(self.tracked.get(key, "")))
        return devices


class MDNSWatcher:
    """Call on_change to trigger a fresh keyed LAN check, never trust mDNS alone."""
    def __init__(self, on_change, service="_services._dns-sd._udp.local."):
        from zeroconf import ServiceBrowser, Zeroconf
        self.client = Zeroconf()
        self.browser = ServiceBrowser(self.client, service, handlers=[lambda **kw: on_change(time.time())])

    def close(self):
        self.browser.cancel()
        self.client.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise PermissionError("Refusing credential redirect")


def validate_http_url(url, *, allow_insecure_http=False, allow_loopback_http=False) -> str:
    if not isinstance(url, str) or any(ord(c) < 33 for c in url):
        raise ValueError("Invalid HTTP URL")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL must include a host without embedded credentials")
    if scheme == "https":
        return url
    is_loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
    if scheme == "http" and (allow_insecure_http or (allow_loopback_http and is_loopback)):
        return url
    raise ValueError("HTTPS is required for credential-bearing requests")


def ha_request(base_url, path, bearer_env, data=None, *, allow_insecure_http=False):
    clean_base = validate_http_url(base_url, allow_insecure_http=allow_insecure_http).rstrip("/")
    req = urllib.request.Request(clean_base + path,
        data=None if data is None else json.dumps(data).encode(),
        headers={"Authorization": "Bearer " + os.environ[bearer_env], "Content-Type": "application/json"})
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=5) as response:
        return json.load(response)


class HomeAssistantPresenceProvider(PresenceProvider):
    name = "home_assistant"

    def __init__(self, base_url, entities, bearer_env="HA_TOKEN", *, allow_insecure_http=False):
        validate_http_url(base_url, allow_insecure_http=allow_insecure_http)
        if any(not re.fullmatch(r"device_tracker\.[a-z0-9_]+", k) or not is_stable_id(v) for k, v in entities.items()):
            raise ValueError("Map device_tracker entities to stable IDs")
        self.base_url, self.entities, self.bearer_env = base_url, entities, bearer_env
        self.allow_insecure_http = allow_insecure_http

    def observe(self, now):
        states = {"home": "online", "not_home": "offline"}
        rows = ha_request(self.base_url, "/api/states", self.bearer_env,
                          allow_insecure_http=self.allow_insecure_http)
        return _validate({self.entities[r["entity_id"]]: {"state": states[r["state"]], "label": r["entity_id"]}
                          for r in rows if r["entity_id"] in self.entities and r["state"] in states})


class CallbackPresenceProvider(PresenceProvider):
    name = "callback"

    def __init__(self, callback):
        self.callback = callback

    def observe(self, now):
        return _validate(self.callback(now))


class CustomRouterPresenceProvider(CallbackPresenceProvider):
    name = "router"
