"""Standalone pinned RTSPS transport. Only the loopback leg carries cleartext."""
import hashlib
import hmac
import ipaddress
import os
import re
import select
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


def is_rtsps(url):
    return isinstance(url, str) and url[:8].lower() == "rtsps://"


def _parts(url):
    if not is_rtsps(url) or any(ord(c) < 33 for c in url):
        raise ValueError("Expected an RTSPS URL")
    authority, suffix = re.match(r"([^/?#]*)(.*)", url[8:]).groups()
    user, sep, address = authority.rpartition("@")
    if "@" in user or not address or "\\" in authority:
        raise ValueError("Invalid RTSPS authority")
    return user + sep, address, suffix


def parse_rtsps_endpoint(url):
    _, address, _ = _parts(url)
    # Parse only the endpoint. Never cache a URL containing userinfo or a query.
    try:
        parsed = urlsplit("//" + address)
        if parsed.hostname and parsed.port != 0:
            return parsed.hostname, parsed.port or 322
    except ValueError:
        pass
    raise ValueError("Invalid RTSPS endpoint")


def build_relay_url(url, local_port):
    parse_rtsps_endpoint(url)
    user, _, suffix = _parts(url)
    return f"rtsp://{user}127.0.0.1:{int(local_port)}{suffix}"


class CertPinStore:
    def __init__(self, pin_path):
        self.path = Path(pin_path)

    def load(self):
        if self.path.is_symlink():
            raise PermissionError("Refusing linked pin")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(self.path, flags), "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise PermissionError("Pin must be a regular file")
            digest = stream.read(128).decode("ascii").strip()
        if not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid certificate pin")
        return digest

    def save(self, der, replace=False):
        if not der:
            raise ValueError("Missing peer certificate")
        digest = hashlib.sha256(der).hexdigest()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(digest + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                os.replace(tmp, self.path)
            else:
                try:
                    os.link(tmp, self.path)
                except FileExistsError:
                    if not hmac.compare_digest(self.load(), digest):
                        raise ssl.SSLError("Pin differs. Verify the camera before using --replace")
        finally:
            Path(tmp).unlink(missing_ok=True)
        return digest


@contextmanager
def _tls(host, port, timeout):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # DER pin replaces CA trust.
    with socket.create_connection((host, port), timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host) as peer:
            yield peer


def fetch_peer_cert_der(host, port, timeout=5.0):
    with _tls(host, port, timeout) as peer:
        return peer.getpeercert(binary_form=True)


def pin_camera_cert(url, pin_path, replace=False):
    return CertPinStore(pin_path).save(fetch_peer_cert_der(*parse_rtsps_endpoint(url)), replace)


def copy_stream(client, peer, stop=None):
    """Full duplex with bounded backpressure, including TLS-internal buffering."""
    sockets = (client, peer)
    buffers = [bytearray(), bytearray()]
    read_needs_write = [False, False]
    write_needs_read = [False, False]
    for sock in sockets:
        sock.setblocking(False)
    while stop is None or not stop.is_set():
        reads, writes, pending = [], [], []
        for i, sock in enumerate(sockets):
            if len(buffers[1-i]) < 262144:
                (writes if read_needs_write[i] else reads).append(sock)
                if isinstance(sock, ssl.SSLSocket) and sock.pending():
                    pending.append(sock)
            if buffers[i]:
                (reads if write_needs_read[i] else writes).append(sock)
        ready, writable, _ = select.select(reads, writes, [], 0 if pending else 0.5)
        ready.extend(pending)
        for i, sock in enumerate(sockets):
            if buffers[i] and sock in (ready if write_needs_read[i] else writable):
                try:
                    count = sock.send(buffers[i])
                    if not count:
                        return
                    del buffers[i][:count]
                    write_needs_read[i] = False
                except ssl.SSLWantReadError:
                    write_needs_read[i] = True
                except (BlockingIOError, ssl.SSLWantWriteError):
                    write_needs_read[i] = False
            if len(buffers[1-i]) < 262144 and sock in (writable if read_needs_write[i] else ready):
                try:
                    chunk = sock.recv(65536)
                    if not chunk:
                        return
                    buffers[1-i].extend(chunk)
                    read_needs_write[i] = False
                except ssl.SSLWantWriteError:
                    read_needs_write[i] = True
                except (BlockingIOError, ssl.SSLWantReadError):
                    read_needs_write[i] = False


class PinnedRTSPRelay:
    def __init__(self, url, pin_path, resolver=None):
        self.host, self.port = parse_rtsps_endpoint(url)
        self.digest = CertPinStore(pin_path).load()
        self.resolver = resolver
        self.stop = threading.Event()
        self.last_error = None

    def forward(self, client):
        host = self.resolver.resolve(self.host) if self.resolver else self.host
        with _tls(host, self.port, 5.) as peer:
            der = peer.getpeercert(binary_form=True)
            if not der or not hmac.compare_digest(self.digest, hashlib.sha256(der).hexdigest()):
                raise ssl.SSLError("Camera certificate mismatch")
            copy_stream(client, peer, self.stop)

    def __enter__(self):
        relay = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    relay.forward(self.request)
                except (OSError, ValueError, RuntimeError) as exc:
                    relay.last_error = type(exc).__name__

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.local_port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@contextmanager
def pinned_media_source(url, pin_path, resolver=None):
    if not is_rtsps(url):
        raise ValueError("Pinned transport requires RTSPS")
    with PinnedRTSPRelay(url, pin_path, resolver) as relay:
        yield build_relay_url(url, relay.local_port)


def parse_neighbors(text):
    """Yield (address, canonical unicast MAC) from arp, ndp and ip neigh."""
    for line in text.splitlines():
        fields = line.split()
        if not fields or "FAILED" in fields or "INCOMPLETE" in fields:
            continue
        try:
            if "lladdr" in fields:
                addr, raw = fields[0], fields[fields.index("lladdr") + 1]
            elif "at" in fields:
                idx = fields.index("at")
                addr, raw = fields[idx-1].strip("()"), fields[idx+1]
            else:
                addr, raw = fields[:2]
            ipaddress.ip_address(addr)
            if not re.fullmatch(r"(?i)[a-f0-9]{1,2}([:-][a-f0-9]{1,2}){5}", raw):
                continue
            vals = [int(x, 16) for x in raw.replace("-", ":").split(":")]
            if any(vals) and not vals[0] & 1:
                yield addr, ":".join(f"{x:02x}" for x in vals)
        except (ValueError, IndexError):
            continue


def neighbor_table():
    commands = (("arp", "-an"), ("ndp", "-an")) if sys.platform == "darwin" else (
        ("ip", "neigh", "show"), ("arp", "-an"))
    for command in commands:
        try:
            yield from parse_neighbors(subprocess.check_output(
                command, text=True, stderr=subprocess.DEVNULL, timeout=4))
        except (OSError, subprocess.SubprocessError):
            continue


def ping(ip, timeout):
    ip = str(ipaddress.ip_address(ip))
    if sys.platform == "win32":
        args = ["ping", "-n", "1", "-w", str(int(1000 * timeout))]
    else:
        wait = str(max(1, int(1000 * timeout))) if sys.platform == "darwin" else str(max(1, int(timeout)))
        args = ["ping", "-c", "1", "-W", wait]
    try:
        return subprocess.run(args + [ip], timeout=timeout + 0.1,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class ArpCameraResolver:
    """Restricted to one explicitly configured on-link IPv4 /24.

    Persist a keyed identifier via identify and expected_id if desired.
    Otherwise the first verified association lives only in memory.
    """
    def __init__(self, *, table=neighbor_table, probe=ping, identify=None,
                 expected_id=None, clock=time.monotonic, reserve_sweep=None):
        self.table, self.probe, self.clock = table, probe, clock
        self.identify = identify or (lambda mac: mac)
        self.expected_id = expected_id
        self.reserve_sweep = reserve_sweep
        self.last_sweep = float("-inf")
        self.lock = threading.Lock()

    def _snapshot(self):
        return {(ip, self.identify(mac)) for ip, mac in self.table() if ":" not in ip}

    def resolve(self, host):
        with self.lock:
            return self._resolve(str(ipaddress.IPv4Address(host)))

    def _resolve(self, ip):
        network = ipaddress.IPv4Network(ip + "/24", strict=False)
        self.probe(ip, 0.35)
        entries = self._snapshot()
        if self.expected_id is None:
            ids = {key for addr, key in entries if addr == ip}
            if len(ids) != 1:
                raise RuntimeError("Cannot verify initial camera address")
            self.expected_id = ids.pop()
        for attempt in range(2):
            matches = {addr for addr, key in entries if key == self.expected_id}
            if len(matches) > 1:
                raise RuntimeError("Ambiguous camera address")
            if matches:
                addr = matches.pop()
                if ipaddress.IPv4Address(addr) not in network or any(
                    a == addr and k != self.expected_id for a, k in entries
                ):
                    raise RuntimeError("Conflicting camera association")
                if addr != ip:
                    # Refresh a rediscovered address before handing it to TLS.
                    self.probe(addr, 0.35)
                    refreshed = self._snapshot()
                    if ({a for a, k in refreshed if k == self.expected_id} != {addr}
                            or {k for a, k in refreshed if a == addr} != {self.expected_id}):
                        raise RuntimeError("Camera association changed")
                return addr
            if attempt or self.clock() - self.last_sweep < 300:
                break
            if self.reserve_sweep and not self.reserve_sweep():
                break
            self.last_sweep = self.clock()
            with ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(lambda addr: self.probe(str(addr), 0.25), network.hosts()))
            entries = self._snapshot()
        raise RuntimeError("Camera association unavailable")
