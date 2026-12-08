"""Local configuration and sync state storage (mode 0600)."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

CONFIG_DIR = Path.home() / ".config" / "stremio-trakt-sync"
CONFIG_PATH = CONFIG_DIR / "config.json"
STATE_PATH = CONFIG_DIR / "state.json"
TRAKT_SHOWS_CACHE_PATH = CONFIG_DIR / "trakt_shows_cache.json"
LOCK_PATH = CONFIG_DIR / "sync.lock"

DEFAULT_LIKED_RATING = 8
DEFAULT_LOVED_RATING = 10


class SyncLockedError(RuntimeError):
    """Raised when another sync process holds the lock."""


@contextmanager
def sync_lock(path: Path = LOCK_PATH) -> Iterator[None]:
    """Acquire an exclusive non-blocking lock to prevent concurrent OAuth token refresh races."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SyncLockedError(
                    f"Another stremio-trakt-sync process is already running (lock: {path})."
                ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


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
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Config file {path} is corrupted ({exc}). Fix it or re-run `stremio-trakt-sync setup`."
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Config file {path} has unexpected format (expected JSON object).")
    return data


def save_config(config: dict[str, Any], path: Path = CONFIG_PATH) -> None:
    _atomic_write_json(path, config, mode=0o600)


def _default_state() -> dict[str, Any]:
    return {"synced_ratings": {}, "not_found": {}, "consecutive_failures": 0}


def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state root is not a JSON object")
    except (json.JSONDecodeError, ValueError, OSError):
        # Recover automatically from a corrupted state file instead of failing every future run
        try:
            backup = path.with_suffix(".json.corrupt")
            os.replace(path, backup)
        except OSError:
            pass
        return _default_state()
    data.setdefault("synced_ratings", {})
    data.setdefault("not_found", {})
    data.setdefault("consecutive_failures", 0)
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
