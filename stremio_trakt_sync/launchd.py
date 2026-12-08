"""macOS launchd LaunchAgent installer/manager for daily automatic sync."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.local.stremio-trakt-sync"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG_PATH = Path.home() / "Library" / "Logs" / "stremio-trakt-sync.log"


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _build_plist(hour: int, minute: int) -> dict:
    python_bin = sys.executable
    project_root = str(_project_root())
    return {
        "Label": LABEL,
        "ProgramArguments": [python_bin, "-m", "stremio_trakt_sync", "sync"],
        "WorkingDirectory": project_root,
        "EnvironmentVariables": {
            "PYTHONPATH": project_root,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
        "RunAtLoad": False,
    }


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise RuntimeError(
            "Built-in `schedule` uses macOS launchd. On Linux, use cron or systemd "
            "(see README.md for an example)."
        )


def install_schedule(hour: int = 4, minute: int = 0) -> Path:
    _require_macos()
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Bootout existing job if already loaded (ignore error if not loaded)
    subprocess.run(
        ["launchctl", "bootout", f"{_gui_domain()}/{LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    plist_data = _build_plist(hour=hour, minute=minute)
    with PLIST_PATH.open("wb") as fh:
        plistlib.dump(plist_data, fh)

    res = subprocess.run(
        ["launchctl", "bootstrap", _gui_domain(), str(PLIST_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"launchctl bootstrap failed (code {res.returncode}): {res.stderr.strip()}"
        )
    return PLIST_PATH


def uninstall_schedule() -> bool:
    _require_macos()
    subprocess.run(
        ["launchctl", "bootout", f"{_gui_domain()}/{LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if PLIST_PATH.exists():
        PLIST_PATH.unlink()
        return True
    return False


def schedule_status() -> dict:
    if sys.platform != "darwin":
        return {
            "label": LABEL,
            "installed": False,
            "loaded": False,
            "schedule_time": None,
            "plist_path": str(PLIST_PATH),
            "log_path": str(LOG_PATH),
        }
    installed = PLIST_PATH.exists()
    loaded = False
    schedule_time = None
    if installed:
        try:
            with PLIST_PATH.open("rb") as fh:
                data = plistlib.load(fh)
            cal = data.get("StartCalendarInterval") or {}
            if "Hour" in cal and "Minute" in cal:
                schedule_time = f"{int(cal['Hour']):02d}:{int(cal['Minute']):02d}"
        except Exception:
            pass

    res = subprocess.run(
        ["launchctl", "print", f"{_gui_domain()}/{LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    loaded = res.returncode == 0
    return {
        "label": LABEL,
        "installed": installed,
        "loaded": loaded,
        "schedule_time": schedule_time,
        "plist_path": str(PLIST_PATH),
        "log_path": str(LOG_PATH),
    }
