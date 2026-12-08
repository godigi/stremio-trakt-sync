"""Stremio API client for library watch history and Liked/Loved catalogs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .bitfield import (
    decode_watched_video_ids,
    encode_watched_video_ids,
    sort_series_videos,
)

STREMIO_API_BASE = "https://api.strem.io/api"
CINEMETA_BASE = "https://v3-cinemeta.strem.io"
LIKES_BASE = "https://likes.stremio.com"
USER_AGENT = f"stremio-trakt-sync/{__version__}"
MAX_CATALOG_PAGES = 100

_IMDB_RE = re.compile(r"^tt\d+$")
_TMDB_RE = re.compile(r"^tmdb:(\d+)$")
_EPISODE_ID_RE = re.compile(r"^(tt\d+|tmdb:\d+):(\d+):(\d+)$")


class StremioError(RuntimeError):
    """Raised when a Stremio API request fails."""


@dataclass(frozen=True)
class MediaId:
    id_type: str  # "imdb" or "tmdb"
    value: str | int

    def to_trakt_ids(self) -> dict[str, Any]:
        return {self.id_type: self.value}

    def key(self) -> str:
        return f"{self.id_type}:{self.value}"


@dataclass
class WatchedMovie:
    media_id: MediaId
    title: str
    watched_at: str | None = None


@dataclass
class WatchedShow:
    media_id: MediaId
    title: str
    episodes: set[tuple[int, int]] = field(default_factory=set)


@dataclass
class ReactionItem:
    media_type: str  # "movie" or "show"
    media_id: MediaId
    title: str


def parse_media_id(raw_id: str | None) -> MediaId | None:
    if not raw_id or not isinstance(raw_id, str):
        return None
    raw_id = raw_id.strip()
    if _IMDB_RE.match(raw_id):
        return MediaId("imdb", raw_id)
    tmdb_match = _TMDB_RE.match(raw_id)
    if tmdb_match:
        return MediaId("tmdb", int(tmdb_match.group(1)))
    return None


def _normalize_timestamp(ts: Any) -> str | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        iso = ts.strip()
        if iso.endswith("Z"):
            iso = iso[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso)
        if dt.year < 2000:
            return None
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        return None


def _safe_int(val: Any, default: int | None = None) -> int | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 30,
    max_retries: int = 3,
) -> Any:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            try:
                return json.loads(raw)
            except json.JSONDecodeError as exc:
                # Transient proxy/CDN HTML error page or truncated response
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                snippet = raw.strip().replace("\n", " ")[:160]
                raise StremioError(
                    f"Non-JSON response from {url}: {snippet!r}"
                ) from exc
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 429 and attempt < max_retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = float(retry_after) if retry_after and retry_after.isdigit() else (2 ** attempt)
                time.sleep(min(delay, 20.0))
                continue
            if exc.code >= 500 and attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            raise StremioError(f"HTTP {exc.code} from {url}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            reason = getattr(exc, "reason", str(exc))
            raise StremioError(f"Network error calling {url}: {reason}") from exc

    raise StremioError(f"Exceeded retries calling {url}")


def _extract_stremio_error(resp: Any) -> str | None:
    if not isinstance(resp, dict):
        return f"Unexpected response type ({type(resp).__name__})"
    err = resp.get("error")
    if not err:
        return None
    if isinstance(err, dict):
        return err.get("message") or str(err)
    return str(err)


def login(email: str, password: str) -> tuple[str, dict[str, Any]]:
    """Log in to Stremio and return (auth_key, user_dict)."""
    resp = _http_json(
        f"{STREMIO_API_BASE}/login",
        payload={"type": "Auth", "email": email, "password": password},
    )
    err = _extract_stremio_error(resp)
    if err:
        raise StremioError(f"Stremio login failed: {err}")
    result = resp.get("result") or {}
    auth_key = result.get("authKey") if isinstance(result, dict) else None
    if not auth_key:
        raise StremioError("Stremio login did not return an authKey.")
    return auth_key, (result.get("user") if isinstance(result.get("user"), dict) else {})


def verify_auth_key(auth_key: str) -> dict[str, Any]:
    """Verify an existing Stremio authKey and return the user profile."""
    resp = _http_json(
        f"{STREMIO_API_BASE}/getUser",
        payload={"type": "GetUser", "authKey": auth_key},
    )
    err = _extract_stremio_error(resp)
    if err:
        raise StremioError(f"Invalid Stremio authKey: {err}")
    result = resp.get("result")
    if not isinstance(result, dict) or not result.get("_id"):
        raise StremioError("Invalid Stremio authKey (empty user response).")
    return result


def fetch_library(auth_key: str) -> list[dict[str, Any]]:
    """Fetch all Stremio libraryItem entries (includes watch history even if removed from library)."""
    resp = _http_json(
        f"{STREMIO_API_BASE}/datastoreGet",
        payload={
            "authKey": auth_key,
            "collection": "libraryItem",
            "ids": [],
            "all": True,
        },
        timeout=60,
    )
    err = _extract_stremio_error(resp)
    if err:
        raise StremioError(f"Failed to fetch Stremio library: {err}")
    result = resp.get("result")
    if not isinstance(result, list):
        raise StremioError(
            f"Unexpected datastoreGet response format (expected list, got {type(result).__name__})."
        )
    return result


def fetch_series_meta(raw_id: str) -> dict[str, Any] | None:
    """Fetch series metadata (video list) from Cinemeta for bitfield decoding."""
    encoded = urllib.parse.quote(raw_id, safe="")
    url = f"{CINEMETA_BASE}/meta/series/{encoded}.json"
    try:
        data = _http_json(url, timeout=20)
    except StremioError:
        return None
    meta = data.get("meta") if isinstance(data, dict) else None
    return meta if isinstance(meta, dict) else None


class SeriesMetaCache:
    """Per-run Cinemeta metadata cache with concurrent prefetching."""

    def __init__(self, fetcher=fetch_series_meta, max_workers: int = 6) -> None:
        self._fetcher = fetcher
        self._max_workers = max_workers
        self._cache: dict[str, dict[str, Any] | None] = {}

    def prefetch(self, raw_ids: list[str]) -> None:
        to_fetch = [rid for rid in dict.fromkeys(raw_ids) if rid not in self._cache]
        if not to_fetch:
            return
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            futs = {pool.submit(self._fetcher, rid): rid for rid in to_fetch}
            for fut in as_completed(futs):
                rid = futs[fut]
                try:
                    self._cache[rid] = fut.result()
                except Exception:
                    self._cache[rid] = None

    def get(self, raw_id: str) -> dict[str, Any] | None:
        if raw_id not in self._cache:
            self._cache[raw_id] = self._fetcher(raw_id)
        return self._cache[raw_id]


def put_library_items(auth_key: str, changes: list[dict[str, Any]], chunk_size: int = 50) -> int:
    """Write updated or new libraryItem documents to Stremio via datastorePut."""
    if not changes:
        return 0
    written = 0
    for i in range(0, len(changes), chunk_size):
        chunk = changes[i : i + chunk_size]
        resp = _http_json(
            f"{STREMIO_API_BASE}/datastorePut",
            payload={
                "authKey": auth_key,
                "collection": "libraryItem",
                "changes": chunk,
            },
            timeout=60,
        )
        if isinstance(resp, dict) and resp.get("error"):
            msg = resp["error"].get("message") or str(resp["error"])
            raise StremioError(f"datastorePut failed: {msg}")
        written += len(chunk)
    return written


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _poster_url_for_id(raw_id: str) -> str:
    if _IMDB_RE.match(raw_id):
        return f"https://images.metahub.space/poster/small/{raw_id}/img"
    return ""


def _max_iso(ts1: str | None, ts2: str | None) -> str:
    norm1 = _normalize_timestamp(ts1)
    norm2 = _normalize_timestamp(ts2)
    if norm1 and norm2:
        return max(norm1, norm2)
    return norm1 or norm2 or _utc_now_iso()


def build_watched_movie_library_item(
    existing_item: dict[str, Any] | None,
    raw_id: str,
    title: str,
    watched_at: str | None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Create or update a Stremio movie libraryItem marking it watched (without adding to Library)."""
    now = now_iso or _utc_now_iso()
    last_watched = _normalize_timestamp(watched_at) or now

    if existing_item is not None:
        item = copy.deepcopy(existing_item)
        state = item.setdefault("state", {})
        state["timesWatched"] = max(1, _safe_int(state.get("timesWatched"), 0) or 0)
        state["lastWatched"] = _max_iso(state.get("lastWatched"), last_watched)
        state["timeOffset"] = 0
        item["_mtime"] = now
        return item

    return {
        "_id": raw_id,
        "removed": True,
        "temp": True,
        "_ctime": now,
        "_mtime": now,
        "state": {
            "lastWatched": last_watched,
            "timeWatched": 0,
            "timeOffset": 0,
            "overallTimeWatched": 0,
            "timesWatched": 1,
            "flaggedWatched": 0,
            "duration": 0,
            "video_id": "",
            "watched": "",
            "noNotif": False,
            "season": 0,
            "episode": 0,
        },
        "name": title or raw_id,
        "type": "movie",
        "poster": _poster_url_for_id(raw_id),
        "posterShape": "poster",
        "background": "",
        "logo": "",
        "year": "",
    }


def build_watched_series_library_item(
    existing_item: dict[str, Any] | None,
    raw_id: str,
    title: str,
    trakt_episodes: set[tuple[int, int]],
    videos: list[dict[str, Any]],
    last_watched_at: str | None,
    now_iso: str | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[int, int]]]:
    """Union Trakt watched episodes into a Stremio series libraryItem's bitfield.

    Returns (updated_library_item_or_None, list_of_newly_marked_episodes).
    Only marks episodes that exist in Cinemeta's video list so bitfield alignment is exact.
    """
    if not trakt_episodes or not videos:
        return None, []

    sorted_videos = sort_series_videos(videos)
    video_ids = [v.get("id", "") for v in sorted_videos]

    # Build lookup from (season, episode) -> video_id
    se_to_vid: dict[tuple[int, int], str] = {}
    vid_to_se: dict[str, tuple[int, int]] = {}
    for v in sorted_videos:
        vid = v.get("id", "")
        if not vid:
            continue
        season = _safe_int(v.get("season"))
        episode = _safe_int(v.get("episode"))
        if season is None and isinstance(v.get("seriesInfo"), dict):
            season = _safe_int(v["seriesInfo"].get("season"))
        if episode is None and isinstance(v.get("seriesInfo"), dict):
            episode = _safe_int(v["seriesInfo"].get("episode"))
        if season is None or episode is None:
            m = _EPISODE_ID_RE.match(vid)
            if m:
                season = int(m.group(2))
                episode = int(m.group(3))
        if season is not None and episode is not None:
            pair = (season, episode)
            se_to_vid.setdefault(pair, vid)
            vid_to_se[vid] = pair

    existing_watched_ids: set[str] = set()
    if existing_item is not None:
        existing_w = (existing_item.get("state") or {}).get("watched")
        if isinstance(existing_w, str) and existing_w.strip():
            existing_watched_ids = set(decode_watched_video_ids(existing_w, video_ids))

    trakt_matched_ids: set[str] = set()
    for pair in trakt_episodes:
        vid = se_to_vid.get(pair)
        if vid:
            trakt_matched_ids.add(vid)

    newly_added_ids = trakt_matched_ids - existing_watched_ids
    if not newly_added_ids:
        return None, []

    union_ids = existing_watched_ids | trakt_matched_ids
    serialized = encode_watched_video_ids(union_ids, video_ids)
    if not serialized:
        return None, []

    newly_added_pairs = sorted(vid_to_se[vid] for vid in newly_added_ids if vid in vid_to_se)
    now = now_iso or _utc_now_iso()
    last_watched = _normalize_timestamp(last_watched_at) or now

    if existing_item is not None:
        item = copy.deepcopy(existing_item)
        state = item.setdefault("state", {})
        state["watched"] = serialized
        state["timesWatched"] = max(_safe_int(state.get("timesWatched"), 0) or 0, len(union_ids))
        state["lastWatched"] = _max_iso(state.get("lastWatched"), last_watched)
        item["_mtime"] = now
        return item, newly_added_pairs

    new_item = {
        "_id": raw_id,
        "removed": True,
        "temp": True,
        "_ctime": now,
        "_mtime": now,
        "state": {
            "lastWatched": last_watched,
            "timeWatched": 0,
            "timeOffset": 0,
            "overallTimeWatched": 0,
            "timesWatched": len(union_ids),
            "flaggedWatched": 0,
            "duration": 0,
            "video_id": "",
            "watched": serialized,
            "noNotif": False,
            "season": 0,
            "episode": 0,
        },
        "name": title or raw_id,
        "type": "series",
        "poster": _poster_url_for_id(raw_id),
        "posterShape": "poster",
        "background": "",
        "logo": "",
        "year": "",
    }
    return new_item, newly_added_pairs


@dataclass
class LibraryWatchlistItem:
    media_type: str  # "movie" or "show"
    media_id: MediaId
    title: str


def extract_library_watchlist(
    library_items: list[dict[str, Any]],
) -> list[LibraryWatchlistItem]:
    """Extract movies/shows explicitly pinned in Stremio's Library (removed=False, temp=False)."""
    items: dict[tuple[str, str], LibraryWatchlistItem] = {}
    for item in library_items:
        if not isinstance(item, dict):
            continue
        if item.get("removed") or item.get("temp"):
            continue
        itype = item.get("type")
        if itype not in ("movie", "series"):
            continue
        raw_id = item.get("_id")
        media_id = parse_media_id(raw_id)
        if not media_id:
            continue
        media_type = "movie" if itype == "movie" else "show"
        title = item.get("name") or raw_id or "Unknown"
        items[(media_type, media_id.key())] = LibraryWatchlistItem(
            media_type=media_type,
            media_id=media_id,
            title=title,
        )
    return list(items.values())


def build_library_watchlist_item(
    existing_item: dict[str, Any] | None,
    raw_id: str,
    item_type: str,  # "movie" or "series"
    title: str,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Pin an item into Stremio's visible Library (removed=False, temp=False)."""
    now = now_iso or _utc_now_iso()
    if existing_item is not None:
        item = copy.deepcopy(existing_item)
        item["removed"] = False
        item["temp"] = False
        item["_mtime"] = now
        return item

    return {
        "_id": raw_id,
        "removed": False,
        "temp": False,
        "_ctime": now,
        "_mtime": now,
        "state": {
            "lastWatched": now,
            "timeWatched": 0,
            "timeOffset": 0,
            "overallTimeWatched": 0,
            "timesWatched": 0,
            "flaggedWatched": 0,
            "duration": 0,
            "video_id": "",
            "watched": "",
            "noNotif": False,
            "season": 0,
            "episode": 0,
        },
        "name": title or raw_id,
        "type": item_type,
        "poster": _poster_url_for_id(raw_id),
        "posterShape": "poster",
        "background": "",
        "logo": "",
        "year": "",
    }


def extract_watched_from_library(
    library_items: list[dict[str, Any]],
    series_meta_fetcher=fetch_series_meta,
    verbose: bool = False,
) -> tuple[list[WatchedMovie], list[WatchedShow], dict[str, int]]:
    """Extract watched movies and watched series episodes from Stremio library items."""
    watched_movies: dict[str, WatchedMovie] = {}
    watched_shows: dict[str, WatchedShow] = {}
    stats = {
        "library_total": len(library_items),
        "skipped_unsupported_ids": 0,
        "skipped_missing_meta": 0,
    }

    # Prefetch Cinemeta metadata concurrently when using a SeriesMetaCache
    if isinstance(series_meta_fetcher, SeriesMetaCache):
        series_ids_to_fetch = [
            item.get("_id")
            for item in library_items
            if isinstance(item, dict)
            and item.get("type") == "series"
            and isinstance((item.get("state") or {}).get("watched"), str)
            and (item.get("state") or {}).get("watched", "").strip()
            and parse_media_id(item.get("_id")) is not None
        ]
        series_meta_fetcher.prefetch([sid for sid in series_ids_to_fetch if sid])
        meta_fn = series_meta_fetcher.get
    else:
        meta_fn = series_meta_fetcher

    for item in library_items:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        raw_id = item.get("_id")
        title = item.get("name") or raw_id or "Unknown"
        state = item.get("state") or {}
        if not isinstance(state, dict):
            continue

        if item_type == "movie":
            times_watched = _safe_int(state.get("timesWatched"), 0) or 0
            if times_watched <= 0:
                continue
            media_id = parse_media_id(raw_id)
            if not media_id:
                stats["skipped_unsupported_ids"] += 1
                continue
            watched_at = _normalize_timestamp(state.get("lastWatched"))
            watched_movies[media_id.key()] = WatchedMovie(
                media_id=media_id,
                title=title,
                watched_at=watched_at,
            )

        elif item_type == "series":
            watched_field = state.get("watched")
            flagged_watched = _safe_int(state.get("flaggedWatched"), 0) or 0
            video_id_state = state.get("video_id")

            if not watched_field and not (flagged_watched > 0 and video_id_state):
                continue

            media_id = parse_media_id(raw_id)
            if not media_id:
                stats["skipped_unsupported_ids"] += 1
                continue

            episodes: set[tuple[int, int]] = set()

            if isinstance(watched_field, str) and watched_field.strip():
                meta = meta_fn(raw_id)
                videos = (meta or {}).get("videos") if isinstance(meta, dict) else None
                if not isinstance(videos, list) or not videos:
                    stats["skipped_missing_meta"] += 1
                    if verbose:
                        print(f"  [warn] No Cinemeta videos for {title} ({raw_id}); skipping bitfield")
                else:
                    sorted_videos = sort_series_videos(videos)
                    video_ids = [v.get("id", "") for v in sorted_videos]
                    vid_lookup = {v.get("id", ""): v for v in sorted_videos}
                    watched_ids = decode_watched_video_ids(watched_field, video_ids)

                    for wid in watched_ids:
                        vobj = vid_lookup.get(wid) or {}
                        season = _safe_int(vobj.get("season"))
                        episode = _safe_int(vobj.get("episode"))
                        if season is None or episode is None:
                            m = _EPISODE_ID_RE.match(wid)
                            if m:
                                season = int(m.group(2))
                                episode = int(m.group(3))
                        if season is not None and episode is not None:
                            if season >= 0 and episode >= 1:
                                episodes.add((season, episode))

            # Fallback if a single episode was flagged watched without a bitfield
            if not episodes and flagged_watched > 0 and isinstance(video_id_state, str):
                m = _EPISODE_ID_RE.match(video_id_state)
                if m:
                    s_num, e_num = int(m.group(2)), int(m.group(3))
                    if s_num >= 0 and e_num >= 1:
                        episodes.add((s_num, e_num))

            if episodes:
                key = media_id.key()
                if key in watched_shows:
                    watched_shows[key].episodes.update(episodes)
                else:
                    watched_shows[key] = WatchedShow(
                        media_id=media_id,
                        title=title,
                        episodes=episodes,
                    )

    return list(watched_movies.values()), list(watched_shows.values()), stats


def _fetch_likes_addon_items(auth_key: str, addon_kind: str) -> list[ReactionItem]:
    """Fetch all movies/shows from Stremio's official Liked or Loved addon."""
    key_url = (
        f"{LIKES_BASE}/getAddonKey?key={urllib.parse.quote(auth_key, safe='')}"
        f"&addon={urllib.parse.quote(addon_kind, safe='')}"
    )
    key_resp = _http_json(key_url)
    addon_key = (key_resp or {}).get("key") if isinstance(key_resp, dict) else None
    if not addon_key:
        raise StremioError(
            f"Could not obtain Stremio '{addon_kind}' addon key (check authKey)."
        )

    encoded_user = f"user%3D{urllib.parse.quote(addon_key, safe='')}"
    addon_base = f"{LIKES_BASE}/addons/{addon_kind}/movies-shows/{encoded_user}"
    manifest = _http_json(f"{addon_base}/manifest.json")
    catalogs = manifest.get("catalogs") if isinstance(manifest, dict) else []
    if not isinstance(catalogs, list):
        return []

    items: dict[tuple[str, str], ReactionItem] = {}

    for catalog in catalogs:
        cat_type = catalog.get("type")
        cat_id = catalog.get("id")
        if cat_type not in ("movie", "series") or not cat_id:
            continue

        media_type = "movie" if cat_type == "movie" else "show"
        supports_skip = any(
            isinstance(extra, dict) and extra.get("name") == "skip"
            for extra in (catalog.get("extra") or [])
        )

        skip = 0
        pages = 0
        seen_in_catalog: set[str] = set()
        while pages < MAX_CATALOG_PAGES:
            pages += 1
            if skip == 0:
                url = f"{addon_base}/catalog/{cat_type}/{urllib.parse.quote(cat_id, safe='')}.json"
            else:
                url = (
                    f"{addon_base}/catalog/{cat_type}/"
                    f"{urllib.parse.quote(cat_id, safe='')}/skip={skip}.json"
                )
            data = _http_json(url)
            metas = data.get("metas") if isinstance(data, dict) else None
            if not isinstance(metas, list) or not metas:
                break

            added_this_page = 0
            for meta in metas:
                if not isinstance(meta, dict):
                    continue
                raw_id = meta.get("id")
                if not raw_id or raw_id in seen_in_catalog:
                    continue
                seen_in_catalog.add(raw_id)
                added_this_page += 1
                media_id = parse_media_id(raw_id)
                if not media_id:
                    continue
                title = meta.get("name") or raw_id
                items[(media_type, media_id.key())] = ReactionItem(
                    media_type=media_type,
                    media_id=media_id,
                    title=title,
                )

            if not supports_skip or added_this_page == 0:
                break
            skip += len(metas)

    return list(items.values())


def fetch_liked_and_loved(
    auth_key: str,
) -> tuple[list[ReactionItem], list[ReactionItem]]:
    """Fetch both Stremio Liked and Loved items."""
    liked = _fetch_likes_addon_items(auth_key, "liked")
    loved = _fetch_likes_addon_items(auth_key, "loved")
    return liked, loved
