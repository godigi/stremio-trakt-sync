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


def _is_source_checkout(root: Path) -> bool:
    return (root / "pyproject.toml").exists()


def _in_virtualenv() -> bool:
    return sys.prefix != sys.base_prefix


def _build_plist(hour: int, minute: int) -> dict:
    project_root = _project_root()
    is_checkout = _is_source_checkout(project_root)
    env_vars = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}

    # For source checkouts outside a venv, use `/usr/bin/env python3` so Homebrew Python
    # version upgrades (e.g. 3.15 -> 3.16) never break the scheduled job.
    if is_checkout and not _in_virtualenv():
        program_args = ["/usr/bin/env", "python3", "-m", "stremio_trakt_sync", "sync"]
    else:
        program_args = [sys.executable, "-m", "stremio_trakt_sync", "sync"]

    plist: dict = {
        "Label": LABEL,
        "ProgramArguments": program_args,
        "EnvironmentVariables": env_vars,
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
        "RunAtLoad": False,
    }
    if is_checkout:
        plist["WorkingDirectory"] = str(project_root)
        env_vars["PYTHONPATH"] = str(project_root)
    return plist


def trim_log_file(
    path: Path = LOG_PATH,
    max_bytes: int = 512 * 1024,
    keep_bytes: int = 256 * 1024,
) -> bool:
    """Keep the launchd log file bounded by trimming old lines when it exceeds max_bytes."""
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return False
        data = path.read_bytes()
        tail = data[-keep_bytes:]
        newline_idx = tail.find(b"\n")
        if newline_idx != -1 and newline_idx + 1 < len(tail):
            tail = tail[newline_idx + 1 :]
        path.write_bytes(tail)
        return True
    except OSError:
        return False


def notify_macos(title: str, message: str) -> None:
    """Display a subtle macOS desktop notification (best-effort, no-op on other OSes)."""
    if sys.platform != "darwin":
        return
    clean_title = title.replace("\\", "\\\\").replace('"', '\\"')
    clean_msg = message.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:200]
    script = f'display notification "{clean_msg}" with title "{clean_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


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
