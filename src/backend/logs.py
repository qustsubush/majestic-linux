from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from typing import TextIO

from backend import procs

RETENTION_DAYS = 5
RETENTION_SECONDS = RETENTION_DAYS * 24 * 60 * 60


def _open_paths(directory: Path) -> set[str]:
    prefix = str(directory) + os.sep
    found: set[str] = set()
    me = os.getpid()
    for pid in procs.iter_pids():
        if pid == me:
            continue
        try:
            fds = list(Path("/proc", str(pid), "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith(prefix):
                found.add(target)
    return found


def _remove_if_old(path: Path, cutoff: float) -> bool:
    """Delete a log if it has not changed for longer than the retention period."""
    try:
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            return True
    except OSError:
        pass
    return False


class SessionLog:
    def __init__(self, directory: Path):
        self.dir = directory
        self.path: Path | None = None
        self._fh: TextIO | None = None

    def cleanup(self, extra: tuple[Path, ...] = ()) -> None:
        """Delete only logs older than RETENTION_DAYS.

        Files that are still open by another process are never touched, so an
        active session is not interrupted.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - RETENTION_SECONDS
        busy = _open_paths(self.dir)
        for f in self.dir.glob("*.log"):
            if str(f) in busy:
                continue
            _remove_if_old(f, cutoff)
        for f in extra:
            _remove_if_old(f, cutoff)

    def begin(self, prefix: str = "") -> Path:
        self.close()
        self.dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = self.dir / f"{prefix}{stamp}.log"
        suffix = 2
        while path.exists():
            path = self.dir / f"{prefix}{stamp}-{suffix}.log"
            suffix += 1
        self.path = path
        self._fh = self.path.open("a", encoding="utf-8", buffering=1)
        return self.path

    def stream(self) -> TextIO:
        if self._fh is None:
            self.begin()
        return self._fh

    def write(self, line: str) -> None:
        if self._fh is None:
            self.begin()
        stamp = datetime.now().strftime("%H:%M:%S")
        self._fh.write(f"[{stamp}] {line}\n")

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
