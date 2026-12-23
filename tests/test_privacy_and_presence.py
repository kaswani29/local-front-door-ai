import errno
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_identity_loop.config import get_data_dir, load_config
from local_identity_loop.privacy import (
    ProfileStore, hmac_mac, is_stable_id, load_or_create_hmac_key, normalize_mac,
)
from local_identity_loop.presence import (
    AsymmetricPresenceTracker, HomeAssistantPresenceProvider, LanArpPresenceProvider,
    PresenceHistoryStore, evaluate_history, merge_lan_fast_path, probe_ip_live,
)

MAC = ":".join(["02", "00", "00", "00", "00", "01"])
KEY = hmac_mac(secrets.token_bytes(32), MAC)
PROFILES = {KEY: {"person": "A"}}


def history(times):
    return [(t, {KEY: {"state": "offline"}}) for t in times]


class PrivacyPresenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_config_precedence(self):
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.root), "LOCAL_IDENTITY_DATA_DIR": ""}):
            self.assertEqual(get_data_dir(), self.root / "local-identity-loop")
            os.environ["LOCAL_IDENTITY_DATA_DIR"] = str(self.root)
            self.assertEqual(get_data_dir(), self.root)
            self.assertEqual(get_data_dir("other"), Path("other"))
            config = self.root / "test.json"
            config.write_text(json.dumps({"guard": {"allowlist": ["A"]}}))
            self.assertEqual(load_config(config).guard.allowlist, ["A"])
            self.assertEqual(load_config().lock.actuator, "dry_run")

    def test_key_and_hmac(self):
        path = self.root/"key"
        key = load_or_create_hmac_key(path)
        self.assertEqual(len(key), 32)
        self.assertEqual(load_or_create_hmac_key(path), key)
        self.assertEqual(hmac_mac(key, MAC.replace(":", "-")),
                         hmac.new(key, MAC.encode(), hashlib.sha256).hexdigest()[:32])
        self.assertTrue(is_stable_id(KEY))
        self.assertFalse(is_stable_id("F"*32))
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            link = self.root/"alias"
            link.symlink_to(path)
            with self.assertRaises(PermissionError):
                load_or_create_hmac_key(link)
            path.chmod(0o640)
            with self.assertRaises(PermissionError):
                load_or_create_hmac_key(path)

    def test_invalid_identifiers_and_private_storage(self):
        for raw in (":".join(["01"]*6), "0"*12, "", None, "xx"):
            self.assertIsNone(normalize_mac(raw))
        store = ProfileStore(self.root)
        store.link(KEY, "A", "mobile")
        self.assertNotIn(MAC, store.path.read_text())
        with self.assertRaises(ValueError):
            store.link(MAC, "A")
        with self.assertRaises(ValueError):
            store.link(KEY, "A", MAC)
        db = PresenceHistoryStore(self.root/"presence.sqlite")
        db.record(10, {KEY: dict(state="online", label="demo", raw=MAC)})
        self.assertNotIn(MAC, str(db.rows()))
        with self.assertRaises(ValueError):
            db.record(11, {MAC: dict(state="offline")})

    def test_neighbor_platforms_and_probe(self):
        text = (f"? (192.0.2.1) at {MAC} on en0\n192.0.2.2 dev eth0 lladdr {MAC} REACHABLE\n"
                f"? (192.0.2.3) at {MAC} [ether] on eth0\n{ipaddress.IPv6Address(1)}%en0 {MAC} en0\n")
        parsed = list(LanArpPresenceProvider.parse(text))
        self.assertEqual(len(parsed), 4)
        key = secrets.token_bytes(32)
        provider = LanArpPresenceProvider(key, table=lambda: parsed, probe=lambda ip: True)
        self.assertEqual(list(provider.observe(0)), [hmac_mac(key, MAC)])
        with patch("socket.create_connection", side_effect=ConnectionRefusedError(errno.ECONNREFUSED, "refused")):
            self.assertTrue(probe_ip_live("192.0.2.1"))

    def test_boundaries_gap_return_and_freshness(self):
        tracker = AsymmetricPresenceTracker()
        for times in ([0, 149, 299], [0, 300], [0, 120, 290, 300]):
            result = tracker.evaluate_history(history(times), PROFILES, times[-1])
            self.assertNotEqual(result["people"]["A"]["state"], "away")
        rows = history([0, 150, 300])
        self.assertEqual(evaluate_history(rows, PROFILES, 300)["people"]["A"]["state"], "away")
        self.assertEqual(evaluate_history(rows, PROFILES, 346)["status"], "stale")
        self.assertEqual(evaluate_history([], PROFILES, 300)["status"], "no_data")
        rows.append((310, {KEY: {"state": "online"}}))
        self.assertEqual(evaluate_history(rows, PROFILES, 310)["people"]["A"]["state"], "arriving")

    def test_fast_path_never_demotes_or_uses_cache(self):
        result = evaluate_history(history([0, 150, 300]), PROFILES, 300)
        for t, live in [(284, True), (300, False)]:
            merge_lan_fast_path(result, {KEY: dict(state="online", t=t, live=live)}, 300)
            self.assertEqual(result["people"]["A"]["state"], "away")
        merge_lan_fast_path(result, {KEY: dict(state="online", t=300, live=True)}, 300)
        self.assertEqual(result["people"]["A"]["state"], "arriving")
        home = evaluate_history(history([0]), PROFILES, 0)
        for state in ("online", "offline"):
            merge_lan_fast_path(home, {KEY: dict(state=state, t=0, live=True)}, 0)
            self.assertEqual(home["people"]["A"]["state"], "home")

    @patch("urllib.request.build_opener")
    def test_ha(self, opener):
        p = HomeAssistantPresenceProvider("https://192.0.2.1", {"device_tracker.demo": KEY})
        response = opener.return_value.open.return_value.__enter__.return_value
        with patch.dict(os.environ, {"HA_TOKEN": secrets.token_hex()}):
            for state, expected in (("home", "online"), ("not_home", "offline")):
                response.read.return_value = json.dumps([dict(entity_id="device_tracker.demo", state=state)])
                self.assertEqual(p.observe(0)[KEY]["state"], expected)
        self.assertTrue(opener.return_value.open.call_args.args[0].full_url.endswith("/api/states"))

    def test_repository_contains_only_documentation_addresses(self):
        import re
        root = Path(__file__).resolve().parents[1]
        paths = [root / name for name in (
            "README.md", "LICENSE", "Dockerfile", "docker-compose.yml", ".gitignore",
            ".dockerignore", ".gitattributes", "pyproject.toml", "repository.yaml",
        )]
        for folder in ("src/local_identity_loop", "tests", "examples", "deploy", "scripts",
                       ".github/workflows", "addon", "blueprints"):
            paths.extend(p for p in (root / folder).rglob("*")
                         if p.is_file() and (p.name == "Dockerfile" or
                                             p.suffix in (".py", ".sh", ".yaml", ".yml", ".sha256")))
        for path in paths:
            with self.subTest(file=path.name):
                data = path.read_text(encoding="utf-8")
                self.assertNotRegex(data, r"(?i)([0-9a-f]{2}:){5}")
                self.assertNotRegex(data, r"(?i)(token|password|secret)\s*=")
                self.assertNotRegex(data, r"/(Users|Volumes)/")
                for ip in re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", data):
                    self.assertTrue(ip == "127.0.0.1" or ip.startswith(
                        ("192.0.2.", "198.51.100.", "203.0.113.")))

    def test_lan_probe_rejects_reassigned_address(self):
        replacement = ":".join(["02", "00", "00", "00", "00", "02"])
        snapshots = iter([[("192.0.2.1", MAC)], [("192.0.2.1", replacement)]])
        provider = LanArpPresenceProvider(secrets.token_bytes(32), table=lambda: next(snapshots),
                                         probe=lambda ip: True)
        self.assertEqual(provider.observe(0), {})

    def test_extended_mac_label_filtering_and_ha_https_validation(self):
        from local_identity_loop.privacy import safe_label
        for bad in ("_".join(["02", "00", "00", "00", "00", "01"]), ".".join(["0200", "0000", "0001"])):
            with self.assertRaises(ValueError):
                safe_label(bad)
        self.assertEqual(safe_label("Alex Phone"), "Alex Phone")
        with self.assertRaises(ValueError):
            HomeAssistantPresenceProvider("http://192.0.2.1", {"device_tracker.demo": KEY})
        with self.assertRaises(ValueError):
            HomeAssistantPresenceProvider("https://192.0.2.1", {"device_tracker.demo/../x": KEY})
        if os.name == "posix":
            store = ProfileStore(self.root)
            target = self.root / "other.json"
            target.write_text("{}")
            store.path.symlink_to(target)
            with self.assertRaises(PermissionError):
                store.load()
