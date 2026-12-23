import hashlib
import secrets
import socket
import ssl
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from local_identity_loop.secure_rtsp import (
    ArpCameraResolver, CertPinStore, PinnedRTSPRelay, build_relay_url, is_rtsps,
    parse_neighbors, parse_rtsps_endpoint,
)


class TransportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"cert.pin"
        self.store = CertPinStore(self.path)
        self.url = "rtsps://192.0.2.2:7441/live"

    def test_parse_without_caching_userinfo(self):
        info = secrets.token_urlsafe()
        url = "rtsps://" + info + "@192.0.2.2/live?stream=1"
        self.assertTrue(is_rtsps(url))
        import urllib.parse
        with patch("local_identity_loop.secure_rtsp.urlsplit", wraps=urllib.parse.urlsplit) as split:
            self.assertEqual(parse_rtsps_endpoint(url), ("192.0.2.2", 322))
            self.assertNotIn(info, str(split.call_args))
        self.assertEqual(build_relay_url(url, 5555), f"rtsp://{info}@127.0.0.1:5555/live?stream=1")
        with self.assertRaises(ValueError) as exc:
            parse_rtsps_endpoint(url.replace("/live", ":bad/live"))
        self.assertNotIn(info, str(exc.exception))

    def test_tofu_race_and_replacement(self):
        def attempt(der):
            try:
                return self.store.save(der)
            except ssl.SSLError:
                return None
        with ThreadPoolExecutor(2) as pool:
            winners = [d for d in pool.map(attempt, (b"first", b"second")) if d]
        self.assertEqual(winners, [self.store.load()])
        with self.assertRaises(ssl.SSLError):
            self.store.save(b"changed")
        self.assertEqual(self.store.load(), winners[0])
        self.store.save(b"changed", replace=True)
        self.assertEqual(self.store.load(), hashlib.sha256(b"changed").hexdigest())

    def test_no_client_read_before_verification(self):
        self.store.save(b"trusted")
        client, peer = Mock(), Mock()
        peer.getpeercert.return_value = b"changed"
        with patch("local_identity_loop.secure_rtsp._tls", return_value=nullcontext(peer)):
            with self.assertRaises(ssl.SSLError):
                PinnedRTSPRelay(self.url, self.path).forward(client)
        client.recv.assert_not_called()
        peer.send.assert_not_called()
        peer.sendall.assert_not_called()

    def test_pinned_bidirectional_forwarding(self):
        self.store.save(b"trusted")
        relay = PinnedRTSPRelay(self.url, self.path)
        local, client = socket.socketpair()
        raw, camera = socket.socketpair()
        for sock in (local, client, raw, camera):
            self.addCleanup(sock.close)
            sock.settimeout(2)
        peer = Mock(wraps=raw)
        peer.getpeercert = Mock(return_value=b"trusted")
        with patch("local_identity_loop.secure_rtsp._tls", return_value=nullcontext(peer)):
            thread = threading.Thread(target=relay.forward, args=(client,), daemon=True)
            thread.start()
            try:
                local.sendall(b"request")
                self.assertEqual(camera.recv(20), b"request")
                camera.sendall(b"reply")
                self.assertEqual(local.recv(20), b"reply")
            finally:
                relay.stop.set()
                local.shutdown(socket.SHUT_WR)
                thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_dhcp_rediscovery_and_ambiguity(self):
        mac = ":".join(["02","00","00","00","00","01"])
        lines = [f"? (192.0.2.1) at {mac} on en0"]
        resolver = ArpCameraResolver(table=lambda: parse_neighbors("\n".join(lines)), probe=lambda *_: True)
        self.assertEqual(resolver.resolve("192.0.2.1"), "192.0.2.1")
        lines[:] = [f"192.0.2.2 dev eth0 lladdr {mac} REACHABLE"]
        self.assertEqual(resolver.resolve("192.0.2.1"), "192.0.2.2")
        lines.append(f"? (192.0.2.3) at {mac} on en0")
        with self.assertRaises(RuntimeError):
            resolver.resolve("192.0.2.1")

    def test_bounded_and_rate_limited(self):
        probe = Mock()
        resolver = ArpCameraResolver(table=lambda: [], probe=probe, expected_id="missing", clock=lambda: 10)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                resolver.resolve("192.0.2.1")
        self.assertEqual(probe.call_count, 256)
