"""Local review over HTTP. No camera, presence polling, webhook or lock control."""
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import tempfile
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qsl

from ._dashboard import render
from .auto_enroll import AutoEnrollEngine
from .config import LoopConfig
from .face_gallery import EMBED_DIM, VALID_ROLES, FaceGallery
from .privacy import ProfileStore, is_stable_id, load_or_create_hmac_key, read_private_text, safe_label
from .scorecard import SignalScorecard, compute_trends

MAX_REQUEST_BYTES = 65536
REVIEW_ROLES = tuple(role for role in ("friend", "visitor", "helper", "relative", "household")
                     if role in VALID_ROLES)
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")
INGRESS_CSP = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
INGRESS_GATEWAY = ipaddress.IPv4Address(bytes([172, 30, 32, 2]))
INGRESS_PATH = re.compile(r"/api/hassio_ingress/[A-Za-z0-9_-]{1,128}")


def _peer_address(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def validate_host(host, allow_lan=False):
    # Pin localhost without consulting DNS, even if the resolver is misconfigured.
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not allow_lan or not host:
            raise ValueError("Use a loopback address or acknowledge LAN exposure") from None
        return socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][4][0]
    if not address.is_loopback and not allow_lan:
        raise ValueError("Non-loopback binding requires --i-understand-lan-exposure")
    return str(address)


def create_demo_data(directory: Path):
    """Seed a fresh directory using the same learning and correlation paths as live data."""
    if directory.exists() and any(directory.iterdir()):
        raise ValueError("Demo data requires an empty directory")
    key = load_or_create_hmac_key(directory / "identity.key")
    gallery = FaceGallery(directory / "gallery.sqlite")
    profiles = ProfileStore(directory)

    def device(label):
        return hmac.digest(key, label.encode(), "sha256").hex()[:32]

    def vector(axis, pose=None):
        values = [0.] * EMBED_DIM
        values[axis] = 1.
        if pose is not None:
            values[pose] = 1.1
        return values

    day = datetime.now() - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    morning = day.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    evening = day.replace(hour=18, minute=30, second=0, microsecond=0).timestamp()
    for axis, name, photos in ((0, "Alex", 4), (1, "Jordan", 2)):
        gallery.add_embedding(name, vector(axis), role="resident")
        for i in range(photos):
            gallery.add_embedding(name, vector(axis, 10 + axis*5 + i), source="photo")
        profiles.link(device(name), name, "Demo phone")
    for i in range(9):
        gallery.record_sighting(vector(0, 20+i), t=morning-3600+i*60, allow_auto_learn=True,
                                det_score=0.97, face_px=110, sharpness=80)

    rules = [dict(label="Dog Walker", weekdays=list(range(5)), start="08:30", end="10:00"),
             dict(label="Evening Visit", start="18:00", end="20:00")]
    engine = AutoEnrollEngine(directory / "enrollment.sqlite", gallery, profiles, schedules=rules)
    for axis, stamp, label in ((2, morning, "iPhone-Guest"), (3, evening, "Pixel-Guest")):
        gallery.record_sighting(vector(axis), t=stamp+5)
        rows = [(stamp+dt, {device(label): dict(state="online", label=label)}) for dt in (0, 60, 120)]
        engine.scan(rows, now=stamp+120)

    card = SignalScorecard(directory / "scorecard.sqlite")
    for i in range(7, -1, -1):
        t = evening - i*86400
        lag = 2 if i >= 5 else 0
        card.record_trip("Alex", t, {
            "camera": dict(t=t, kind="strict"),
            "lan": dict(t=t+1+lag, method="ARP + probe"),
            "primary": dict(t=t+9+lag, provider="Home Assistant"),
            "ble": dict(t=t+2.5, rssi=-55),
            "indoor": dict(t=t+6, presence_flip=True),
            "face": dict(t=t+4+lag, confidence=0.81, frames_matched=3),
        }, "dry_run_would_unlock")


def _owner_only(path):
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600)


def _posture(directory, cfg):
    permissions = "Check Windows ACLs"
    if os.name == "posix":
        private = all(_owner_only(p) for p in directory.iterdir() if p.suffix in (".sqlite", ".key"))
        permissions = "0600 Owner-Only" if private else "Check permissions"
    try:
        key = read_private_text(directory / "identity.key", require_owner_only=True, max_bytes=66)
        ready = bool(re.fullmatch("[a-fA-F0-9]{64}", key.strip()))
    except (OSError, ValueError):
        ready = False
    return dict(actuator=cfg.lock.actuator, visual_unlock=cfg.guard.visual_unlock,
                allowlist=len(cfg.guard.allowlist), permissions=permissions, hmac_ready=ready)


class ReviewServer(ThreadingHTTPServer):
    daemon_threads = False  # Finish in-flight writes before removing a demo directory.
    temporary = None

    def __init__(self, address):
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, ReviewHandler)

    def server_bind(self):
        # HTTPServer's default reverse lookup can leave the machine.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def server_close(self):
        super().server_close()
        if self.temporary:
            self.temporary.cleanup()
            self.temporary = None

    close = server_close

    def state(self):
        pending = self.engine.suggestions("pending")
        for row in pending:
            row["device"] = row["device"][:8] + "…" if is_stable_id(row["device"]) else "Unavailable"
            try:
                safe_label(row["label"])
            except ValueError:
                row["label"] = "Unknown device"
        with self.engine.gallery.connect() as db:
            people = [dict(row) for row in db.execute("""
                SELECT name, role, count(CASE WHEN source IN ('enrolled','photo') THEN 1 END) AS anchors,
                       count(CASE WHEN source='auto_learned' THEN 1 END) AS learned
                FROM people LEFT JOIN embeddings ON person=name GROUP BY name ORDER BY name""")]
            clusters = [row[0] for row in db.execute("""SELECT DISTINCT cluster FROM sightings
                WHERE person IS NULL AND cluster IS NOT NULL ORDER BY cluster""")]
        recent = self.card.recent()
        trip = recent[0] if recent else None
        history = self.card.recent(trip["person"]) if trip else []
        return dict(demo=self.temporary is not None, posture=_posture(self.directory, self.cfg),
                    pending=pending, people=people, clusters=clusters, trip=trip,
                    trends=compute_trends(history), trip_count=len(history))

    def review(self, action, data):
        number = data.get("suggestion_id", data.get("id"))
        if type(number) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(number)):
            raise ValueError("Invalid suggestion")
        number = int(number)
        if action == "dismiss":
            if not self.engine.dismiss_suggestion(number):
                raise ValueError("Suggestion is not pending")
            return {"status": "dismissed"}
        name = safe_label(data.get("name")).strip()
        role = data.get("role", "friend")
        if (not name or len(name) > 100 or not name.isprintable() or role not in REVIEW_ROLES
                or name in self.cfg.guard.allowlist):
            raise ValueError("Invalid identity")
        # Even a same-device retry must not reuse an existing profile through HTTP.
        if any(profile["person"] == name for profile in self.engine.profiles.load().values()):
            raise ValueError("Device profile already exists")
        result = self.engine.approve_suggestion(number, name, role)
        return {key: result[key] for key in ("status", "person", "lock_access_granted")}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs) or ("id" in fields and "suggestion_id" in fields):
        raise ValueError("Ambiguous request fields")
    return fields


class ReviewHandler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "local-front-door-ai"

    def version_string(self):
        return self.server_version

    def log_message(self, *args):
        pass  # Keep request paths and identity details out of logs.

    def _trusted_peer(self):
        # The socket peer is authoritative even if forwarding headers are present.
        try:
            peer = _peer_address(self.client_address[0])
        except ValueError:
            return False
        return peer.is_loopback or peer in self.server.ingress_peers

    def parse_request(self):
        if not super().parse_request():
            return False
        self.ingress_path = ""
        if self.server.ingress:
            paths = self.headers.get_all("X-Ingress-Path", [])
            if (not self._trusted_peer() or not self._trusted_host()
                    or len(paths) > 1 or (paths and not INGRESS_PATH.fullmatch(paths[0]))):
                self._send(403, {"error": "Invalid Ingress request"})
                return False
            if paths:
                self.ingress_path = paths[0]
        return True

    def send_error(self, code, message=None, explain=None):
        if code == 501:  # Unknown HTTP methods expose no additional routes.
            return self._send(404, {"error": "Not found"})
        super().send_error(code, message, explain)

    def end_headers(self):
        policy = INGRESS_CSP if self.server.ingress else CSP
        framing = "SAMEORIGIN" if self.server.ingress else "DENY"
        for name, value in (("Content-Security-Policy", policy), ("X-Content-Type-Options", "nosniff"),
                            ("X-Frame-Options", framing), ("Referrer-Policy", "no-referrer"),
                            ("Cache-Control", "no-store")):
            self.send_header(name, value)
        super().end_headers()

    def _send(self, status, data=None, *, location=None):
        page = isinstance(data, str)
        body = b"" if data is None else (data if page else json.dumps(data)).encode()
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        if body:
            mime = "text/html" if page else "application/json"
            self.send_header("Content-Type", mime + "; charset=utf-8")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _trusted_host(self):
        # Reject DNS rebinding before disclosing the form credential.
        host = self.headers.get("Host", "")
        bound = self.server.server_name
        allowed = {bound, "localhost", "127.0.0.1", "::1"}
        if self.server.ingress:
            allowed.add(socket.gethostname())
        if self.server.ingress or ipaddress.ip_address(bound).is_unspecified:
            local = self.connection.getsockname()
            if isinstance(local, tuple):
                allowed.add(local[0])
        if len(self.headers.get_all("Host", [])) != 1:
            return False
        for address in allowed:
            literal = f"[{address}]" if ":" in address else address
            if host in (literal, f"{literal}:{self.server.server_port}"):
                return True
        return False

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/favicon.ico":
            return self._send(204)
        if path not in ("/", "/api/state"):
            return self._send(404, {"error": "Not found"})
        if not self.server.ingress and not self._trusted_host():
            return self._send(403, {"error": "Invalid host"})
        try:
            state = self.server.state()
            if path == "/api/state":
                return self._send(200, state)
            self._send(200, render(state, self.server.csrf, REVIEW_ROLES, query))
        except (OSError, sqlite3.Error, ValueError, KeyError):
            self._send(500, {"error": "Cannot read local state"})

    def _body(self):
        sizes = self.headers.get_all("Content-Length", [])
        if (len(sizes) != 1 or not re.fullmatch("[0-9]{1,10}", sizes[0])
                or int(sizes[0]) > MAX_REQUEST_BYTES or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Type", [])) != 1):
            raise ValueError("Invalid request headers")
        size = int(sizes[0])
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise ValueError("Incomplete body")
        text = raw.decode("utf-8")
        mime = self.headers.get_content_type()
        if mime == "application/json":
            data = json.loads(text, object_pairs_hook=_unique_fields)
            if isinstance(data, dict):
                return data
        if mime == "application/x-www-form-urlencoded" and not re.search(r"%(?![0-9a-fA-F]{2})", text):
            return _unique_fields(parse_qsl(text, keep_blank_values=True, strict_parsing=True,
                                            errors="strict", max_num_fields=10))
        raise ValueError("Expected JSON object or form")

    def do_POST(self):
        if self.path not in ("/api/enroll/approve", "/api/enroll/dismiss"):
            return self._send(404, {"error": "Not found"})
        if not self.server.ingress and not self._trusted_host():
            return self._send(403, {"error": "Invalid host"})
        try:
            data = self._body()
        except (ValueError, RecursionError):
            return self._send(400, {"error": "Expected JSON or form data up to 64 KiB"})
        supplied = self.headers.get("X-CSRF-Token", data.get("csrf_token"))
        if (len(self.headers.get_all("X-CSRF-Token", [])) > 1 or not isinstance(supplied, str)
                or not supplied.isascii() or not hmac.compare_digest(supplied, self.server.csrf)):
            return self._send(403, {"error": "Invalid CSRF token. Refresh the dashboard."})
        try:
            result = self.server.review(self.path.rsplit("/", 1)[1], data)
        except (ValueError, OverflowError):
            return self._send(400, {"error": "Check the pending suggestion, new display name and role."})
        except (OSError, sqlite3.Error):
            return self._send(500, {"error": "Cannot update local state"})
        if "text/html" in self.headers.get("Accept", ""):
            return self._send(303, location=self.ingress_path + "/?" + result["status"])
        self._send(200, result)


def create_server(data_dir, cfg, *, host="127.0.0.1", port=8765, allow_lan=False, demo=False,
                  ingress=False, ingress_peers=None):
    wildcard = ingress and host == str(ipaddress.IPv4Address(0))
    address = validate_host(host, allow_lan or wildcard)
    if not 0 <= port <= 65535:
        raise ValueError("Invalid port")
    server = ReviewServer((address, port))
    try:
        server.ingress = ingress
        server.ingress_peers = {INGRESS_GATEWAY}
        if ingress and ingress_peers is not None:
            server.ingress_peers.update(_peer_address(ip) for ip in ingress_peers)
        if demo:
            server.temporary = tempfile.TemporaryDirectory()
            data_dir = Path(server.temporary.name)
            create_demo_data(data_dir)
            cfg = LoopConfig(data_dir=data_dir)
            cfg.guard.allowlist = ["Alex", "Jordan"]
        server.directory = directory = Path(data_dir)
        server.cfg = cfg
        server.csrf = secrets.token_hex(32)
        gallery = FaceGallery(directory / "gallery.sqlite")
        server.engine = AutoEnrollEngine(
            directory / "enrollment.sqlite", gallery, ProfileStore(directory),
            reserved_names=cfg.guard.allowlist,
        )
        server.card = SignalScorecard(directory / "scorecard.sqlite", cfg.scorecard.dedup_seconds)
        return server
    except BaseException:
        server.server_close()
        raise
