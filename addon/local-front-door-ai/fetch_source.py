"""Supply verified package files when Supervisor builds from the add-on subdirectory."""
import hashlib
import hmac
import io
import re
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from zipfile import ZipFile

ARCHIVE = "https://codeload.github.com/kaswani29/local-front-door-ai/zip/refs/heads/main"
ALLOWED_HOSTS = {"codeload.github.com", "github.com"}
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme.lower() != "https" or parsed.hostname not in ALLOWED_HOSTS:
            raise ValueError(f"Refusing unsafe redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _safe_target(destination, name):
    if (not name or "\\" in name or name.startswith("/")
            or ".." in Path(name).parts):
        raise ValueError(f"Unsafe manifest path: {name!r}")
    root = Path(destination).resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ValueError(f"Manifest path escapes destination: {name!r}")
    return target


def unpack(archive, destination, manifest):
    for line in manifest.splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2 or not SHA256_RE.fullmatch(parts[0]):
            raise ValueError(f"Invalid manifest entry: {line!r}")
        expected, name = parts
        target = _safe_target(destination, name)
        info = archive.getinfo("local-front-door-ai-main/" + name)
        if info.file_size > MAX_FILE_BYTES:
            raise ValueError(f"Archive member exceeds size limit: {name}")
        data = archive.read(info)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"Archive member exceeds size limit: {name}")
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected):
            raise ValueError(f"Source checksum mismatch for {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def download_archive(url=ARCHIVE):
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"Unsupported archive URL: {url!r}")
    opener = build_opener(_SafeRedirect())
    with opener.open(url, timeout=60) as response:
        payload = response.read(MAX_ARCHIVE_BYTES + 1)
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise ValueError("Source archive exceeds maximum size limit")
        return payload


if __name__ == "__main__":
    manifest = Path("source.sha256").read_text(encoding="ascii")
    with ZipFile(io.BytesIO(download_archive())) as archive:
        unpack(archive, Path.cwd(), manifest)
