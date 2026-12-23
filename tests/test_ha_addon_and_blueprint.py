"""Offline add-on, automation and HTTP contracts. No YAML or HA installation needed."""
import hashlib
import html
import http.client
import io
import ipaddress
import json
import os
import re
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock, patch
from urllib.parse import urlencode
from zipfile import ZipFile

from local_identity_loop import cli, web_ui
from local_identity_loop.config import LoopConfig

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addon/local-front-door-ai"
BLUEPRINT = "blueprints/automation/local_front_door_unlock.yaml"
REPO = "https://github.com/kaswani29/local-front-door-ai"
PREFIX = "/api/hassio_ingress/Test_1-2"
DISMISS = "/api/enroll/dismiss"
BASH = shutil.which("bash")
if os.name == "nt" and shutil.which("git"):
    # Prefer Git Bash over the Windows System32 launcher for an optional WSL distro.
    git_bash = Path(shutil.which("git")).parents[1] / "bin/bash.exe"
    if git_bash.is_file():
        BASH = str(git_bash)


def read(path):
    return path.read_text(encoding="utf-8")


def block(text, key):
    """Get one indented mapping block, without interpreting YAML tags or templates."""
    match = re.search(rf"^{key}:\n((?:[ ]+.*\n|\n)+)", text, re.MULTILINE)
    if not match:
        raise AssertionError(f"Missing block {key}")
    return dedent(match[1])


def fields(text):
    pairs = re.findall(r"^([a-z_]+): *(.*)$", text, re.MULTILINE)
    if len(dict(pairs)) != len(pairs):
        raise AssertionError("Duplicate field")
    return dict(pairs)


class AddonTests(unittest.TestCase):
    def test_repository_and_config(self):
        self.assertEqual(fields(read(ROOT / "repository.yaml")), {
            "name": "Local Front Door AI", "url": REPO,
            "maintainer": "Krishna Aswani <https://github.com/kaswani29>",
        })
        text = read(ADDON / "config.yaml")
        config = fields(text)
        for key in ("privileged", "host_network", "hassio_api", "homeassistant_api", "ports"):
            self.assertNotIn(key, config)
        description = config.pop("description").lower()
        for term in ("review dashboard", "face gallery", "6-signal", "zero lock endpoints"):
            self.assertIn(term, description)
        self.assertEqual(config, {
            "name": "Local Front Door AI", "version": '"0.1.0"', "slug": "local-front-door-ai",
            "url": REPO, "arch": "[aarch64, amd64]", "startup": "application", "boot": "auto",
            "init": "false", "ingress": "true", "ingress_port": "8765",
            "panel_icon": "mdi:door-closed-lock", "panel_title": "Front Door AI",
            "map": '["share:rw"]', "options": "", "schema": "",
        })
        self.assertEqual(fields(block(text, "options")), {
            "demo_mode": "false", "log_level": "info", "mqtt_host": '""',
            "mqtt_port": "1883", "frigate_topic": '"frigate/+/person/snapshot"',
        })
        self.assertEqual(fields(block(text, "schema")), {
            "demo_mode": "bool", "log_level": "list(debug|info|warning|error)",
            "mqtt_host": "str?", "mqtt_port": "port", "frigate_topic": "str",
        })

    def test_dockerfile(self):
        text = read(ADDON / "Dockerfile")
        self.assertEqual(re.findall(r"^FROM (.*)$", text, re.MULTILINE),
                         ["python:3.12-slim AS builder", "python:3.12-slim"])
        builder, runtime = text.rsplit("FROM", 1)
        for line in ("python3 -m venv /opt/venv", "pip install --no-cache-dir ."):
            self.assertIn(line, builder)
        for line in ("COPY --from=builder /opt/venv /opt/venv",
                     "addon/local-front-door-ai/run.sh /usr/local/bin/run.sh",
                     "chmod 0755 /usr/local/bin/run.sh", "useradd --uid 10001",
                     "install -d -m 0700 -o loop -g loop /data /data/local-identity-loop",
                     'ENTRYPOINT ["/usr/local/bin/run.sh"]', "EXPOSE 8765"):
            self.assertIn(line, runtime)
        self.assertEqual(re.findall(r"^USER (.*)$", runtime, re.MULTILINE), ["10001"])
        self.assertNotRegex(text, r"(?i)password|secret|token|\.\[")
        ignore = read(ROOT / ".dockerignore").splitlines()
        for item in ("!addon/", "!addon/local-front-door-ai/run.sh"):
            self.assertIn(item, ignore)

    def test_supervisor_build_verifies_package_before_install(self):
        unpack = runpy.run_path(str(ADDON / "fetch_source.py"))["unpack"]
        manifest = read(ADDON / "source.sha256")
        files = [ROOT / name for name in ("LICENSE", "README.md", "pyproject.toml")]
        files.extend((ROOT / "src/local_identity_loop").glob("*.py"))
        # Simulate an LF-normalized source archive on every checkout platform.
        with tempfile.TemporaryDirectory() as tmp, ZipFile(io.BytesIO(), "w") as archive:
            for path in files:
                name = path.relative_to(ROOT).as_posix()
                data = read(path).encode()
                self.assertIn(f"{hashlib.sha256(data).hexdigest()}  {name}", manifest.splitlines())
                archive.writestr("local-front-door-ai-main/" + name, data)
            unpack(archive, Path(tmp), manifest)
            self.assertEqual(read(Path(tmp) / "pyproject.toml"), read(ROOT / "pyproject.toml"))
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                unpack(archive, Path(tmp), "0" * 64 + "  LICENSE")

    def test_options_parser(self):
        script = read(ADDON / "run.sh")
        body = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "options.json"
            for data, expected in (
                (None, "false"), ("{", "false"), ("[]", "false"), ("{}", "false"),
                ('{"demo_mode":"true"}', "false"), ('{"demo_mode":1}', "false"),
                ('{"demo_mode":true,"mqtt_port":true}', "false"),
                ('{"demo_mode":true,"mqtt_port":65536}', "false"),
                ('{"demo_mode":true,"log_level":"verbose"}', "false"),
                ('{"demo_mode":true,"mqtt_host":[]}', "false"),
                ('{"demo_mode":true,"frigate_topic":""}', "false"),
                ('{"demo_mode":true}', "true"),
            ):
                with self.subTest(options=data):
                    if data is not None:
                        path.write_text(data, encoding="utf-8")
                    result = subprocess.run([sys.executable, "-IS", "-", str(path)], input=body,
                                            text=True, capture_output=True, check=True, timeout=10)
                    self.assertEqual(result.stdout.strip(), expected)
                    self.assertEqual(result.stderr, "")

    @unittest.skipIf(os.name == "nt" and not BASH, "Bash unavailable on Windows")
    def test_launcher(self):
        self.assertIsNotNone(BASH)
        script = read(ADDON / "run.sh")
        self.assertTrue(script.startswith("#!/usr/bin/env bash\nset -euo pipefail\numask 077\n"))
        if os.name == "posix":
            self.assertTrue(os.access(ADDON / "run.sh", os.X_OK))
        subprocess.run([BASH, "-n", "run.sh"], cwd=ADDON, check=True, timeout=10)
        # Run the complete script with a local options file and a stand-in for exec.
        wrapper = ('function exec { printf "%s\\n" "$@"; exit 0; }\n'
                   'function python3 { ' + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"; }\n')
        with tempfile.TemporaryDirectory() as tmp:
            for demo in (False, True, "true"):
                options = dict(demo_mode=demo, log_level="warning", mqtt_host="$(touch injected)",
                               mqtt_port=1884, frigate_topic="custom/topic")
                (Path(tmp) / "options.json").write_text(json.dumps(options), encoding="utf-8")
                result = subprocess.run([BASH, "-c", wrapper + script.replace("/data/options.json", "options.json")],
                                        cwd=tmp, capture_output=True, text=True, check=True, timeout=10)
                args = ["local-front-door-ai", "--data-dir", "/data/local-identity-loop",
                        "ui", "--ha-ingress", "--port", "8765"]
                self.assertEqual(result.stdout.splitlines(), args + (["--demo"] if demo is True else []))
                self.assertFalse((Path(tmp) / "injected").exists())


class BlueprintTests(unittest.TestCase):
    def setUp(self):
        self.text = read(ROOT / BLUEPRINT)

    def test_blueprint_and_inputs(self):
        meta = block(self.text, "blueprint")
        self.assertEqual(fields(meta)["domain"], "automation")
        self.assertEqual(fields(meta)["source_url"], REPO + "/blob/main/" + BLUEPRINT)
        self.assertTrue(fields(meta)["name"] and fields(meta)["description"])
        inputs = block(meta, "input")
        selectors = {
            "frigate_camera": ("front_door", "text: {}"),
            "porch_zone": ("porch", "text: {}"),
            "frigate_events_topic": ("frigate/events", "text: {}"),
            "presence_entity": (None, "entity: domain: [person, binary_sensor]"),
            "smart_lock": (None, "entity: domain: lock"),
            "kill_switch": (None, "entity: domain: input_boolean"),
            "allowlist_helper": (None, "entity: domain: input_text"),
            "confidence_threshold": ("0.88", "number: min: 0.85 max: 1.0 step: 0.01"),
            "auto_relock_delay": ("30", "number: min: 5 max: 300 step: 5 unit_of_measurement: seconds"),
        }
        self.assertEqual(set(fields(inputs)), set(selectors))
        for key, (default, selector) in selectors.items():
            with self.subTest(key=key):
                spec = block(inputs, key)
                self.assertEqual(fields(spec).get("default"), default)
                self.assertEqual(" ".join(block(spec, "selector").split()), selector)
                self.assertIn("!input " + key, self.text)

    def test_fail_closed_conditions_and_relock(self):
        self.assertEqual(fields(self.text)["mode"], "single")
        self.assertEqual(block(self.text, "triggers").strip(), "- trigger: mqtt\n  topic: !input frigate_events_topic")
        for key in ("frigate_camera", "porch_zone", "allowlist_helper", "confidence_threshold", "presence_entity"):
            self.assertEqual(fields(block(self.text, "variables"))[key], "!input " + key)
        conditions = " ".join(block(self.text, "conditions").split()).split("- condition: ")[1:]
        self.assertEqual(len(conditions), 5)
        switch, event, presence, cooldown, lock = conditions
        self.assertEqual(switch.strip(), 'state entity_id: !input kill_switch state: "on"')
        self.assertNotIn(" or ", event)
        for check in (
            "trigger.payload_json | default({})", "event.get('after') if event is mapping else none",
            "after is mapping and event.get('type') in ['new', 'update']",
            "after.get('camera') == frigate_camera", "after.get('label') == 'person'",
            "0 <= as_timestamp(now()) - (after.get('frame_time') | float(0)) <= 15",
            "zones = after.get('current_zones')", "sub_label = after.get('sub_label')",
            "zones is sequence and zones is not string and zones is not mapping",
            "porch_zone in zones", "sub_label is sequence and sub_label is not string and sub_label is not mapping",
            "sub_label | length == 2", "states(allowlist_helper) | trim",
            "raw | lower not in ['', 'unavailable', 'unknown']",
            "raw.split(',') | map('trim') | reject('equalto', '') | list",
            "allowed | length == 1",
            "sub_label[0] in allowed", "sub_label[1] is not boolean",
            "threshold = confidence_threshold | float(2)",
            "[0.85, threshold] | max <= (sub_label[1] | float(0)) <= 1.0",
        ):
            self.assertIn(check, event)
        self.assertIn("states(presence_entity) in ['home', 'on'] and 0 <= as_timestamp(now()) - "
                      "as_timestamp(states[presence_entity].last_changed) <= 180", presence)
        self.assertIn("this.attributes.last_triggered is none or as_timestamp(now()) - "
                      "as_timestamp(this.attributes.last_triggered) >= 300", cooldown)
        self.assertEqual(lock, 'state entity_id: !input smart_lock state: "locked"')
        actions_text = " ".join(
            line for line in block(self.text, "actions").splitlines()
            if not line.lstrip().startswith("#")
        )
        actions_text = " ".join(actions_text.split())
        self.assertEqual(
            actions_text,
            '- condition: template value_template: "{{ trigger is defined and trigger.payload_json is mapping }}" '
            '- condition: state entity_id: !input kill_switch state: "on" '
            '- condition: state entity_id: !input smart_lock state: "locked" '
            "- action: lock.unlock target: entity_id: !input smart_lock continue_on_error: true "
            "- delay: seconds: !input auto_relock_delay "
            "- action: lock.lock target: entity_id: !input smart_lock",
        )


class IngressTests(unittest.TestCase):
    def start(self, **kwargs):
        # Supply the socket peer explicitly without binding or connecting to any host.
        with patch.object(web_ui.ReviewServer, "server_bind"), patch.object(
                web_ui.ReviewServer, "server_activate"):
            server = web_ui.create_server(None, LoopConfig(), demo=True, **kwargs)
        self.addCleanup(server.server_close)
        server.server_name, server.server_port = server.server_address[:2]
        self.server = server

    def request(self, path="/", *, data=None, expected=200, peer="127.0.0.1", local=None,
                hosts=("localhost:8765",), prefixes=(), headers=(), declared_size=None):
        conn = http.client.HTTPConnection("localhost", 8765)
        conn.sock, raw_sock = socket.socketpair()
        conn.sock.settimeout(5)

        class _GracefulSock:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

            def getsockname(self):
                return (local, 8765) if local else self._wrapped.getsockname()

            def close(self):
                # Drain unread POST bytes before closing so Windows/Linux loopback TCP
                # finishes delivering an early 400/403/404 response without sending RST.
                try:
                    self._wrapped.setblocking(False)
                    self._wrapped.recv(65536)
                except OSError:
                    pass
                try:
                    self._wrapped.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                self._wrapped.close()

        sock = _GracefulSock(raw_sock)
        try:
            conn.putrequest("GET" if data is None else "POST", path, skip_host=True)
            for host in hosts:
                conn.putheader("Host", host)
            for prefix in prefixes:
                conn.putheader("X-Ingress-Path", prefix)
            for key, value in headers:
                conn.putheader(key, value)
            body = None
            if data is not None:
                body = urlencode(data).encode()
                conn.putheader("Content-Type", "application/x-www-form-urlencoded")
                conn.putheader("Content-Length", str(len(body) if declared_size is None else declared_size))
            conn.endheaders(body)
            self.server.process_request(sock, (peer, 1234))
            response = conn.getresponse()
            content = response.read().decode()
            self.assertEqual(response.status, expected, content[:200])
            self.headers = response.headers
            return content
        finally:
            conn.close()

    def test_cli_mode_and_bind_addresses(self):
        for flags, host, ingress in (
            ([], "127.0.0.1", False),
            (["--ha-ingress"], str(ipaddress.IPv4Address(0)), True),
            (["--host", "127.0.0.1", "--ha-ingress"], "127.0.0.1", True),
            (["--ha-ingress", "--host", "::1"], "::1", True),
        ):
            with self.subTest(flags=flags), patch.object(web_ui, "create_server") as factory, patch("builtins.print"):
                server = factory.return_value.__enter__.return_value
                server.server_name = host
                cli.main(["ui", *flags])
                self.assertEqual(factory.call_args.kwargs["host"], host)
                self.assertIs(factory.call_args.kwargs["ingress"], ingress)
                self.assertFalse(factory.call_args.kwargs["allow_lan"])
        with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
            cli.parser().parse_args(["ui", "--ha-ingress", "--i-understand-lan-exposure"])
        self.start(ingress=True, host=str(ipaddress.IPv4Address(0)))
        self.request()

    def test_relative_dashboard_and_escaping(self):
        self.start(ingress=True)
        bad = '<script>alert("x")</script>&'
        self.server.engine.gallery.ensure_person(bad)
        page = self.request(prefixes=(PREFIX,))
        self.assertNotIn(bad, page)
        self.assertIn(html.escape(bad), page)
        for fragment in ('action="./api/enroll/approve"', 'formaction="./api/enroll/dismiss"',
                         'href="./"', "fetch(button.getAttribute('formaction') || form.getAttribute('action')",
                         "location.replace('./?' + result.status)"):
            self.assertIn(fragment, page)
        self.assertNotRegex(page, r"""['"]/api/|(?:href|action|src)=['"]/""")
        self.assertNotIn(PREFIX, page)

    def test_same_origin_and_redirects(self):
        self.start(ingress=True)
        for number, prefix in enumerate((PREFIX, ""), 1):
            self.request(DISMISS, data={"id": number, "csrf_token": self.server.csrf},
                         headers=[("Accept", "text/html")], prefixes=(prefix,) if prefix else (), expected=303)
            self.assertEqual(self.headers["Location"], prefix + "/?dismissed")
            self.assertEqual(self.headers["X-Frame-Options"], "SAMEORIGIN")
            self.assertEqual(self.headers["Content-Security-Policy"],
                             web_ui.CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'"))

    def test_invalid_prefix_never_reaches_review(self):
        self.start(ingress=True)
        for prefixes in (("",), (PREFIX, PREFIX), ("/api/hassio_ingress/",), ("//example.com",),
                         ("https://example.com",), (PREFIX + "/",), (PREFIX + "/../",),
                         (PREFIX + "..",), (PREFIX + "%2f",), (PREFIX + "?query",),
                         (PREFIX + " ",), (PREFIX + "\tbad",), (PREFIX + "\x01",),
                         ("/api/hassio_ingress/" + "x"*129,)):
            with self.subTest(prefixes=prefixes):
                self.request(prefixes=prefixes, expected=403)
                self.request(DISMISS, data={"id": 1, "csrf_token": self.server.csrf},
                             prefixes=prefixes, headers=[("Accept", "text/html")], expected=403)
                self.assertIsNone(self.headers.get("Location"))
        self.assertEqual(len(self.server.engine.suggestions("pending")), 2)
        self.request(prefixes=("/api/hassio_ingress/" + "x"*128,))

    def test_peer_allowlist_uses_only_socket_address(self):
        self.start(ingress=True, ingress_peers=["192.0.2.7"])
        gateway = str(ipaddress.IPv4Address(bytes([172, 30, 32, 2])))
        for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1", gateway, "::ffff:" + gateway,
                     "192.0.2.7", "::ffff:192.0.2.7"):
            with self.subTest(peer=peer):
                self.request(peer=peer, prefixes=(PREFIX,))
        for peer in ("192.0.2.8", "::ffff:192.0.2.8", "2001:db8::1", "invalid"):
            self.request("/api/state", peer=peer, prefixes=(PREFIX,), expected=403,
                         headers=[("X-Forwarded-For", gateway), ("X-Real-IP", "127.0.0.1")])

    def test_host_required_and_restricted(self):
        self.start(ingress=True)
        for hosts in ((), ("",), ("localhost", "localhost"), ("example.com",),
                      ("localhost:80",), ("localhost.example.com",), ("192.0.2.8:8765",)):
            with self.subTest(hosts=hosts):
                self.request(hosts=hosts, prefixes=(PREFIX,), expected=403)
        with patch("socket.gethostname", return_value="addon-container"):
            for host in ("localhost", "127.0.0.1:8765", "[::1]", "addon-container:8765"):
                self.request(hosts=(host,))
        self.request(hosts=("192.0.2.8:8765",), local="192.0.2.8")

    def test_csrf_size_and_routes(self):
        self.start(ingress=True)
        for data in ({"id": 1}, {"id": 1, "csrf_token": "wrong"}):
            self.request(DISMISS, data=data, prefixes=(PREFIX,), expected=403)
        self.request(DISMISS, data={"id": 1}, headers=[("X-CSRF-Token", self.server.csrf)] * 2, expected=403)
        self.request(DISMISS, data={}, declared_size=65537, expected=400)
        for path in ("/api/lock", "/api/unlock", "/api/lock/unlock", "/unlock", "/api/actuate"):
            self.request(path, prefixes=(PREFIX,), expected=404)
            self.request(path, data={"csrf_token": self.server.csrf}, prefixes=(PREFIX,), expected=404)
        self.assertEqual(len(self.server.engine.suggestions("pending")), 2)

    def test_standalone_ignores_ingress_headers(self):
        self.start()
        for number, prefixes in enumerate(((PREFIX,), ("//example.com", PREFIX)), 1):
            self.request(DISMISS, data={"id": number, "csrf_token": self.server.csrf},
                         headers=[("Accept", "text/html")], prefixes=prefixes, expected=303)
            self.assertEqual(self.headers["Location"], "/?dismissed")
            self.assertEqual(self.headers["X-Frame-Options"], "DENY")
            self.assertEqual(self.headers["Content-Security-Policy"], web_ui.CSP)
            self.assertIn("frame-ancestors 'none'", web_ui.CSP)
