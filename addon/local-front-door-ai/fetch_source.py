"""Supply verified package files when Supervisor builds from the add-on subdirectory."""
import hashlib
import io
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

ARCHIVE = "https://codeload.github.com/kaswani29/local-front-door-ai/zip/refs/heads/main"


def unpack(archive, destination, manifest):
    for line in manifest.splitlines():
        expected, name = line.split("  ")
        data = archive.read("local-front-door-ai-main/" + name)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Source checksum mismatch for {name}")
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


if __name__ == "__main__":
    manifest = Path("source.sha256").read_text(encoding="ascii")
    with urlopen(ARCHIVE, timeout=60) as response, ZipFile(io.BytesIO(response.read())) as archive:
        unpack(archive, Path.cwd(), manifest)
