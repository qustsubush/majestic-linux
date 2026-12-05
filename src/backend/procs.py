from __future__ import annotations

from pathlib import Path
from typing import Iterator

GAME_MARKERS = ("gta5.exe", "playgtav.exe")


def iter_pids() -> Iterator[int]:
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.isdigit():
            yield int(entry.name)


def cmdline(pid: int) -> str | None:
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    text = raw.replace(b"\0", b" ").decode(errors="replace").strip()
    return text or None


def environ(pid: int) -> dict[str, str]:
    try:
        raw = (Path("/proc") / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            result[key.decode(errors="replace")] = value.decode(errors="replace")
    return result


def running(needle: str) -> bool:
    needle = needle.lower()
    for pid in iter_pids():
        text = cmdline(pid)
        if text and needle in text.lower():
            return True
    return False


def game_processes(pfx: Path, limit: int | None = None,
                   skip_types: bool = False) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    prefix = str(pfx)
    for pid in iter_pids():
        text = cmdline(pid)
        if text is None:
            continue
        low = text.lower()
        if not any(marker in low for marker in GAME_MARKERS):
            continue
        if skip_types and "--type=" in low:
            continue
        if environ(pid).get("WINEPREFIX") != prefix:
            continue
        found.append((pid, text))
        if limit is not None and len(found) >= limit:
            break
    return found


def game_pids(pfx: Path, limit: int | None = None) -> list[int]:
    return [pid for pid, _ in game_processes(pfx, limit=limit)]
