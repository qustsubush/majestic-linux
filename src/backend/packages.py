from __future__ import annotations

import os
import shutil

PACKAGE_MANAGERS = {
    "pacman": ("pacman", "-S", "--needed"),
    "apt": ("apt", "install"),
    "dnf": ("dnf", "install"),
    "zypper": ("zypper", "install"),
    "xbps-install": ("xbps-install", "-S"),
}


def detect_package_manager() -> str | None:
    return next((name for name in PACKAGE_MANAGERS if shutil.which(name)), None)


def install_command(pkgs: list[str]) -> str | None:
    pm = detect_package_manager()
    if pm is None:
        return None
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    return " ".join([*prefix, *PACKAGE_MANAGERS[pm], *pkgs])
