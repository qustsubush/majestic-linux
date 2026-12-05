from __future__ import annotations

from pathlib import Path

APP_ID = 271590
STEAM = Path.home() / ".local/share/Steam"
GTA_DIR = STEAM / "steamapps/common/Grand Theft Auto V"
COMPAT = STEAM / "steamapps/compatdata" / str(APP_ID)
PFX = COMPAT / "pfx"
STATE = Path.home() / ".local/state/majesticrplinux"
LAUNCHER_DATA = PFX / "drive_c/users/steamuser/AppData/Roaming/majestic-launcher"
RO_CONFIG = LAUNCHER_DATA / "Multiplayer/majestic.json"
LOGS_DIR = STATE / "logs"
LEGACY_LOG = STATE / "launcher.log"
