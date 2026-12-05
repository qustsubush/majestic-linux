from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend import paths, procs
from i18n import t

STATE = paths.STATE
CLIENT_CONFIG = paths.RO_CONFIG
BACKUP = STATE / "perf-backup.json"

SWAPPINESS_TARGET = 60
SWAPPINESS_COMMAND = (
    "sudo sysctl -w vm.swappiness=60\n"
    "printf 'vm.swappiness=60\\n' | sudo tee /etc/sysctl.d/99-majestic.conf"
)

CLIENT_KEYS: dict[str, Any] = {
    "cefUseHardwareAcceleration": True,
    "cefAlwaysFullCopy": False,
    "heapSize": 768,
    "textureBudgetPatch": False,
    "expandedConsole": False,
    "enableDiscordOverlay": False,
    "enableGuildedOverlay": False,
    "enableNvidiaShadowPlayOverlay": False,
    "enableOverwolfOverlay": False,
    "discordRichPresence": False,
    "audioFrameLimit": False,
    "voiceNoiseSuppression": False,
    "voiceInputNormalization": False,
    "voiceAutoInputVolume": False,
    "debug": False,
}


class PerfError(Exception):
    pass


@dataclass(frozen=True)
class ApplyResult:
    changed: int


@dataclass(frozen=True)
class RevertResult:
    restored: int


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PerfError(t("perf.err.client_missing", path=path))
    except (OSError, ValueError) as exc:
        raise PerfError(t("perf.err.read", path=path, err=exc))
    if not isinstance(data, dict):
        raise PerfError(t("perf.err.read", path=path, err="not a JSON object"))
    return data


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise PerfError(t("perf.err.write", path=path, err=exc))


def _read_backup() -> dict | None:
    if not BACKUP.is_file():
        return None
    try:
        data = json.loads(BACKUP.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PerfError(t("perf.err.backup", path=BACKUP, err=exc))
    if not isinstance(data, dict):
        raise PerfError(t("perf.err.backup", path=BACKUP, err="not a JSON object"))
    return data


def launcher_running() -> bool:
    return procs.running("majestic launcher.exe")


def game_running() -> bool:
    return procs.running("gta5.exe") or procs.running("playgtav.exe")


def _ensure_can_write() -> None:
    if launcher_running() or game_running():
        raise PerfError(t("perf.err.running"))


def vm_swappiness() -> int | None:
    proc = Path("/proc/sys/vm/swappiness")
    try:
        return int(proc.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pass
    try:
        out = subprocess.run(
            ["sysctl", "-n", "vm.swappiness"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return int(out.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def swappiness_error() -> str | None:
    value = vm_swappiness()
    if value == SWAPPINESS_TARGET:
        return None
    return t(
        "perf.err.swappiness",
        value="?" if value is None else value,
        command=SWAPPINESS_COMMAND,
    )


def client_matches() -> bool:
    try:
        data = _read_json(CLIENT_CONFIG)
    except PerfError:
        return False
    return all(data.get(key) == value for key, value in CLIENT_KEYS.items())


def profile_ready() -> bool:
    return (
        BACKUP.is_file()
        and vm_swappiness() == SWAPPINESS_TARGET
        and client_matches()
    )


def apply(settings=None) -> ApplyResult:
    error = swappiness_error()
    if error:
        raise PerfError(error)
    _ensure_can_write()
    if not CLIENT_CONFIG.is_file():
        raise PerfError(t("perf.err.client_missing", path=CLIENT_CONFIG))

    data = _read_json(CLIENT_CONFIG)
    backup = _read_backup()
    if backup is None:
        backup = {
            "version": 1,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "client_path": str(CLIENT_CONFIG),
            "vm_swappiness": vm_swappiness(),
            "keys": {
                key: {"present": key in data, "value": data.get(key)}
                for key in CLIENT_KEYS
            },
        }
        _write_json(BACKUP, backup)

    changed = 0
    for key, value in CLIENT_KEYS.items():
        if data.get(key) != value or key not in data:
            data[key] = value
            changed += 1
    _write_json(CLIENT_CONFIG, data)

    if settings is not None:
        settings.setValue("perf/recommended", True)
        settings.sync()
    return ApplyResult(changed)


def install_profile(_cfg, log) -> None:
    result = apply(None)
    log(t("perf.log.install", count=result.changed))


def revert(settings) -> RevertResult:
    backup = _read_backup()
    if backup is None:
        settings.setValue("perf/recommended", False)
        settings.sync()
        return RevertResult(0)

    _ensure_can_write()
    data = _read_json(CLIENT_CONFIG)
    restored = 0
    keys = backup.get("keys")
    if not isinstance(keys, dict):
        raise PerfError(t("perf.err.backup", path=BACKUP, err="missing keys"))
    for key, info in keys.items():
        if not isinstance(info, dict):
            continue
        if info.get("present"):
            data[key] = info.get("value")
        else:
            data.pop(key, None)
        restored += 1
    _write_json(CLIENT_CONFIG, data)

    try:
        BACKUP.unlink()
    except OSError as exc:
        raise PerfError(t("perf.err.backup", path=BACKUP, err=exc))
    settings.setValue("perf/recommended", False)
    settings.sync()
    return RevertResult(restored)
