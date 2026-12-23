"""Only keyed, pseudonymous device identifiers cross the storage boundary."""
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ._storage import mutex


def normalize_mac(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower().replace("-", ":")
    if re.fullmatch("[a-f0-9]{12}", value):
        value = ":".join(value[i:i+2] for i in range(0, 12, 2))
    if not re.fullmatch(r"[a-f0-9]{1,2}(:[a-f0-9]{1,2}){5}", value):
        return None
    vals = [int(part, 16) for part in value.split(":")]
    if vals[0] & 1 or not any(vals):
        return None
    return ":".join(f"{v:02x}" for v in vals)


def hmac_mac(key_bytes, raw_mac) -> str:
    mac = normalize_mac(raw_mac)
    if not mac:
        raise ValueError("Invalid unicast address")
    return hmac.new(key_bytes, mac.encode(), hashlib.sha256).hexdigest()[:32]


def is_stable_id(key) -> bool:
    return isinstance(key, str) and bool(re.fullmatch("[0-9a-f]{32}", key))


def safe_label(label):
    if not isinstance(label, str) or re.search(
        r"(?i)(?:[0-9a-f]{1,2}[:\-_]){5}[0-9a-f]{1,2}|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}|(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])", label
    ):
        raise ValueError("Use a descriptive label without a hardware address")
    return label


def _parent(path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextmanager
def _staged(path, text):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        yield tmp
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_private_text(path, *, require_owner_only=False, max_bytes=1048576) -> str:
    path = Path(path)
    if path.is_symlink():
        raise PermissionError("Refusing symbolic link")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        mode = os.fstat(f.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise PermissionError("Expected a regular file")
        if require_owner_only and os.name == "posix" and mode & 0o077:
            raise PermissionError("File must be owner-only")
        raw = f.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("File exceeds maximum allowed size")
        return raw.decode("utf-8")


def load_or_create_hmac_key(path) -> bytes:
    path = _parent(path)
    if path.is_symlink():
        raise PermissionError("Refusing symbolic link")
    if not path.exists():
        with _staged(path, secrets.token_bytes(32).hex()) as tmp:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as f:
        mode = os.fstat(f.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name == "posix" and mode & 0o077):
            raise PermissionError("Key must be an owner-only regular file")
        value = f.read(66).strip()
        if not re.fullmatch(b"[0-9a-fA-F]{64}", value):
            raise ValueError("Invalid key file")
        return bytes.fromhex(value.decode())


def atomic_write_text(path, text):
    path = _parent(path)
    with _staged(path, text) as tmp:
        os.replace(tmp, path)


def atomic_write_json(path, data):
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


class ProfileStore:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "device-profiles.json"

    def load(self):
        if not self.path.exists() and not self.path.is_symlink():
            return {}
        profiles = json.loads(read_private_text(self.path))
        for key, value in profiles.items():
            if not is_stable_id(key):
                raise ValueError("Expected a keyed identifier")
            safe_label(value["person"])
            safe_label(value["label"])
        return profiles

    def link(self, key, person, label=""):
        if not is_stable_id(key) or not person.strip():
            raise ValueError("Invalid profile")
        with mutex(self.path.with_suffix(".lock")):
            profiles = self.load()
            profiles[key] = {"person": safe_label(person), "label": safe_label(label)}
            atomic_write_json(self.path, profiles)
