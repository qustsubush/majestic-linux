from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from backend import debug, gamemode, packages, patch_proton, paths, perf, procs, steam
from i18n import t

Log = Callable[[str], None]

APP_ID = paths.APP_ID
STEAM = paths.STEAM
GTA_DIR = paths.GTA_DIR
COMPAT = paths.COMPAT
PFX = paths.PFX

SHORTCUT_NAME = "Majestic RP Linux"
SHORTCUT_ID = "majesticrplinux"

STATE = paths.STATE
SHIM_SO = STATE / "nolcall.so"
LOGS_DIR = paths.LOGS_DIR
LEGACY_LOG = paths.LEGACY_LOG
UPDATE_STATE = STATE / "applied_update.txt"

STEAM_BAT = PFX / "drive_c/majestic/steam-run.bat"
OLD_STEAM_BAT = PFX / "drive_c/steam-run.bat"
LAUNCHER_DATA = paths.LAUNCHER_DATA
RO_DIR = PFX / "drive_c/Games/MAJESTIC_GTA/Russia Online"
RO_CONFIG = paths.RO_CONFIG
RO_HASHMAP = LAUNCHER_DATA / "hashMap_v3_GAME_RO.json"
RO_BACKUP = LAUNCHER_DATA / "Multiplayer/backup/GTA5.exe"
RO_HASH_PREFIX = "ro-game-v1:"
RO_WATCH_LOG = STATE / "ro-watch.log"
RO_WATCH_LOCK = STATE / "ro-watch.lock"
RO_WATCH_POLL = 5
RO_WATCH_TIMEOUT = 2 * 60 * 60
EMOJI_TTF = PFX / "drive_c/windows/Fonts/seguiemj.ttf"
EMOJI_FAMILY = "Segoe UI Emoji"
WINETRICKS_LOG = PFX / "winetricks.log"

CACHE = STATE / "cache"
SETUP_URL = "https://cdn.majestic-files.net/launcher/cis/MajesticLauncherSetup.exe"
EMOJI_URL = "https://github.com/mozilla/twemoji-colr/releases/download/v0.7.0/Twemoji.Mozilla.ttf"
EMOJI_SHA256 = "6d90152ee0d29e82fe2a87793af5aa4b7ad13e6538360889e141e81ed299ee8e"
EMOJI_SRC = CACHE / "Twemoji.Mozilla.ttf"
LAUNCHER_PROC = r"^[A-Za-z]:\\.*Majestic Launcher\.exe"
UPDATE_GLOBS = ("new-launcher-updater/pending/*.exe", "*updater*/pending/*.exe")
UPDATE_ARGS = ("--updated", "/S", "--force-run")
UPDATE_WAIT = 45
LAUNCH_GRACE = 4

STEAM_BAT_TEXT = "\r\n".join([
    "@echo off",
    'set "GAMEARGS="',
    'for /f "tokens=4 delims=/" %%a in ("%~1") do set "GAMEARGS=%%a"',
    'cd /d "S:\\steamapps\\common\\Grand Theft Auto V"',
    'start "" PlayGTAV.exe %GAMEARGS%',
]) + "\r\n"
STEAM_CMD = r'C:\windows\system32\cmd.exe /c C:\majestic\steam-run.bat "%1"'

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

NOLCALL_C = r"""
#include <stdlib.h>
#include <string.h>
__attribute__((constructor))
static void nolcall_init(void) {
    const char *v = getenv("LC_ALL");
    if (v && strcmp(v, "C") == 0)
        unsetenv("LC_ALL");
}
"""

class SetupError(Exception):
    pass


@dataclass
class Config:
    extra_args: str = ""
    proton: str = ""
    debug: dict = field(default_factory=dict)
    debug_extra: str = ""
    profile: bool = False
    gamemode_install: bool = False


_current: subprocess.Popen | None = None
_cancel = threading.Event()
_proton_id = ""


def _base_env() -> dict:
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
        if orig is not None:
            env["LD_LIBRARY_PATH"] = orig
        else:
            env.pop("LD_LIBRARY_PATH", None)
    return env


def _run(cmd, log: Log, env=None, cwd=None, check=True) -> int:
    global _current
    log("$ " + " ".join(shlex.quote(str(c)) for c in cmd))
    if env is None:
        env = _base_env()
    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd], env=env, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", start_new_session=True,
        )
    except FileNotFoundError:
        raise SetupError(t("err.cmd_not_found", cmd=cmd[0]))
    _current = proc
    try:
        for raw in proc.stdout:
            log(ANSI.sub("", raw.rstrip("\n")))
    finally:
        proc.wait()
        _current = None
    if check and proc.returncode != 0:
        raise SetupError(t("err.exit_code", name=Path(str(cmd[0])).name, code=proc.returncode))
    return proc.returncode


def _wineserver(args: list[str], timeout: float | None = None) -> None:
    ws = _proton_dir() / "files/bin/wineserver"
    if not ws.is_file():
        return
    try:
        subprocess.run(
            [str(ws), *args],
            env={**_base_env(), "WINEPREFIX": str(PFX)},
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        pass


def stop(force: bool = False) -> None:
    _cancel.set()
    proc = _current
    if proc and proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass
    _wineserver(["-k"])


def use_config(cfg: Config) -> None:
    global _proton_id
    _proton_id = cfg.proton


def _target() -> patch_proton.Target:
    return patch_proton.target_for(_proton_id)


def _proton_dir() -> Path:
    tg = _target()
    if (tg.patched / "proton").is_file() and patch_proton.is_patched(tg.patched):
        return tg.patched
    return tg.source


def proton_bin() -> Path:
    p = _proton_dir() / "proton"
    if not p.is_file():
        raise SetupError(t("err.proton_missing", name=p.parent.name))
    return p


def _env(cfg: Config, preload: bool = False) -> dict:
    env = _base_env()
    env.update(
        STEAM_COMPAT_DATA_PATH=str(COMPAT),
        STEAM_COMPAT_CLIENT_INSTALL_PATH=str(STEAM),
        SteamAppId=str(APP_ID),
        SteamGameId=str(APP_ID),
    )
    if preload and SHIM_SO.is_file():
        old = env.get("LD_PRELOAD", "")
        env["LD_PRELOAD"] = f"{SHIM_SO}:{old}" if old else str(SHIM_SO)
    if preload:
        env.update(debug.resolve(cfg.debug, cfg.debug_extra).env)
    return env


def proton_run(args, cfg: Config, log: Log, **kw) -> int:
    return _run([proton_bin(), "run", *args], log, env=_env(cfg), **kw)


def missing_packages(cfg: Config, include_optional: bool = True) -> list[str]:
    miss = []
    if not shutil.which("protontricks"):
        miss.append("protontricks")
    if not is_shim_built() and not shutil.which("gcc"):
        miss.append("gcc")
    if include_optional and cfg.gamemode_install and not gamemode.package_installed():
        miss.append("gamemode")
    return miss


def wait_for_packages(cfg: Config, log: Log, on_missing: Callable[[list[str], str, str], None],
                      poll: float = 2.0) -> None:
    shown: list[str] = []
    while True:
        missing = missing_packages(cfg)
        if not missing:
            if shown:
                on_missing([], "", "")
                log(t("gui.packages_ok"))
            return
        if missing != shown:
            shown = missing
            command = packages.install_command(missing) or ""
            on_missing(missing, command, packages.detect_package_manager() or "")
            log(t("gui.waiting_packages", pkgs=", ".join(missing)))
            if command:
                log("$ " + command)
        if _cancel.wait(poll):
            on_missing([], "", "")
            raise SetupError(t("err.cancelled"))


def find_launcher() -> Path | None:
    base = PFX / "drive_c/users/steamuser/AppData/Local"
    if not base.is_dir():
        return None
    return next(base.rglob("Majestic Launcher.exe"), None)


def kill_launcher() -> None:
    subprocess.run(["pkill", "-f", LAUNCHER_PROC], capture_output=True, env=_base_env())


def is_proton_patched() -> bool:
    """Both the loader patch and the ACPI battery fix must be in place."""
    root = _target().patched
    return patch_proton.is_patched(root) and patch_proton.is_battery_patched(root)


def create_patched_proton(cfg: Config, log: Log) -> None:
    try:
        patch_proton.create_patched_copy(_target(), log)
    except patch_proton.PatchError as e:
        raise SetupError(str(e))


def is_compat_tool_set() -> bool:
    try:
        return steam.compat_tool(APP_ID) == _target().name
    except (OSError, steam.SteamConfigError):
        return False


def set_compat_tool(cfg: Config, log: Log) -> None:
    if steam.steam_running():
        raise SetupError(t("err.steam_running"))
    name = _target().name
    try:
        steam.set_compat_tool(APP_ID, name)
    except (OSError, steam.SteamConfigError) as e:
        raise SetupError(t("err.steam_config", err=e))
    log(t("gui.compat_set", name=name))


def is_launcher_installed() -> bool:
    return find_launcher() is not None


def _download(url: str, dst: Path, log: Log) -> None:
    log(t("log.downloading", url=url))
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    try:
        with urllib.request.urlopen(url, timeout=60) as r, tmp.open("wb") as f:
            shutil.copyfileobj(r, f)
        tmp.replace(dst)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        raise SetupError(t("err.download", url=url, err=e))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _flush_registry() -> None:
    _wineserver(["-w"], timeout=30)


def _wait(cond: Callable[[], bool], seconds: float = 10.0, step: float = 1.0) -> bool:
    deadline = time.monotonic() + seconds
    while not cond():
        if _cancel.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return cond()
        _cancel.wait(min(step, remaining))
    return True


def is_powershell_installed() -> bool:
    try:
        lines = WINETRICKS_LOG.read_text(errors="ignore").splitlines()
    except OSError:
        return False
    return "powershell" in (ln.strip() for ln in lines)


def install_powershell(cfg: Config, log: Log) -> None:
    _run(["protontricks", str(APP_ID), "powershell"], log)
    if not is_powershell_installed():
        raise SetupError(t("err.powershell"))


def install_launcher(cfg: Config, log: Log) -> None:
    installer = CACHE / "MajesticLauncherSetup.exe"
    _download(SETUP_URL, installer, log)
    _run(["protontricks-launch", "--appid", str(APP_ID), installer], log,
         env=_env(cfg))
    log(t("log.wait_install"))
    time.sleep(5)
    if not is_launcher_installed():
        raise SetupError(t("err.launcher_after_install"))


def is_steam_handler_patched() -> bool:
    try:
        reg = (PFX / "system.reg").read_text(errors="ignore")
    except OSError:
        return False
    return STEAM_BAT.is_file() and "majestic\\\\steam-run.bat" in reg


def patch_steam_handler(cfg: Config, log: Log) -> None:
    kill_launcher()
    STEAM_BAT.parent.mkdir(parents=True, exist_ok=True)
    STEAM_BAT.write_bytes(STEAM_BAT_TEXT.encode())
    OLD_STEAM_BAT.unlink(missing_ok=True)
    base = r"HKLM\Software\Classes\steam"
    proton_run(["reg", "add", base, "/ve", "/t", "REG_SZ", "/d", "URL:steam protocol", "/f"], cfg, log)
    proton_run(["reg", "add", base, "/v", "URL Protocol", "/t", "REG_SZ", "/d", "", "/f"], cfg, log)
    proton_run(["reg", "add", base + r"\shell\open\command", "/ve", "/t", "REG_SZ",
                "/d", STEAM_CMD, "/f"], cfg, log)
    _flush_registry()
    if not _wait(is_steam_handler_patched):
        raise SetupError(t("err.steam_handler"))


def is_shim_built() -> bool:
    return SHIM_SO.is_file()


def build_shim(cfg: Config, log: Log) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    src = STATE / "nolcall.c"
    src.write_text(NOLCALL_C)
    _run(["gcc", "-shared", "-fPIC", "-O2", "-o", SHIM_SO, src], log)


def is_emoji_installed() -> bool:
    try:
        reg = (PFX / "system.reg").read_text(errors="ignore").lower()
    except OSError:
        return False
    return EMOJI_TTF.is_file() and EMOJI_TTF.stat().st_size > 0 and "seguiemj.ttf" in reg


def _emoji_source(log: Log) -> Path:
    if EMOJI_SRC.is_file() and _sha256(EMOJI_SRC) == EMOJI_SHA256:
        return EMOJI_SRC
    EMOJI_SRC.unlink(missing_ok=True)
    _download(EMOJI_URL, EMOJI_SRC, log)
    if _sha256(EMOJI_SRC) != EMOJI_SHA256:
        EMOJI_SRC.unlink(missing_ok=True)
        raise SetupError(t("err.emoji_checksum"))
    return EMOJI_SRC


def rename_font(src: Path, dst: Path) -> None:
    from fontTools.ttLib import TTFont

    font = TTFont(str(src))
    names = font["name"]

    def put(name_id: int, text: str) -> None:
        names.removeNames(nameID=name_id)
        names.setName(text, name_id, 3, 1, 0x409)
        names.setName(text, name_id, 1, 0, 0)

    put(0, "Emoji artwork: Twemoji, Copyright Twitter, Inc and other contributors, CC-BY 4.0. "
           "Font: Mozilla twemoji-colr, Apache 2.0. Modified: family name changed.")
    put(1, "Segoe UI Emoji")
    put(2, "Regular")
    put(3, "Local rename of Twemoji Mozilla 0.7.0")
    put(4, "Segoe UI Emoji")
    put(6, "SegoeUIEmoji")
    put(13, "Emoji artwork licensed under CC-BY 4.0; font code under Apache License 2.0.")
    put(14, "https://creativecommons.org/licenses/by/4.0/")
    font.save(str(dst))


def install_emoji(cfg: Config, log: Log) -> None:
    src = _emoji_source(log)
    kill_launcher()
    EMOJI_TTF.parent.mkdir(parents=True, exist_ok=True)
    try:
        rename_font(src, EMOJI_TTF)
    except Exception as e:
        raise SetupError(t("err.font_rename", err=e))
    proton_run([
        "reg", "add", r"HKLM\Software\Microsoft\Windows NT\CurrentVersion\Fonts",
        "/v", f"{EMOJI_FAMILY} (TrueType)", "/t", "REG_SZ", "/d", EMOJI_TTF.name, "/f",
    ], cfg, log)
    _flush_registry()
    if not _wait(is_emoji_installed):
        raise SetupError(t("err.emoji_registry"))


@dataclass
class Step:
    title: str
    done: Callable[[], bool]
    run: Callable[[Config, Log], None]
    optional: bool = False


@dataclass(frozen=True)
class Requirement:
    title: str
    command: str
    done: Callable[[], bool]


def requirements(cfg: Config) -> list[Requirement]:
    items: list[Requirement] = []
    if cfg.profile:
        items.append(Requirement(
            t("req.profile_swappiness"),
            perf.SWAPPINESS_COMMAND,
            lambda: perf.vm_swappiness() == perf.SWAPPINESS_TARGET,
        ))
    if cfg.gamemode_install and not gamemode.group_member():
        commands = []
        if not gamemode.group_exists():
            commands.append("sudo groupadd -r gamemode")
        commands.append('sudo usermod -aG gamemode "$USER"')
        items.append(Requirement(
            t("req.gamemode_group"),
            "\n".join(commands),
            gamemode.group_member,
        ))
    if cfg.gamemode_install and shutil.which("systemctl") \
            and not gamemode.service_active():
        items.append(Requirement(
            t("req.gamemode_service"),
            gamemode.service_command(),
            gamemode.service_active,
        ))
    return items


def wait_for_requirements(cfg: Config, log: Log,
                          on_requirements: Callable[[list[str]], None],
                          poll: float = 2.0) -> None:
    shown: list[tuple[str, str]] = []
    while True:
        pending = [req for req in requirements(cfg) if not req.done()]
        if not pending:
            if shown:
                on_requirements([])
                log(t("gui.requirements_ok"))
            return
        current = [(req.title, req.command) for req in pending]
        if current != shown:
            shown = current
            on_requirements([req.command for req in pending])
            for req in pending:
                log(t("gui.waiting_requirement", title=req.title, cmd=req.command))
        if _cancel.wait(poll):
            on_requirements([])
            raise SetupError(t("err.cancelled"))


def steps(cfg: Config) -> list[Step]:
    use_config(cfg)
    items = [
        Step(t("step.proton"), is_proton_patched, create_patched_proton),
        Step(t("step.compat"), is_compat_tool_set, set_compat_tool),
        Step(t("step.powershell"), is_powershell_installed, install_powershell),
        Step(t("step.launcher"), is_launcher_installed, install_launcher),
        Step(t("step.handler"), is_steam_handler_patched, patch_steam_handler),
        Step(t("step.emoji"), is_emoji_installed, install_emoji, optional=True),
        Step(t("step.ru_fix"), is_shim_built, build_shim),
    ]
    if cfg.profile:
        items.append(Step(t("step.profile"), perf.profile_ready,
                          perf.install_profile, optional=True))
    if cfg.gamemode_install:
        items.append(Step(t("step.gamemode"), gamemode.is_configured,
                          gamemode.install, optional=True))
    return items


def required_done(cfg: Config) -> bool:
    return all(st.done() for st in steps(cfg) if not st.optional)


def is_installed(cfg: Config) -> bool:
    return not missing_packages(cfg, include_optional=False) and required_done(cfg)


def install(cfg: Config, log: Log,
            on_step: Callable[[int, str], None] | None = None,
            on_missing: Callable[[list[str], str, str], None] | None = None,
            on_requirements: Callable[[list[str]], None] | None = None) -> None:
    use_config(cfg)
    on_step = on_step or (lambda i, state: None)
    on_missing = on_missing or (lambda pkgs, command, manager: None)
    on_requirements = on_requirements or (lambda commands: None)
    _cancel.clear()
    if not GTA_DIR.is_dir():
        raise SetupError(t("err.gta_missing"))
    if not PFX.is_dir():
        raise SetupError(t("err.no_prefix"))
    wait_for_packages(cfg, log, on_missing)
    wait_for_requirements(cfg, log, on_requirements)
    for i, st in enumerate(steps(cfg)):
        if _cancel.is_set():
            raise SetupError(t("err.cancelled"))
        if st.done():
            on_step(i, "done")
            log(t("gui.step_done", title=st.title))
            continue
        on_step(i, "running")
        log(t("gui.step_run", title=st.title))
        try:
            st.run(cfg, log)
        except (SetupError, gamemode.GamemodeError, perf.PerfError, OSError) as e:
            if not st.optional:
                on_step(i, "error")
                if not isinstance(e, SetupError):
                    raise SetupError(str(e))
                raise
            on_step(i, "warn")
            log(t("gui.step_warn", title=st.title, err=e))
            continue
        on_step(i, "done")
    log(t("gui.install_done"))


def open_logs_dir() -> None:
    open_dir(LOGS_DIR)


DIAG_SKIP = (
    "wineserver", "services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe",
    "explorer.exe", "rpcss.exe", "conhost.exe", "tabtip", "winemenubuilder",
    "preloader", "steam.exe",
)


def _inspect_proc(pid: int) -> tuple[str, str | None, bool] | None:
    cmd = procs.cmdline(pid)
    if cmd is None:
        return None
    env = procs.environ(pid)
    if env.get("WINEPREFIX") != str(PFX):
        return None
    try:
        maps = (Path("/proc") / str(pid) / "maps").read_text(errors="ignore")
    except OSError:
        return None
    low = cmd.lower()
    if "--type=" in low or any(k in low for k in DIAG_SKIP):
        return None
    return cmd, env.get("LC_ALL"), SHIM_SO.name in maps


def _watch_shim(log: Log, stop_evt: threading.Event) -> None:
    seen: set[int] = set()
    while not stop_evt.wait(3):
        for pid in procs.iter_pids():
            if pid in seen:
                continue
            info = _inspect_proc(pid)
            if info is None:
                continue
            seen.add(pid)
            cmd, lc, loaded = info
            log(t("diag.shim", pid=pid, name=cmd[-90:],
                  lc=lc if lc is not None else t("diag.unset"),
                  state=t("diag.loaded" if loaded else "diag.not_loaded")))


def launcher_running() -> bool:
    try:
        r = subprocess.run(["pgrep", "-f", LAUNCHER_PROC], capture_output=True, env=_base_env())
    except FileNotFoundError:
        return False
    return r.returncode == 0


def _update_signature(path: Path) -> str:
    st = path.stat()
    return f"{path.name}|{st.st_size}|{int(st.st_mtime)}"


def find_pending_update() -> Path | None:
    base = PFX / "drive_c/users/steamuser/AppData/Local"
    if not base.is_dir():
        return None
    files = [f for pattern in UPDATE_GLOBS for f in base.glob(pattern) if f.is_file()]
    if not files:
        return None
    newest = max(files, key=lambda f: f.stat().st_mtime)
    try:
        applied = UPDATE_STATE.read_text().strip()
    except OSError:
        applied = ""
    return None if _update_signature(newest) == applied else newest


def apply_pending_update(cfg: Config, log: Log) -> bool:
    upd = find_pending_update()
    if upd is None:
        return False
    log(t("log.update_found", name=upd.name))
    kill_launcher()
    _wait(lambda: not launcher_running(), 10)
    code = _run(["protontricks-launch", "--appid", str(APP_ID), upd, *UPDATE_ARGS], log,
                env=_env(cfg), check=False)
    log(t("log.update_exit", code=code))
    if code == 0:
        STATE.mkdir(parents=True, exist_ok=True)
        UPDATE_STATE.write_text(_update_signature(upd))
    if _wait(launcher_running, UPDATE_WAIT):
        log(t("log.update_started"))
        return True
    log(t("log.update_not_started"))
    return False


def _link_steam_drive(log: Log) -> None:
    s_drive = PFX / "dosdevices/s:"
    try:
        if s_drive.is_symlink() or s_drive.exists():
            s_drive.unlink()
        s_drive.symlink_to(STEAM)
    except OSError as e:
        log(t("gui.drive_s_fail", err=e))


def _add_ro_base(src: Path, dst: Path) -> tuple[int, int, int]:
    """Populate the Russia Online folder with the base GTA V files.

    Hardlinks are used so the 121 GB Steam install is not duplicated. If the
    prefix lives on another filesystem, fall back to symlinks.
    """
    linked = symlinked = skipped = 0
    dst_resolved = dst.resolve()
    for root, _dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        target_root = dst / rel
        try:
            target_root.resolve().relative_to(dst_resolved)
        except (OSError, ValueError):
            continue
        target_root.mkdir(parents=True, exist_ok=True)
        for name in files:
            source = Path(root) / name
            target = target_root / name
            if target.exists() or target.is_symlink():
                skipped += 1
                continue
            try:
                os.link(source, target)
                linked += 1
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                target.symlink_to(source)
                symlinked += 1
    return linked, symlinked, skipped


def _install_ro_exe(ro: Path, backup: Path, log: Log) -> None:
    """Use the launcher backup GTA5.exe for the standalone RO install."""
    dst = ro / "GTA5.exe"
    try:
        backup_size = backup.stat().st_size
    except OSError:
        log(t("log.ro_backup_missing", path=backup))
        return
    try:
        same_size = dst.stat().st_size == backup_size
    except OSError:
        same_size = False
    if same_size:
        return
    try:
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        shutil.copy2(backup, dst)
    except OSError as e:
        log(t("log.ro_exe_error", err=e))
        return
    log(t("log.ro_exe"))


def _apply_ro_overrides(ro: Path, hashmap: Path, log: Log) -> tuple[int, int, int]:
    """Materialize the RO game-base files under their real GTA V paths."""
    try:
        resources = json.loads(hashmap.read_text(encoding="utf-8"))["resources"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        log(t("log.ro_hashmap_error", err=e))
        return 0, 0, 0

    applied = missing = errors = 0
    ro_resolved = ro.resolve()
    for path in resources:
        rel = str(path).replace("\\", "/").lstrip("/")
        if not rel or ".." in rel.split("/"):
            continue
        digest = hashlib.sha256((RO_HASH_PREFIX + rel.lower()).encode()).hexdigest()[:32]
        source = ro / digest
        if not source.is_file():
            missing += 1
            continue
        target = ro.joinpath(*rel.split("/"))
        try:
            target.resolve().relative_to(ro_resolved)
        except (OSError, ValueError):
            errors += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            os.link(source, target)
            applied += 1
        except OSError as e:
            if e.errno == errno.EXDEV:
                try:
                    shutil.copy2(source, target)
                    applied += 1
                    continue
                except OSError:
                    pass
            errors += 1
    return applied, missing, errors


def _windows_to_prefix(value: str) -> Path | None:
    """Map a Wine/Windows path such as C:\\Games\\... to its prefix path."""
    value = value.replace("\\", "/")
    match = re.fullmatch(r"([A-Za-z]):/(.*)", value)
    if match is None:
        return None
    drive, rest = match.group(1).lower(), match.group(2)
    if drive == "c":
        root = PFX / "drive_c"
    else:
        link = PFX / "dosdevices" / f"{drive}:"
        try:
            root = link.resolve(strict=True)
        except OSError:
            return None
    return root.joinpath(*rest.split("/"))


def _ro_candidates() -> list[Path]:
    """Find the actual Russia Online folder used by the launcher."""
    paths = [RO_DIR]
    try:
        config = json.loads(RO_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        config = {}
    gtapath = config.get("gtapath") if isinstance(config, dict) else None
    if isinstance(gtapath, str) and gtapath:
        path = _windows_to_prefix(gtapath)
        if path is not None and path.name.lower() == "russia online":
            paths.append(path)
    seen: set[str] = set()
    unique = []
    for path in paths:
        key = os.path.normpath(str(path))
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _prepare_ro_dir(ro: Path, log: Log) -> None:
    try:
        if ro.resolve() == GTA_DIR.resolve():
            log(t("log.ro_same_dir"))
            return
    except OSError:
        pass
    if (GTA_DIR / "GTA5.exe").is_file():
        linked, symlinked, skipped = _add_ro_base(GTA_DIR, ro)
        if linked or symlinked:
            log(t("log.ro_base", linked=linked, symlinked=symlinked, skipped=skipped))
    else:
        log(t("log.ro_gta_missing", path=GTA_DIR))
    _install_ro_exe(ro, RO_BACKUP, log)
    applied, missing, errors = _apply_ro_overrides(ro, RO_HASHMAP, log)
    log(t("log.ro_overrides", count=applied))
    if missing:
        log(t("log.ro_override_missing", count=missing))
    if errors:
        log(t("log.ro_override_error", count=errors))


def prepare_russia_online(log: Log) -> None:
    """Make the Russia Online folder a runnable GTA V install.

    The launcher downloads only the RO game-base files there; the actual base
    game must be present for the patcher to start and inject GTA5.exe.
    """
    for ro in _ro_candidates():
        if not ro.is_dir() or not RO_HASHMAP.is_file():
            continue
        if not _ro_game_base_complete(ro):
            continue
        log(t("log.ro_prepare", path=ro))
        try:
            _prepare_ro_dir(ro, log)
        except OSError as e:
            log(t("log.ro_error", err=e))
            continue
        log(t("log.ro_ready"))


def _ro_watch_signature() -> tuple[int, int] | None:
    try:
        stat = RO_HASHMAP.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _ro_game_base_complete(ro: Path) -> bool:
    try:
        resources = json.loads(RO_HASHMAP.read_text(encoding="utf-8"))["resources"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    for path in resources:
        rel = str(path).replace("\\", "/").lstrip("/")
        if not rel or ".." in rel.split("/"):
            continue
        digest = hashlib.sha256((RO_HASH_PREFIX + rel.lower()).encode()).hexdigest()[:32]
        if not (ro / digest).is_file():
            return False
    return True


def _ro_watch_ready() -> bool:
    return any(ro.is_dir() and _ro_game_base_complete(ro) for ro in _ro_candidates())


def _ro_base_ready() -> bool:
    return any(
        (ro / "GTA5.exe").is_file() and (ro / "x64j.rpf").is_file()
        for ro in _ro_candidates()
        if ro.is_dir()
    )


def game_running() -> bool:
    try:
        result = subprocess.run(["pgrep", "-f", r"GTA5\.exe"],
                                capture_output=True, env=_base_env())
    except FileNotFoundError:
        return False
    return result.returncode == 0


def watch_russia_online() -> None:
    """Prepare RO while the launcher is already open.

    This covers the first download: the launcher writes the game-base files
    into Russia Online after Majestic Linux has already started, so a one-shot
    preparation at app startup would otherwise miss it.
    """
    STATE.mkdir(parents=True, exist_ok=True)
    try:
        lock = RO_WATCH_LOCK.open("w")
    except OSError as e:
        print(f"[ro-watch] cannot open lock: {e}", flush=True)
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[ro-watch] another watcher is already running", flush=True)
        lock.close()
        return

    started = time.monotonic()
    seen_launcher = launcher_running()
    missing_checks = 0
    last_signature = None
    last_attempt = 0.0
    print("[ro-watch] started", flush=True)
    try:
        while time.monotonic() - started < RO_WATCH_TIMEOUT:
            now = time.monotonic()
            if launcher_running():
                seen_launcher = True
                missing_checks = 0
            else:
                missing_checks += 1
                if seen_launcher and missing_checks >= 3:
                    print("[ro-watch] launcher exited", flush=True)
                    break
                if not seen_launcher and now - started > 60:
                    print("[ro-watch] launcher did not start, stopping", flush=True)
                    break

            if (RO_HASHMAP.is_file() and _ro_watch_ready()
                    and not game_running()):
                signature = _ro_watch_signature()
                if (signature is not None and signature != last_signature
                        and now - last_attempt >= 10):
                    last_attempt = now
                    lines: list[str] = []
                    prepare_russia_online(lines.append)
                    for line in lines:
                        print(f"[ro-watch] {line}", flush=True)
                    if _ro_base_ready():
                        last_signature = signature

            time.sleep(RO_WATCH_POLL)
        else:
            print("[ro-watch] timeout", flush=True)
    finally:
        print("[ro-watch] finished", flush=True)
        lock.close()


def _spawn_ro_watch(log: Log) -> None:
    """Start a detached helper that prepares RO after a first download."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        out = RO_WATCH_LOG.open("ab", buffering=0)
    except OSError as e:
        log(t("log.ro_watch_error", err=e))
        return

    if getattr(sys, "frozen", False):
        command = [sys.executable, "--ro-watch"]
    else:
        app = Path(__file__).resolve().parents[1] / "app" / "app.py"
        command = [sys.executable, str(app), "--ro-watch"]

    try:
        subprocess.Popen(
            command, env=_base_env(), stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    except OSError as e:
        log(t("log.ro_watch_error", err=e))
    else:
        log(t("log.ro_watch"))
    finally:
        out.close()


def _launcher_cmd(cfg: Config) -> tuple[Path, list]:
    exe = find_launcher()
    if exe is None:
        raise SetupError(t("err.launcher_missing"))
    wrappers = debug.resolve(cfg.debug, cfg.debug_extra).wrappers
    return exe, [*wrappers, "protontricks-launch", "--appid", str(APP_ID), exe,
                 *shlex.split(cfg.extra_args)]


def _spawn_detached(cfg: Config, log: Log, out) -> int | None:
    exe, cmd = _launcher_cmd(cfg)
    log("$ " + " ".join(shlex.quote(str(c)) for c in cmd))
    try:
        proc = subprocess.Popen(
            [str(c) for c in cmd], env=_env(cfg, preload=True), cwd=exe.parent,
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise SetupError(t("err.cmd_not_found", cmd=cmd[0]))
    try:
        return proc.wait(timeout=LAUNCH_GRACE)
    except subprocess.TimeoutExpired:
        return None


def _run_watched(cfg: Config, log: Log, updated: bool) -> int:
    stop_evt = threading.Event()
    threading.Thread(target=_watch_shim, args=(log, stop_evt), daemon=True).start()
    code = 0
    try:
        while True:
            if updated:
                _wait(lambda: not launcher_running(), float("inf"), 2.0)
            else:
                exe, cmd = _launcher_cmd(cfg)
                code = _run(cmd, log, env=_env(cfg, preload=True), cwd=exe.parent, check=False)
            if _cancel.is_set():
                break
            updated = apply_pending_update(cfg, log)
            if not updated:
                break
        return code
    finally:
        stop_evt.set()


def _log_debug_setup(cfg: Config, log: Log) -> None:
    resolved = debug.resolve(cfg.debug, cfg.debug_extra)
    for note in resolved.notes:
        log(f"[debug] {note}")
    for key, value in sorted(resolved.env.items()):
        log(f"[debug] {key}={value}")
    if resolved.wrappers:
        log("[debug] wrappers: " + " ".join(resolved.wrappers))


def run_diagnostics(log: Log) -> None:
    debug.diagnose(PFX, log, env=_base_env())


def open_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.Popen(["xdg-open", str(path)], env=_base_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except FileNotFoundError:
        raise SetupError(t("err.cmd_not_found", cmd="xdg-open"))


def launch(cfg: Config, log: Log, detach_out=None) -> int | None:
    use_config(cfg)
    if find_launcher() is None:
        raise SetupError(t("err.launcher_missing"))
    _cancel.clear()
    STATE.mkdir(parents=True, exist_ok=True)
    _log_debug_setup(cfg, log)
    _link_steam_drive(log)
    prepare_russia_online(log)
    updated = apply_pending_update(cfg, log)
    _spawn_ro_watch(log)
    if detach_out is None:
        return _run_watched(cfg, log, updated)
    if updated:
        return None
    return _spawn_detached(cfg, log, detach_out)


def _png_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise SetupError(t("err.not_png"))
    return struct.unpack(">II", head[16:24])


def _desktop_quote(arg: str) -> str:
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return '"' + arg.replace("%", "%%") + '"'


def create_shortcut(icon_png: Path, command: list[str]) -> Path:
    if not icon_png.is_file():
        raise SetupError(t("err.icon_missing", path=icon_png))
    w, h = _png_size(icon_png)
    size = f"{w}x{h}" if w == h else "256x256"
    share = Path.home() / ".local/share"
    icon_dst = share / "icons/hicolor" / size / "apps" / f"{SHORTCUT_ID}.png"
    icon_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(icon_png, icon_dst)

    apps = share / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    desktop = apps / f"{SHORTCUT_ID}.desktop"
    exec_line = " ".join(_desktop_quote(str(c)) for c in command)
    desktop.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={SHORTCUT_NAME}\n"
        "Comment=Installation, patches and launch of the Majestic launcher on Linux\n"
        "Comment[ru]=Установка, патчи и запуск лаунчера Majestic на Linux\n"
        f"Exec={exec_line}\n"
        f"Icon={SHORTCUT_ID}\n"
        "Terminal=false\n"
        "Categories=Game;\n"
        f"StartupWMClass={SHORTCUT_ID}\n",
        encoding="utf-8",
    )
    desktop.chmod(0o755)
    for cmd in (["gtk-update-icon-cache", "-q", "-t", str(share / "icons/hicolor")],
                ["update-desktop-database", str(apps)]):
        try:
            subprocess.run(cmd, capture_output=True, env=_base_env())
        except FileNotFoundError:
            pass
    return desktop