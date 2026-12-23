import ast
import html
import http.client
import inspect
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from local_identity_loop import _dashboard, cli, web_ui
from local_identity_loop.config import LoopConfig
from local_identity_loop.scorecard import FIELDS

APPROVE = "/api/enroll/approve"
DISMISS = "/api/enroll/dismiss"
JSON = "application/json"
FORM = "application/x-www-form-urlencoded"


class ServerTests(unittest.TestCase):
    def test_host_validation(self):
        for host in ("127.0.0.1", "::1", "localhost"):
            self.assertIn(web_ui.validate_host(host), ("127.0.0.1", "::1"))
        with patch("socket.getaddrinfo", return_value=[(None, None, None, "", ("192.0.2.10", 0))]) as dns:
            for host in (".".join(["0"]*4), "::", "192.0.2.10", "example.com"):
                with self.subTest(host=host), self.assertRaises(ValueError):
                    web_ui.create_server(None, None, host=host, port=0)
            dns.assert_not_called()
            self.assertEqual(web_ui.validate_host("example.com", True), "192.0.2.10")
            self.assertEqual(web_ui.validate_host("::", True), "::")

    def test_cli_and_interrupt_cleanup(self):
        args = cli.parser().parse_args(["ui", "--demo", "--port", "8765"])
        self.assertEqual((args.host, args.port, args.demo), ("127.0.0.1", 8765, True))
        self.assertFalse(args.i_understand_lan_exposure)
        args = cli.parser().parse_args(["ui", "--host", "::", "--i-understand-lan-exposure"])
        self.assertTrue(args.i_understand_lan_exposure)
        with patch.object(web_ui, "create_server") as factory, patch("builtins.print") as output:
            server = factory.return_value.__enter__.return_value
            server.server_name, server.server_port = "::", 8765
            server.serve_forever.side_effect = KeyboardInterrupt
            cli.run(args)
            self.assertTrue(factory.call_args.kwargs["allow_lan"])
            self.assertIn("http://[::]:8765", output.call_args.args[0])
            factory.return_value.__exit__.assert_called_once()

    def test_no_actuation_imports(self):
        for module in (web_ui, _dashboard):
            source = inspect.getsource(module)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    self.assertNotRegex(ast.unparse(node), r"guard|ArrivalGuard|Actuator")


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paired = False
        self.server = self.start_server(demo=True)
        self.engine = self.server.engine
        self.csrf = self.server.csrf

    def start_server(self, demo):
        try:
            server = web_ui.create_server(self.root, LoopConfig(), port=0, demo=demo)
        except PermissionError:
            # Some offline sandboxes forbid even loopback bind. Exercise the same
            # threaded HTTP handler over a local socket pair in that case.
            with patch.object(web_ui.ReviewServer, "server_bind"), patch.object(
                    web_ui.ReviewServer, "server_activate"):
                server = web_ui.create_server(self.root, LoopConfig(), port=0, demo=demo)
            server.server_name, server.server_port = server.server_address
            self.paired = True
        self.addCleanup(server.server_close)
        if not self.paired:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,))
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
        return server

    def request(self, path="/", data=None, *, headers=None, mime=JSON, expected=200):
        server = self.server
        conn = http.client.HTTPConnection(*server.server_address, timeout=5)
        if self.paired:
            conn.sock, peer = socket.socketpair()
            conn.sock.settimeout(5)
            server.process_request(peer, ("127.0.0.1", 0))
        try:
            if isinstance(data, dict):
                data = json.dumps(data) if mime == JSON else urlencode(data)
            conn.request("GET" if data is None else "POST", path, data,
                         {"Content-Type": mime, **(headers or {})})
            response = conn.getresponse()
            body = response.read().decode()
            self.assertEqual(response.status, expected, body[:200])
            for key, value in (("Content-Security-Policy", web_ui.CSP), ("X-Content-Type-Options", "nosniff"),
                               ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
                               ("Cache-Control", "no-store"), ("Server", "local-front-door-ai")):
                self.assertEqual(response.getheader(key), value)
            self.headers = response.headers
            if body and response.headers.get_content_type() == JSON:
                return json.loads(body)
            return body
        finally:
            conn.close()

    def test_demo_and_security_posture(self):
        page = self.request()
        for text in ("Security Posture", "Pending Review", "Face Gallery Inspector", "DEMO",
                     "6-Signal Arrival Scorecard", "Zero Lock Endpoints", "max_sim &lt; 0.82",
                     "Visitor-1", "Visitor-2", "Person #1", "Dog Walker", "Evening Visit",
                     "iPhone-Guest", "Pixel-Guest", "HMAC-SHA256 Ready", "Dry-Run Only",
                     "0.0s FIRST", "+9.0s", "dry_run_would_unlock", "improving", "steady"):
            self.assertIn(text, page)
        self.assertEqual(page.count('<svg class="bar"'), 6)
        for directive in ("default-src 'none'", "connect-src 'self'", "frame-ancestors 'none'",
                          "form-action 'self'", "base-uri 'none'"):
            self.assertIn(directive, self.headers["Content-Security-Policy"])
        self.assertNotRegex(page, r'innerHTML|(?:src|href)="https?://|<option>resident')
        self.assertRegex(self.csrf, "^[0-9a-f]{64}$")
        self.assertIn(f'name="csrf_token" value="{self.csrf}"', page)
        state = self.request("/api/state")
        self.assertTrue(state["demo"])
        self.assertEqual(len(state["pending"]), 2)
        self.assertEqual(set(state["trip"]["signals"]), set(FIELDS))
        self.assertEqual(state["people"], [dict(name="Alex", role="resident", anchors=5, learned=9),
                                           dict(name="Jordan", role="resident", anchors=3, learned=0)])
        for row in self.engine.suggestions():
            self.assertNotIn(row["device"], page + str(state))
            self.assertIn(row["device"][:8] + "…", page)
        self.assertEqual(self.request("/favicon.ico", expected=204), "")
        self.assertFalse(list(self.root.iterdir()))

    def test_empty_live_store_and_demo_cleanup(self):
        demo = self.server
        self.server = self.start_server(demo=False)
        self.assertNotEqual(demo.csrf, self.server.csrf)
        if not self.paired:
            demo.shutdown()
        demo.close()
        self.assertFalse(demo.directory.exists())
        page = self.request()
        for text in ("No pending suggestions", "No trips recorded", "Not Initialized"):
            self.assertIn(text, page)
        self.assertFalse((self.root / "identity.key").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_permissions_are_live(self):
        self.assertIn("0600 Owner-Only", self.request())
        for filename in ("identity.key", "gallery.sqlite"):
            path = self.server.directory / filename
            path.chmod(0o640)
            self.assertIn("Check permissions", self.request())
            path.chmod(0o600)

    def test_csrf_and_host(self):
        self.request(headers={"Host": "example.com"}, expected=403)
        for path in (APPROVE, DISMISS):
            for headers in ({}, {"X-CSRF-Token": "bad"}):
                result = self.request(path, dict(id=1, name="Sam"), headers=headers, expected=403)
                self.assertIn("CSRF", result["error"])
            self.request(path, {"id": 1, "csrf_token": "☃"}, expected=403)
        self.assertEqual(len(self.engine.suggestions("pending")), 2)

    def test_escaped_content(self):
        bad = '<script>alert(1)</script>"&'
        with self.engine.connect(True) as db:
            db.execute("UPDATE suggestions SET label=?,schedule=?,cluster=?,person=?", [bad]*4)
        self.engine.gallery.ensure_person(bad)
        self.server.card.record_trip(bad, 1e10, {"camera": dict(t=1e10, kind=bad)}, bad)
        self.server.cfg.lock.actuator = bad
        page = self.request()
        self.assertNotIn("<script>alert", page)
        self.assertGreaterEqual(page.count(html.escape(bad)), 13)
        self.assertIn("miss", page)

    def test_lock_and_unknown_routes(self):
        for path in ("/api/lock/unlock", "/api/unlock", "/unlock", "/lock", "/api/actuate", "/other"):
            self.request(path, expected=404)
            self.request(path, {"id": 1, "csrf_token": self.csrf}, expected=404)
        self.request(APPROVE, expected=404)
        self.request("/api/state", {}, expected=404)
        self.assertEqual(len(self.engine.suggestions("pending")), 2)

    def test_review_and_conflicts(self):
        first, second = self.engine.suggestions()
        headers = {"X-CSRF-Token": self.csrf}
        self.server.cfg.guard.allowlist.append("Reserved")
        original = self.engine.profiles.load()
        for name, role in (("Alex", "friend"), ("Reserved", "helper"), (" ", "friend"),
                           ("Sam", "resident"), ("Sam", "invalid"), (None, "visitor")):
            self.request(APPROVE, dict(suggestion_id=first["id"], name=name, role=role),
                         headers=headers, expected=400)
        self.assertEqual(original, self.engine.profiles.load())
        self.assertEqual(len(self.engine.suggestions("pending")), 2)
        data = dict(suggestion_id=first["id"], name="Sam", role="helper")
        result = self.request(APPROVE, data, headers=headers)
        self.assertIs(result["lock_access_granted"], False)
        self.assertEqual(self.engine.profiles.load()[first["device"]]["person"], "Sam")
        self.assertEqual(self.engine.gallery.load_gallery()["Sam"]["role"], "helper")
        self.request(APPROVE, data, headers=headers, expected=400)
        self.request(APPROVE, dict(data, suggestion_id=second["id"]), headers=headers, expected=400)
        form = {"suggestion_id": second["id"], "csrf_token": self.csrf}
        self.assertEqual(self.request(DISMISS, form, mime=FORM)["status"], "dismissed")
        self.request(DISMISS, form, mime=FORM, expected=400)
        self.assertEqual(self.engine.suggestions("dismissed")[0]["id"], second["id"])
        self.assertNotIn(second["device"], self.engine.profiles.load())
        self.assertIn("No pending suggestions", self.request())

    def test_profile_linked_after_scan(self):
        first = self.engine.suggestions()[0]
        self.engine.profiles.link(first["device"], "Linked", "Phone")
        for name in ("Linked", "Another"):
            self.request(APPROVE, {"id": first["id"], "name": name, "csrf_token": self.csrf}, expected=400)
        self.assertNotIn("Linked", self.engine.gallery.load_gallery())
        self.assertEqual(len(self.engine.suggestions("pending")), 2)

    def test_html_fallback_and_json_field(self):
        self.request(APPROVE, {"id": 1, "name": "Sam", "csrf_token": self.csrf},
                     mime=FORM, headers={"Accept": "text/html"}, expected=303)
        self.assertEqual(self.headers["Location"], "/?approved")
        self.assertIn("New identity linked", self.request("/?approved"))
        self.assertEqual(self.engine.gallery.load_gallery()["Sam"]["role"], "friend")
        self.request(DISMISS, {"id": 2, "csrf_token": self.csrf})

    def test_malformed_requests(self):
        headers = {"X-CSRF-Token": self.csrf}
        # Reject the declared size before the client has to transmit the body.
        oversized = dict(headers, **{"Content-Length": str(web_ui.MAX_REQUEST_BYTES+1)})
        self.request(DISMISS, "", headers=oversized, expected=400)
        for body, mime in (("[]", JSON),
                           ("{", JSON), (b"\xff", JSON), ("id=1", "text/plain"), ("id", FORM),
                           ("id=1&id=2", FORM), ("id=1&extra=%zz", FORM),
                           ('{"id":1,"id":2}', JSON), ({"id": True}, JSON), ({"id": 1.5}, JSON),
                           ({"id": "9"*19}, JSON)):
            self.request(DISMISS, body, mime=mime, headers=headers, expected=400)
        self.assertEqual(len(self.engine.suggestions("pending")), 2)
