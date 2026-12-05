"""Call-folder storage behind a small interface (phase 8 adds an S3 implementation)."""

import io
import os
import re
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Protocol, cast

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class Storage(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def open_writer(self, key: str) -> BinaryIO: ...
    def list(self, prefix: str) -> list[str]: ...
    def find_call(self, uuid: str) -> str | None: ...
    def path(self, key: str) -> Path: ...


def call_prefix(uuid: str, started_at: datetime) -> str:
    """`yyyy/mm/dd/uuid` using the UTC date of call start."""
    if not UUID_RE.fullmatch(uuid):
        raise ValueError("invalid call uuid")
    if started_at.utcoffset() is None:
        raise ValueError("started_at must be timezone-aware")
    return f"{started_at.astimezone(UTC):%Y/%m/%d}/{uuid}"


class _AtomicWriter(io.BufferedWriter):
    """Writes to a temp file; close() renames it into place, an exception in `with` discards it."""

    def __init__(self, target: Path) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
        os.fchmod(fd, 0o640)
        self._tmp, self._target, self._discard = Path(tmp), target, False
        super().__init__(io.FileIO(fd, "w"))

    def close(self) -> None:
        if self.closed:
            return
        try:
            if not self._discard:
                self.flush()
                os.fsync(self.fileno())
            super().close()
            if not self._discard:
                os.replace(self._tmp, self._target)
        finally:
            self._tmp.unlink(missing_ok=True)

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self._discard = exc_type is not None
        self.close()


class LocalStorage:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def path(self, key: str) -> Path:
        parts = key.split("/")
        if "\\" in key or "\0" in key or any(p in ("", ".", "..") for p in parts):
            raise ValueError("invalid storage key")
        path = self.root.joinpath(*parts)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("storage key escapes the root")
        return path

    def put(self, key: str, data: bytes) -> None:
        with self.open_writer(key) as f:
            f.write(data)

    def get(self, key: str) -> bytes:
        """Regular files only: other services write this volume, and a FIFO would block the reader."""

        # shortcut: only the last component is checked for a symlink; path() keeps the others in the root.
        def opener(path: str, flags: int) -> int:
            return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        with open(self.path(key), "rb", opener=opener) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError("not a regular file")
            return f.read()

    def open_writer(self, key: str) -> BinaryIO:
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        return cast(BinaryIO, _AtomicWriter(target))

    def list(self, prefix: str) -> list[str]:
        """All keys starting with `prefix` (S3 semantics); temp files are hidden."""
        parent = prefix.rpartition("/")[0]
        base = self.path(parent) if parent else self.root
        keys = (
            (Path(d) / f).relative_to(self.root).as_posix()
            for d, _, files in os.walk(base)
            for f in files
            if not f.startswith(".")
        )
        return sorted(k for k in keys if k.startswith(prefix))

    def find_call(self, uuid: str) -> str | None:
        """`yyyy/mm/dd/uuid` of the call with metadata.json. Visits day folders, not their files."""
        if not UUID_RE.fullmatch(uuid):
            raise ValueError("invalid call uuid")
        year, two = "[0-9]" * 4, "[0-9]" * 2
        found = min(self.root.glob(f"{year}/{two}/{two}/{uuid}/metadata.json"), default=None)
        return None if found is None else found.parent.relative_to(self.root).as_posix()
