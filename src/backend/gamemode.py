from __future__ import annotations

import grp
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from backend import packages, paths, procs
from i18n import t

STATE = paths.STATE
PFX = paths.PFX
WRAPPER = Path.home() / ".local/bin/gamemoderun"
CONFIG = Path.home() / ".config/gamemode.ini"
GROUP = "gamemode"
ASSET = (
    Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    / "assets"
    / "gamemoderun"
)

CONFIG_TEXT = """# Managed by Majestic Linux.
# renice=10 is negated by GameMode and becomes nice -10.
[general]
renice=10
ioprio=0
softrealtime=off
desiredgov=performance
disable_splitlock=1
reaper_freq=5
"""


class GamemodeError(Exception):
    pass


@dataclass(frozen=True)
class Status:
    package: bool
    group: bool
    group_member: bool
    group_active: bool
    service: bool
    wrapper: bool
    config: bool
    nice: bool

    @property
    def ready(self) -> bool:
        return self.package and self.wrapper and self.config and self.service


def package_installed() -> bool:
    return shutil.which("gamemoded") is not None


def package_install_command() -> str | None:
    return packages.install_command(["gamemode"])


def _group_entry():
    try:
        return grp.getgrnam(GROUP)
    except KeyError:
        return None


def _username() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", "")


def group_exists() -> bool:
    return _group_entry() is not None


def group_member() -> bool:
    entry = _group_entry()
    if entry is None:
        return False
    user = _username()
    return entry.gr_gid in os.getgroups() or user in entry.gr_mem


def group_active() -> bool:
    entry = _group_entry()
    return bool(entry and entry.gr_gid in os.getgroups())


def service_active() -> bool:
    if shutil.which("systemctl") is None:
        return False
    for cmd in (
        ["systemctl", "--user", "is-active", "--quiet", "gamemoded"],
        ["systemctl", "is-active", "--quiet", "gamemoded"],
    ):
        try:
            if subprocess.run(
                cmd, capture_output=True, timeout=3, check=False
            ).returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


def service_command() -> str:
    user_unit = Path("/usr/lib/systemd/user/gamemoded.service")
    local_unit = Path.home() / ".config/systemd/user/gamemoded.service"
    if user_unit.exists() or local_unit.exists():
        return "systemctl --user enable --now gamemoded"
    return "sudo systemctl enable --now gamemoded"


def wrapper_ok() -> bool:
    return WRAPPER.is_file() and os.access(WRAPPER, os.X_OK)


def config_ok() -> bool:
    try:
        text = CONFIG.read_text(encoding="utf-8")
    except OSError:
        return False
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return (
        values.get("renice") == "10"
        and values.get("ioprio") == "0"
        and values.get("softrealtime") == "off"
        and values.get("desiredgov") == "performance"
        and values.get("disable_splitlock") == "1"
        and values.get("reaper_freq") == "5"
    )


def nice_limit_ok() -> bool:
    try:
        return subprocess.run(
            ["nice", "-n", "-10", "true"],
            capture_output=True, timeout=5, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def status() -> Status:
    return Status(
        package=package_installed(),
        group=group_exists(),
        group_member=group_member(),
        group_active=group_active(),
        service=service_active(),
        wrapper=wrapper_ok(),
        config=config_ok(),
        nice=nice_limit_ok(),
    )


def is_configured() -> bool:
    return status().ready


def required_commands(st: Status | None = None) -> list[str]:
    st = st or status()
    commands: list[str] = []
    if not st.package:
        commands.append(package_install_command() or "# install the gamemode package")
    if not st.group:
        commands.append("sudo groupadd -r gamemode")
    if not st.group_member:
        commands.append('sudo usermod -aG gamemode "$USER"')
    if not st.group_active or not st.nice:
        commands.append("# after that: log out and back in (or reboot)")
    if not st.service:
        commands.append(service_command())
    return commands


def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = path.with_name(path.name + f".bak.{stamp}")
    try:
        shutil.copy2(path, dst)
    except OSError:
        return None
    return dst


def _write_wrapper(log) -> None:
    try:
        content = ASSET.read_text(encoding="utf-8")
    except OSError as exc:
        raise GamemodeError(t("gm.err.asset", path=ASSET, err=exc))
    try:
        WRAPPER.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GamemodeError(t("gm.err.write", path=WRAPPER, err=exc))
    if WRAPPER.is_file():
        try:
            old = WRAPPER.read_text(encoding="utf-8")
        except OSError:
            old = ""
        if old != content:
            backup = _backup(WRAPPER)
            if backup is not None:
                log(t("gm.log.backup", path=backup))
    tmp = WRAPPER.with_name(WRAPPER.name + ".tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.chmod(0o755)
        os.replace(tmp, WRAPPER)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise GamemodeError(t("gm.err.write", path=WRAPPER, err=exc))
    log(t("gm.log.wrapper", path=WRAPPER))


def _write_config(log) -> None:
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GamemodeError(t("gm.err.write", path=CONFIG, err=exc))
    if CONFIG.is_file():
        try:
            old = CONFIG.read_text(encoding="utf-8")
        except OSError:
            old = ""
        if old != CONFIG_TEXT:
            backup = _backup(CONFIG)
            if backup is not None:
                log(t("gm.log.backup", path=backup))
    tmp = CONFIG.with_name(CONFIG.name + ".tmp")
    try:
        tmp.write_text(CONFIG_TEXT, encoding="utf-8")
        os.replace(tmp, CONFIG)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise GamemodeError(t("gm.err.write", path=CONFIG, err=exc))
    log(t("gm.log.config", path=CONFIG))


def _enable_service(log) -> None:
    if service_active():
        log(t("gm.log.service_ok"))
        return
    cmd = service_command()
    if shutil.which("systemctl") is None or not cmd.startswith("systemctl --user"):
        log(t("gm.log.command", cmd=cmd))
        return
    try:
        proc = subprocess.run(
            cmd.split(), capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(t("gm.log.service_fail", err=exc))
        log(t("gm.log.command", cmd=cmd))
        return
    if proc.returncode == 0:
        log(t("gm.log.service_ok"))
    else:
        detail = (proc.stderr or proc.stdout or "").strip()
        log(t("gm.log.service_fail", err=detail or f"code {proc.returncode}"))
        log(t("gm.log.command", cmd=cmd))


def game_pids() -> list[int]:
    return procs.game_pids(PFX)


def self_test(log) -> bool:
    fake = str(
        PFX
        / "drive_c/users/steamuser/AppData/Roaming/majestic-launcher/"
        "Multiplayer/backup/GTA5.exe"
    )
    env = dict(os.environ)
    env["WINEPREFIX"] = str(PFX)
    proc = None
    try:
        proc = subprocess.Popen(
            ["bash", "-c", f"exec -a {shlex.quote(fake)} sleep 5"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(0.4)
        detected = proc.pid in game_pids()
        if not detected and wrapper_ok():
            try:
                out = subprocess.run(
                    [str(WRAPPER), "--detect-test"],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                detected = str(proc.pid) in out.stdout.split()
            except (OSError, subprocess.TimeoutExpired):
                pass
        log(t("gm.log.selftest", result="ok" if detected else "failed"))
        return detected
    except OSError as exc:
        log(t("gm.log.selftest", result=f"error: {exc}"))
        return False
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


def install(_cfg, log) -> None:
    log(t("gm.log.install"))
    _write_wrapper(log)
    _write_config(log)
    _enable_service(log)
    st = status()
    for command in required_commands(st):
        log(t("gm.log.command", cmd=command))
    if not st.nice:
        log(t("gm.log.relogin"))
    self_test(log)
    log(t("gm.log.done"))
