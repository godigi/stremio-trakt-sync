"""Exact Python port of Stremio's stremio-watched-bitfield and video sorting."""

from __future__ import annotations

import base64
import math
import zlib
from datetime import datetime
from typing import Any, Iterable

_MIN_SORT_KEY = -(1 << 63)


def _parse_released_ms(released: Any) -> int:
    """Parse an ISO-8601 released timestamp to Unix milliseconds, matching stremio-core."""
    if not released or not isinstance(released, str):
        return _MIN_SORT_KEY
    try:
        iso = released.strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return _MIN_SORT_KEY


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def sort_series_videos(videos: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort series videos identically to stremio-core LibraryItemState::watched_bitfield.

    Order: (season, episode, released_timestamp_ms), missing fields sort first, stable sort.
    """

    def sort_key(video: dict[str, Any]) -> tuple[int, int, int]:
        if not isinstance(video, dict):
            return (_MIN_SORT_KEY, _MIN_SORT_KEY, _MIN_SORT_KEY)
        season = video.get("season")
        episode = video.get("episode")
        # Cinemeta sometimes nests series info or provides top-level season/episode
        if season is None and isinstance(video.get("seriesInfo"), dict):
            season = video["seriesInfo"].get("season")
        if episode is None and isinstance(video.get("seriesInfo"), dict):
            episode = video["seriesInfo"].get("episode")

        s_int = _safe_int(season)
        e_int = _safe_int(episode)
        season_key = s_int if s_int is not None else _MIN_SORT_KEY
        episode_key = e_int if e_int is not None else _MIN_SORT_KEY
        released_key = _parse_released_ms(video.get("released"))
        return (season_key, episode_key, released_key)

    return sorted((v for v in videos if isinstance(v, dict)), key=sort_key)


class BitField8:
    """LSB-first packed bitfield matching Stremio's BitField8."""

    def __init__(self, size: int) -> None:
        self.length = max(0, size)
        n_bytes = math.ceil(self.length / 8)
        self.values = bytearray(n_bytes)

    @classmethod
    def from_packed(cls, compressed: bytes, length: int | None = None) -> "BitField8":
        raw = zlib.decompress(compressed)
        bf = cls(0)
        bf.values = bytearray(raw)
        bf.length = length if isinstance(length, int) else len(bf.values) * 8
        n_bytes = math.ceil(bf.length / 8)
        if n_bytes > len(bf.values):
            bf.values.extend(bytes(n_bytes - len(bf.values)))
        return bf

    def get(self, index: int) -> bool:
        if index < 0 or index >= self.length:
            return False
        byte_idx = index // 8
        bit = index % 8
        if byte_idx >= len(self.values):
            return False
        return (self.values[byte_idx] & (1 << bit)) != 0

    def set(self, index: int, value: bool) -> None:
        if index < 0 or index >= self.length:
            return
        byte_idx = index // 8
        bit = index % 8
        mask = 1 << bit
        if value:
            self.values[byte_idx] |= mask
        else:
            self.values[byte_idx] &= ~mask

    def last_index_of(self, value: bool) -> int:
        for i in range(self.length - 1, -1, -1):
            if self.get(i) == value:
                return i
        return -1

    def to_packed(self) -> bytes:
        return zlib.compress(bytes(self.values))


def encode_watched_video_ids(watched_ids: set[str], video_ids: list[str]) -> str:
    """Encode a set of watched video IDs into Stremio's state.watched bitfield format.

    Mirrors watchedBitfield.serialize() from Stremio/stremio-watched-bitfield.
    """
    if not watched_ids or not video_ids:
        return ""
    bf = BitField8(len(video_ids))
    for i, vid in enumerate(video_ids):
        if vid in watched_ids:
            bf.set(i, True)
    last_idx = bf.last_index_of(True)
    if last_idx < 0:
        return ""
    b64 = base64.b64encode(bf.to_packed()).decode("ascii")
    return f"{video_ids[last_idx]}:{last_idx + 1}:{b64}"


def decode_watched_video_ids(serialized: str, video_ids: list[str]) -> list[str]:
    """Decode Stremio's state.watched bitfield string against sorted video IDs.

    Mirrors watchedBitfield.constructAndResize(serialized, videoIds) from
    Stremio/stremio-watched-bitfield.
    """
    if not serialized or not video_ids:
        return []

    # Format: {anchor_video_id}:{anchor_length}:{base64(zlib(bitfield))}
    # anchor_video_id itself may contain colons (e.g. tt0944947:1:1), so split from right.
    parts = serialized.rsplit(":", 2)
    if len(parts) != 3:
        return []

    anchor_video_id, anchor_len_str, b64_buf = parts
    try:
        anchor_length = int(anchor_len_str)
    except ValueError:
        return []

    try:
        anchor_video_idx = video_ids.index(anchor_video_id)
    except ValueError:
        return []

    try:
        compressed = base64.b64decode(b64_buf)
        offset = (anchor_length - 1) - anchor_video_idx
        if offset != 0:
            prev_buf = BitField8.from_packed(compressed, anchor_length)
            resized = BitField8(len(video_ids))
            for i in range(len(video_ids)):
                idx_in_prev = i + offset
                if 0 <= idx_in_prev < prev_buf.length:
                    resized.set(i, prev_buf.get(idx_in_prev))
            bitfield = resized
        else:
            bitfield = BitField8.from_packed(compressed, len(video_ids))
    except Exception:
        return []

    return [vid for i, vid in enumerate(video_ids) if bitfield.get(i)]
