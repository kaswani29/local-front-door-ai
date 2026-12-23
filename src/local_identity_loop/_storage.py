"""Short-lived SQLite connections and cross-process serialization."""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def private_fd(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise PermissionError("Refusing symbolic link")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if os.name == "posix":
        os.fchmod(fd, 0o600)
    return fd


@contextmanager
def mutex(path, blocking=True):
    with os.fdopen(private_fd(path), "r+b") as handle:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


class Database:
    schema = ""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        os.close(private_fd(self.db_path))
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(self.schema)
        if os.name == "posix":
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(self.db_path) + suffix)
                if sidecar.exists() and not sidecar.is_symlink():
                    os.chmod(sidecar, 0o600)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()
