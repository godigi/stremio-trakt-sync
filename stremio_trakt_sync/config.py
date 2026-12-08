"""Local configuration and sync state storage (mode 0600)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

CONFIG_DIR = Path.home() / ".config" / "stremio-trakt-sync"
CONFIG_PATH = CONFIG_DIR / "config.json"
STATE_PATH = CONFIG_DIR / "state.json"
TRAKT_SHOWS_CACHE_PATH = CONFIG_DIR / "trakt_shows_cache.json"

DEFAULT_LIKED_RATING = 8
DEFAULT_LOVED_RATING = 10


def _atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_config(config: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    _atomic_write_json(path, config, mode=0o600)


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"synced_ratings": {}}
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    data.setdefault("synced_ratings", {})
    return data


def save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    _atomic_write_json(path, state, mode=0o600)


def load_trakt_shows_cache(path: Path = TRAKT_SHOWS_CACHE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_trakt_shows_cache(cache: dict[str, Any], path: Path = TRAKT_SHOWS_CACHE_PATH) -> None:
    _atomic_write_json(path, cache, mode=0o600)
