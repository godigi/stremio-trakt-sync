"""Diff and additive-only sync engine for Stremio -> Trakt."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import socket
import sys
import time
from typing import Any

from .config import (
    DEFAULT_LIKED_RATING,
    DEFAULT_LOVED_RATING,
    SyncLockedError,
    load_config,
    load_state,
    load_trakt_shows_cache,
    save_config,
    save_state,
    save_trakt_shows_cache,
    sync_lock,
)
from .launchd import notify_macos, trim_log_file
from .stremio import (
    LibraryWatchlistItem,
    ReactionItem,
    SeriesMetaCache,
    StremioError,
    WatchedMovie,
    WatchedShow,
    build_library_watchlist_item,
    build_watched_movie_library_item,
    build_watched_series_library_item,
    extract_library_watchlist,
    extract_watched_from_library,
    fetch_library,
    fetch_liked_and_loved,
    parse_media_id,
    put_library_items,
)
from .trakt import (
    TraktClient,
    TraktError,
    TraktWatchedMovie,
    TraktWatchedShow,
    TraktWatchlistItem,
)

NOT_FOUND_TTL_SECONDS = 30 * 86400
DEFAULT_NETWORK_WAIT_SECONDS = 30


def wait_for_network(
    timeout_seconds: int = DEFAULT_NETWORK_WAIT_SECONDS,
    hosts: tuple[str, ...] = ("api.strem.io", "api.trakt.tv"),
    poll_interval: float = 2.0,
) -> bool:
    """Wait briefly for network/DNS readiness (handles macOS launchd wake-from-sleep Wi-Fi lag)."""
    deadline = time.monotonic() + max(0, timeout_seconds)
    while True:
        all_reachable = True
        for host in hosts:
            try:
                with socket.create_connection((host, 443), timeout=3.0):
                    pass
            except OSError:
                all_reachable = False
                break
        if all_reachable:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll_interval, max(0.1, deadline - time.monotonic())))


@dataclass
class RatingChange:
    item: ReactionItem
    target_rating: int
    existing_rating: int | None
    payload: dict[str, Any]


@dataclass
class ShowWatchChange:
    show: WatchedShow
    new_episodes: list[tuple[int, int]]
    payload: dict[str, Any]


@dataclass
class StremioMovieChange:
    title: str
    stremio_id: str
    existed_in_library: bool
    library_item: dict[str, Any]


@dataclass
class StremioShowChange:
    title: str
    stremio_id: str
    existed_in_library: bool
    new_episodes: list[tuple[int, int]]
    library_item: dict[str, Any]


@dataclass
class StremioWatchlistChange:
    media_type: str  # "movie" or "show"
    title: str
    stremio_id: str
    library_item: dict[str, Any]


@dataclass
class SyncPlan:
    # Stremio -> Trakt
    movies_to_watch: list[tuple[WatchedMovie, dict[str, Any]]] = field(default_factory=list)
    shows_to_watch: list[ShowWatchChange] = field(default_factory=list)
    movies_to_rate: list[RatingChange] = field(default_factory=list)
    shows_to_rate: list[RatingChange] = field(default_factory=list)
    watchlist_movies_to_trakt: list[tuple[LibraryWatchlistItem, dict[str, Any]]] = field(default_factory=list)
    watchlist_shows_to_trakt: list[tuple[LibraryWatchlistItem, dict[str, Any]]] = field(default_factory=list)
    preserved_manual_ratings: list[tuple[ReactionItem, int, int]] = field(default_factory=list)
    skipped_not_found_count: int = 0
    # Trakt -> Stremio (watched history + optional watchlist, additive)
    stremio_movies_to_watch: list[StremioMovieChange] = field(default_factory=list)
    stremio_shows_to_watch: list[StremioShowChange] = field(default_factory=list)
    stremio_watchlist_to_pin: list[StremioWatchlistChange] = field(default_factory=list)

    @property
    def total_new_episodes(self) -> int:
        return sum(len(s.new_episodes) for s in self.shows_to_watch)

    @property
    def total_stremio_new_episodes(self) -> int:
        return sum(len(s.new_episodes) for s in self.stremio_shows_to_watch)

    @property
    def has_trakt_changes(self) -> bool:
        return bool(
            self.movies_to_watch
            or self.shows_to_watch
            or self.movies_to_rate
            or self.shows_to_rate
            or self.watchlist_movies_to_trakt
            or self.watchlist_shows_to_trakt
        )

    @property
    def has_stremio_changes(self) -> bool:
        return bool(
            self.stremio_movies_to_watch
            or self.stremio_shows_to_watch
            or self.stremio_watchlist_to_pin
        )

    @property
    def has_changes(self) -> bool:
        return self.has_trakt_changes or self.has_stremio_changes


def _state_rating_key(media_type: str, media_key: str) -> str:
    return f"{media_type}:{media_key}"


def compute_sync_plan(
    watched_movies: list[WatchedMovie],
    watched_shows: list[WatchedShow],
    liked_items: list[ReactionItem],
    loved_items: list[ReactionItem],
    trakt_watched_movies: set[str],
    trakt_watched_shows: dict[str, set[tuple[int, int]]],
    trakt_movie_ratings: dict[str, int],
    trakt_show_ratings: dict[str, int],
    previously_synced_ratings: dict[str, int] | None = None,
    liked_rating: int = DEFAULT_LIKED_RATING,
    loved_rating: int = DEFAULT_LOVED_RATING,
    force_ratings: bool = False,
    ignored_not_found: set[str] | None = None,
    skipped_show_keys: set[str] | None = None,
) -> SyncPlan:
    """Compute the additive Stremio -> Trakt sync plan."""
    prev_synced = previously_synced_ratings or {}
    ignored = ignored_not_found or set()
    skipped_shows = skipped_show_keys or set()
    plan = SyncPlan()

    # 1. Watched movies diff
    for movie in watched_movies:
        if movie.media_id.key() in trakt_watched_movies:
            continue
        if f"movie:{movie.media_id.key()}" in ignored:
            plan.skipped_not_found_count += 1
            continue
        payload: dict[str, Any] = {"ids": movie.media_id.to_trakt_ids()}
        if movie.watched_at:
            payload["watched_at"] = movie.watched_at
        plan.movies_to_watch.append((movie, payload))

    # 2. Watched episodes diff
    for show in watched_shows:
        show_key = show.media_id.key()
        if show_key in skipped_shows:
            continue
        if f"show:{show_key}" in ignored:
            plan.skipped_not_found_count += 1
            continue
        existing_eps = trakt_watched_shows.get(show_key, set())
        raw_missing = sorted(show.episodes - existing_eps)
        missing: list[tuple[int, int]] = []
        for s_num, e_num in raw_missing:
            if f"episode:{show_key}:{s_num}:{e_num}" in ignored:
                plan.skipped_not_found_count += 1
                continue
            missing.append((s_num, e_num))
        if not missing:
            continue
        by_season: dict[int, list[dict[str, int]]] = defaultdict(list)
        for season_num, ep_num in missing:
            by_season[season_num].append({"number": ep_num})
        seasons_payload = [
            {"number": s_num, "episodes": eps}
            for s_num, eps in sorted(by_season.items())
        ]
        payload = {
            "ids": show.media_id.to_trakt_ids(),
            "seasons": seasons_payload,
        }
        plan.shows_to_watch.append(
            ShowWatchChange(show=show, new_episodes=missing, payload=payload)
        )

    # 3. Liked / Loved ratings diff (Loved takes precedence over Liked)
    desired_ratings: dict[tuple[str, str], tuple[ReactionItem, int]] = {}
    for item in liked_items:
        desired_ratings[(item.media_type, item.media_id.key())] = (item, liked_rating)
    for item in loved_items:
        desired_ratings[(item.media_type, item.media_id.key())] = (item, loved_rating)

    for (media_type, media_key), (item, target) in sorted(
        desired_ratings.items(), key=lambda kv: (kv[0][0], kv[1][0].title.lower())
    ):
        if f"rating:{media_type}:{media_key}" in ignored:
            plan.skipped_not_found_count += 1
            continue
        existing_map = trakt_movie_ratings if media_type == "movie" else trakt_show_ratings
        existing = existing_map.get(media_key)
        if existing == target:
            continue

        state_key = _state_rating_key(media_type, media_key)
        should_update = (
            existing is None
            or force_ratings
            or prev_synced.get(state_key) == existing
            or (existing == liked_rating and target == loved_rating)
        )

        if not should_update and existing is not None:
            plan.preserved_manual_ratings.append((item, existing, target))
            continue

        payload = {"ids": item.media_id.to_trakt_ids(), "rating": target}
        change = RatingChange(
            item=item,
            target_rating=target,
            existing_rating=existing,
            payload=payload,
        )
        if media_type == "movie":
            plan.movies_to_rate.append(change)
        else:
            plan.shows_to_rate.append(change)

    return plan


def populate_trakt_to_stremio_plan(
    plan: SyncPlan,
    library_items: list[dict[str, Any]],
    stremio_watched_movies: list[WatchedMovie],
    stremio_watched_shows: list[WatchedShow],
    trakt_movies: list[TraktWatchedMovie],
    trakt_shows: list[TraktWatchedShow],
    meta_cache: SeriesMetaCache,
    now_iso: str | None = None,
) -> None:
    """Populate additive Trakt -> Stremio watched history changes on `plan`."""
    # Map existing Stremio libraryItem docs by (type, MediaId.key())
    existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in library_items:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        mid = parse_media_id(item.get("_id"))
        if itype in ("movie", "series") and mid is not None:
            existing_by_key[(itype, mid.key())] = item

    stremio_movie_keys = {m.media_id.key() for m in stremio_watched_movies}
    stremio_show_eps: dict[str, set[tuple[int, int]]] = {
        s.media_id.key(): set(s.episodes) for s in stremio_watched_shows
    }

    # 1. Trakt -> Stremio watched movies
    seen_movie_ids: set[str] = set()
    for tm in sorted(trakt_movies, key=lambda m: m.title.lower()):
        keys = tm.keys()
        if any(k in stremio_movie_keys for k in keys):
            continue
        stremio_id = tm.stremio_id()
        if not stremio_id or stremio_id in seen_movie_ids:
            continue
        seen_movie_ids.add(stremio_id)

        existing = None
        for k in keys:
            if ("movie", k) in existing_by_key:
                existing = existing_by_key[("movie", k)]
                break

        raw_id = existing["_id"] if existing is not None else stremio_id
        updated_doc = build_watched_movie_library_item(
            existing_item=existing,
            raw_id=raw_id,
            title=tm.title,
            watched_at=tm.last_watched_at,
            now_iso=now_iso,
        )
        plan.stremio_movies_to_watch.append(
            StremioMovieChange(
                title=tm.title,
                stremio_id=raw_id,
                existed_in_library=existing is not None,
                library_item=updated_doc,
            )
        )

    # 2. Trakt -> Stremio watched shows/episodes
    candidate_shows: list[tuple[TraktWatchedShow, dict[str, Any] | None, str]] = []
    seen_show_ids: set[str] = set()
    for ts in sorted(trakt_shows, key=lambda s: s.title.lower()):
        if ts.fetch_failed or not ts.episodes:
            continue
        keys = ts.keys()
        stremio_eps: set[tuple[int, int]] = set()
        for k in keys:
            if k in stremio_show_eps:
                stremio_eps |= stremio_show_eps[k]

        if not (ts.episodes - stremio_eps):
            continue

        # Cinemeta only resolves IMDb IDs (tt...) for series bitfields
        existing = None
        for k in keys:
            if ("series", k) in existing_by_key:
                existing = existing_by_key[("series", k)]
                break

        raw_id = existing["_id"] if existing is not None else ts.imdb_id
        if not raw_id or raw_id in seen_show_ids:
            continue
        seen_show_ids.add(raw_id)
        candidate_shows.append((ts, existing, raw_id))

    if candidate_shows:
        meta_cache.prefetch([raw_id for _, _, raw_id in candidate_shows])

    for ts, existing, raw_id in candidate_shows:
        meta = meta_cache.get(raw_id)
        videos = (meta or {}).get("videos") if isinstance(meta, dict) else None
        if not isinstance(videos, list) or not videos:
            continue
        updated_doc, newly_added = build_watched_series_library_item(
            existing_item=existing,
            raw_id=raw_id,
            title=ts.title,
            trakt_episodes=ts.episodes,
            videos=videos,
            last_watched_at=ts.last_watched_at,
            now_iso=now_iso,
        )
        if updated_doc is not None and newly_added:
            plan.stremio_shows_to_watch.append(
                StremioShowChange(
                    title=ts.title,
                    stremio_id=raw_id,
                    existed_in_library=existing is not None,
                    new_episodes=newly_added,
                    library_item=updated_doc,
                )
            )


def populate_watchlist_plan(
    plan: SyncPlan,
    library_items: list[dict[str, Any]],
    trakt_watchlist_movie_keys: set[str],
    trakt_watchlist_show_keys: set[str],
    trakt_watchlist_items: list[TraktWatchlistItem],
    trakt_watched_movies: set[str],
    trakt_watched_shows: dict[str, set[tuple[int, int]]],
    two_way: bool = True,
    ignored_not_found: set[str] | None = None,
    now_iso: str | None = None,
) -> None:
    """Populate additive watchlist sync (Stremio Library <-> Trakt Watchlist)."""
    ignored = ignored_not_found or set()
    stremio_library_items = extract_library_watchlist(library_items)

    # 1. Stremio Library -> Trakt Watchlist (skip already-watched items so Trakt won't auto-remove them)
    for item in sorted(stremio_library_items, key=lambda x: (x.media_type, x.title.lower())):
        key = item.media_id.key()
        if f"watchlist:{item.media_type}:{key}" in ignored:
            plan.skipped_not_found_count += 1
            continue
        if item.media_type == "movie":
            if key in trakt_watchlist_movie_keys or key in trakt_watched_movies:
                continue
            plan.watchlist_movies_to_trakt.append((item, {"ids": item.media_id.to_trakt_ids()}))
        else:
            if key in trakt_watchlist_show_keys or key in trakt_watched_shows:
                continue
            plan.watchlist_shows_to_trakt.append((item, {"ids": item.media_id.to_trakt_ids()}))

    if not two_way:
        return

    # 2. Trakt Watchlist -> Stremio Library (pin with removed=False, temp=False)
    pinned_keys = {(i.media_type, i.media_id.key()) for i in stremio_library_items}
    existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for doc in library_items:
        if not isinstance(doc, dict):
            continue
        itype = doc.get("type")
        mid = parse_media_id(doc.get("_id"))
        if itype in ("movie", "series") and mid is not None:
            mtype = "movie" if itype == "movie" else "show"
            existing_by_key[(mtype, mid.key())] = doc

    # If a watched-sync update already exists for an item, layer pinning on top of it
    planned_stremio_by_id: dict[str, dict[str, Any]] = {}
    for mc in plan.stremio_movies_to_watch:
        planned_stremio_by_id[mc.stremio_id] = mc.library_item
    for sc in plan.stremio_shows_to_watch:
        planned_stremio_by_id[sc.stremio_id] = sc.library_item

    seen_ids: set[tuple[str, str]] = set()
    for tw in sorted(trakt_watchlist_items, key=lambda x: (x.media_type, x.title.lower())):
        keys = tw.keys()
        if any((tw.media_type, k) in pinned_keys for k in keys):
            continue
        stremio_id = tw.stremio_id()
        if not stremio_id or (tw.media_type, stremio_id) in seen_ids:
            continue
        seen_ids.add((tw.media_type, stremio_id))

        existing = None
        for k in keys:
            if (tw.media_type, k) in existing_by_key:
                existing = existing_by_key[(tw.media_type, k)]
                break

        raw_id = existing["_id"] if existing is not None else stremio_id
        base_doc = planned_stremio_by_id.get(raw_id) or existing
        item_type = "movie" if tw.media_type == "movie" else "series"
        updated_doc = build_library_watchlist_item(
            existing_item=base_doc,
            raw_id=raw_id,
            item_type=item_type,
            title=tw.title,
            now_iso=now_iso,
        )
        plan.stremio_watchlist_to_pin.append(
            StremioWatchlistChange(
                media_type=tw.media_type,
                title=tw.title,
                stremio_id=raw_id,
                library_item=updated_doc,
            )
        )


def build_trakt_client(config: dict[str, Any]) -> TraktClient:
    trakt_cfg = config.get("trakt") or {}

    def _on_token_update(tokens: dict[str, Any]) -> None:
        fresh_cfg = load_config()
        fresh_cfg.setdefault("trakt", {}).update(tokens)
        save_config(fresh_cfg)

    return TraktClient(
        client_id=trakt_cfg["client_id"],
        client_secret=trakt_cfg.get("client_secret"),
        access_token=trakt_cfg.get("access_token"),
        refresh_token=trakt_cfg.get("refresh_token"),
        created_at=trakt_cfg.get("created_at"),
        expires_in=trakt_cfg.get("expires_in"),
        on_token_update=_on_token_update,
    )


def _active_not_found_keys(state: dict[str, Any], now_ts: int) -> set[str]:
    nf = state.get("not_found") or {}
    return {k for k, exp in nf.items() if isinstance(exp, (int, float)) and exp > now_ts}


def _is_auth_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "authkey",
            "refresh_token",
            "refresh trakt token",
            "401",
            "invalid_grant",
            "not authenticated",
            "not configured",
        )
    )


def _record_failure(exc: Exception) -> None:
    try:
        state = load_state()
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["consecutive_failures"] = failures
        state["last_error"] = str(exc)[:400]
        state["last_error_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        save_state(state)

        # Notify on macOS for auth errors or repeated background failures (not when running interactively)
        if not sys.stdout.isatty() and (_is_auth_error(exc) or failures >= 3):
            if _is_auth_error(exc):
                notify_macos(
                    "Stremio-Trakt Sync: Auth Needed",
                    "Authentication expired. Run `stremio-trakt-sync setup` in Terminal.",
                )
            else:
                notify_macos(
                    f"Stremio-Trakt Sync Failed ({failures}x)",
                    str(exc),
                )
    except Exception:
        pass


def check_empty_anomaly(
    last_counts: dict[str, Any] | None,
    stremio_movies: int,
    stremio_shows: int,
    trakt_movies: int,
    trakt_shows: int,
    allow_empty: bool = False,
) -> None:
    """Abort if a previously populated account suddenly returns 0 watched items (API breakage guard)."""
    if allow_empty or not isinstance(last_counts, dict):
        return
    prev_stremio = int(last_counts.get("stremio_movies") or 0) + int(last_counts.get("stremio_shows") or 0)
    prev_trakt = int(last_counts.get("trakt_movies") or 0) + int(last_counts.get("trakt_shows") or 0)

    if prev_stremio >= 5 and (stremio_movies + stremio_shows) == 0:
        raise RuntimeError(
            f"Safety stop: Stremio returned 0 watched items (previously had "
            f"{last_counts.get('stremio_movies', 0)} movies, {last_counts.get('stremio_shows', 0)} shows). "
            "Possible API outage or schema change; pass --allow-empty if intentional."
        )
    if prev_trakt >= 5 and (trakt_movies + trakt_shows) == 0:
        raise RuntimeError(
            f"Safety stop: Trakt returned 0 watched items (previously had "
            f"{last_counts.get('trakt_movies', 0)} movies, {last_counts.get('trakt_shows', 0)} shows). "
            "Possible API outage or schema change; pass --allow-empty if intentional."
        )


def run_sync(
    dry_run: bool = False,
    force_ratings: bool = False,
    two_way: bool = True,
    use_cache: bool = True,
    retry_not_found: bool = False,
    allow_empty: bool = False,
    sync_watchlist: bool | None = None,
    wait_network: bool | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    trim_log_file()
    should_wait_network = (not sys.stdout.isatty()) if wait_network is None else wait_network
    if should_wait_network:
        if not wait_for_network(DEFAULT_NETWORK_WAIT_SECONDS):
            exc = RuntimeError(
                f"Network unavailable after waiting {DEFAULT_NETWORK_WAIT_SECONDS}s; skipping sync."
            )
            if not dry_run:
                _record_failure(exc)
            raise exc
    with sync_lock():
        try:
            return _run_sync_locked(
                dry_run=dry_run,
                force_ratings=force_ratings,
                two_way=two_way,
                use_cache=use_cache,
                retry_not_found=retry_not_found,
                allow_empty=allow_empty,
                sync_watchlist=sync_watchlist,
                verbose=verbose,
            )
        except Exception as exc:
            if not dry_run and not isinstance(exc, SyncLockedError):
                _record_failure(exc)
            raise


def _run_sync_locked(
    dry_run: bool = False,
    force_ratings: bool = False,
    two_way: bool = True,
    use_cache: bool = True,
    retry_not_found: bool = False,
    allow_empty: bool = False,
    sync_watchlist: bool | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    config = load_config()
    stremio_cfg = config.get("stremio") or {}
    trakt_cfg = config.get("trakt") or {}
    prefs = config.get("preferences") or {}

    auth_key = stremio_cfg.get("auth_key")
    if not auth_key:
        raise RuntimeError("Stremio is not configured. Run `stremio-trakt-sync setup` first.")
    if not trakt_cfg.get("client_id") or not trakt_cfg.get("access_token"):
        raise RuntimeError("Trakt is not configured. Run `stremio-trakt-sync setup` first.")

    liked_rating = int(prefs.get("liked_rating", DEFAULT_LIKED_RATING))
    loved_rating = int(prefs.get("loved_rating", DEFAULT_LOVED_RATING))
    watchlist_enabled = (
        bool(sync_watchlist)
        if sync_watchlist is not None
        else bool(prefs.get("sync_watchlist", False))
    )

    wl_suffix = " + watchlist" if watchlist_enabled else ""
    direction_label = (
        f"Stremio <-> Trakt (2-way watched + ratings{wl_suffix})"
        if two_way
        else f"Stremio -> Trakt (watched + ratings{wl_suffix})"
    )
    print(
        f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Starting {direction_label} sync"
        f"{' (DRY RUN)' if dry_run else ''}..."
    )

    meta_cache = SeriesMetaCache()

    print("  Fetching Stremio library watch history...")
    library_items = fetch_library(auth_key)
    watched_movies, watched_shows, lib_stats = extract_watched_from_library(
        library_items, series_meta_fetcher=meta_cache, verbose=verbose
    )
    total_stremio_eps = sum(len(s.episodes) for s in watched_shows)
    print(
        f"  Stremio watched: {len(watched_movies)} movies, "
        f"{total_stremio_eps} episodes across {len(watched_shows)} shows"
    )

    print("  Fetching Stremio Liked & Loved catalogs...")
    liked_items: list[ReactionItem] = []
    loved_items: list[ReactionItem] = []
    likes_available = True
    try:
        liked_items, loved_items = fetch_liked_and_loved(auth_key)
        print(f"  Stremio reactions: {len(liked_items)} liked, {len(loved_items)} loved")
    except StremioError as exc:
        likes_available = False
        print(f"  [warn] Stremio likes.stremio.com unavailable ({exc}); continuing with watch history only.")

    print("  Fetching current Trakt history & ratings...")
    trakt = build_trakt_client(config)
    trakt_watched_movies, trakt_movies_list = trakt.get_watched_movies_detailed()
    shows_cache = load_trakt_shows_cache()
    target_keys = None if two_way else {s.media_id.key() for s in watched_shows}
    trakt_watched_shows, trakt_shows_list, updated_cache = trakt.get_watched_shows_detailed(
        target_show_keys=target_keys,
        shows_cache=shows_cache,
        use_cache=use_cache,
    )
    if updated_cache != shows_cache:
        save_trakt_shows_cache(updated_cache)
    trakt_movie_ratings, trakt_show_ratings = trakt.get_ratings() if likes_available else ({}, {})
    total_trakt_eps = sum(len(s.episodes) for s in trakt_shows_list)
    print(
        f"  Trakt watched:   {len(trakt_movies_list)} movies, "
        f"{total_trakt_eps} episodes across {len(trakt_shows_list)} shows"
    )

    failed_trakt_shows = [s for s in trakt_shows_list if s.fetch_failed]
    failed_show_keys: set[str] = set()
    if failed_trakt_shows:
        for s in failed_trakt_shows:
            failed_show_keys.update(s.keys())
        print(
            f"  [warn] Skipped {len(failed_trakt_shows)} show(s) whose Trakt progress failed to load; "
            "will retry on next sync."
        )

    state = load_state()
    check_empty_anomaly(
        last_counts=state.get("last_counts"),
        stremio_movies=len(watched_movies),
        stremio_shows=len(watched_shows),
        trakt_movies=len(trakt_movies_list),
        trakt_shows=len(trakt_shows_list),
        allow_empty=allow_empty,
    )

    now_ts = int(time.time())
    ignored_not_found = set() if retry_not_found else _active_not_found_keys(state, now_ts)

    plan = compute_sync_plan(
        watched_movies=watched_movies,
        watched_shows=watched_shows,
        liked_items=liked_items,
        loved_items=loved_items,
        trakt_watched_movies=trakt_watched_movies,
        trakt_watched_shows=trakt_watched_shows,
        trakt_movie_ratings=trakt_movie_ratings,
        trakt_show_ratings=trakt_show_ratings,
        previously_synced_ratings=state.get("synced_ratings") or {},
        liked_rating=liked_rating,
        loved_rating=loved_rating,
        force_ratings=force_ratings,
        ignored_not_found=ignored_not_found,
        skipped_show_keys=failed_show_keys,
    )

    if two_way:
        print("  Comparing Trakt history against Stremio library...")
        populate_trakt_to_stremio_plan(
            plan=plan,
            library_items=library_items,
            stremio_watched_movies=watched_movies,
            stremio_watched_shows=watched_shows,
            trakt_movies=trakt_movies_list,
            trakt_shows=trakt_shows_list,
            meta_cache=meta_cache,
        )

    if watchlist_enabled:
        print("  Fetching Trakt watchlist...")
        wl_movie_keys, wl_show_keys, wl_items = trakt.get_watchlist()
        populate_watchlist_plan(
            plan=plan,
            library_items=library_items,
            trakt_watchlist_movie_keys=wl_movie_keys,
            trakt_watchlist_show_keys=wl_show_keys,
            trakt_watchlist_items=wl_items,
            trakt_watched_movies=trakt_watched_movies,
            trakt_watched_shows=trakt_watched_shows,
            two_way=two_way,
            ignored_not_found=ignored_not_found,
        )

    print("\nSync plan (Stremio -> Trakt):")
    print(f"  + Movies to mark watched:   {len(plan.movies_to_watch)}")
    print(
        f"  + Episodes to mark watched: {plan.total_new_episodes} "
        f"(across {len(plan.shows_to_watch)} shows)"
    )
    print(f"  + Movie ratings to set:     {len(plan.movies_to_rate)}")
    print(f"  + Show ratings to set:      {len(plan.shows_to_rate)}")
    if watchlist_enabled:
        print(
            f"  + Watchlist items to add:   "
            f"{len(plan.watchlist_movies_to_trakt)} movies, {len(plan.watchlist_shows_to_trakt)} shows"
        )
    if plan.preserved_manual_ratings:
        print(
            f"  ~ Manual Trakt ratings preserved (not overwritten): "
            f"{len(plan.preserved_manual_ratings)}"
        )
    if plan.skipped_not_found_count:
        print(
            f"  ~ Recently not-found on Trakt (skipped for 30d): "
            f"{plan.skipped_not_found_count}"
        )

    if two_way:
        wl_label = "watched + watchlist" if watchlist_enabled else "watched only"
        print(f"\nSync plan (Trakt -> Stremio, {wl_label}):")
        print(f"  + Movies to mark watched:   {len(plan.stremio_movies_to_watch)}")
        print(
            f"  + Episodes to mark watched: {plan.total_stremio_new_episodes} "
            f"(across {len(plan.stremio_shows_to_watch)} shows)"
        )
        if watchlist_enabled:
            print(f"  + Watchlist items to pin:   {len(plan.stremio_watchlist_to_pin)}")

    if verbose or dry_run:
        if plan.movies_to_watch:
            print("\n  [Stremio -> Trakt] Movies to mark watched:")
            for movie, _ in plan.movies_to_watch[:50]:
                print(f"    - {movie.title} ({movie.media_id.key()})")
            if len(plan.movies_to_watch) > 50:
                print(f"    ... and {len(plan.movies_to_watch) - 50} more")

        if plan.shows_to_watch:
            print("\n  [Stremio -> Trakt] Episodes to mark watched:")
            for change in plan.shows_to_watch[:30]:
                ep_preview = ", ".join(
                    f"S{s:02d}E{e:02d}" for s, e in change.new_episodes[:8]
                )
                suffix = (
                    f" ... (+{len(change.new_episodes) - 8} more)"
                    if len(change.new_episodes) > 8
                    else ""
                )
                print(
                    f"    - {change.show.title} ({len(change.new_episodes)} eps): "
                    f"{ep_preview}{suffix}"
                )
            if len(plan.shows_to_watch) > 30:
                print(f"    ... and {len(plan.shows_to_watch) - 30} more shows")

        if plan.movies_to_rate or plan.shows_to_rate:
            print("\n  [Stremio -> Trakt] Ratings to set on Trakt:")
            for change in (plan.movies_to_rate + plan.shows_to_rate)[:50]:
                label = "Loved" if change.target_rating == loved_rating else "Liked"
                prev = f" (was {change.existing_rating}/10)" if change.existing_rating else ""
                print(
                    f"    - [{change.item.media_type}] {change.item.title}: "
                    f"{change.target_rating}/10 ({label}){prev}"
                )
            total_r = len(plan.movies_to_rate) + len(plan.shows_to_rate)
            if total_r > 50:
                print(f"    ... and {total_r - 50} more")

        if plan.preserved_manual_ratings:
            print("\n  [Stremio -> Trakt] Preserved manual Trakt ratings:")
            for item, existing, target in plan.preserved_manual_ratings[:20]:
                print(
                    f"    - [{item.media_type}] {item.title}: keeping Trakt {existing}/10 "
                    f"(Stremio wants {target}/10; use --force-ratings to overwrite)"
                )

        if plan.stremio_movies_to_watch:
            print("\n  [Trakt -> Stremio] Movies to mark watched:")
            for change in plan.stremio_movies_to_watch[:40]:
                print(f"    - {change.title} ({change.stremio_id})")
            if len(plan.stremio_movies_to_watch) > 40:
                print(f"    ... and {len(plan.stremio_movies_to_watch) - 40} more")

        if plan.stremio_shows_to_watch:
            print("\n  [Trakt -> Stremio] Episodes to mark watched:")
            for change in plan.stremio_shows_to_watch[:30]:
                ep_preview = ", ".join(
                    f"S{s:02d}E{e:02d}" for s, e in change.new_episodes[:8]
                )
                suffix = (
                    f" ... (+{len(change.new_episodes) - 8} more)"
                    if len(change.new_episodes) > 8
                    else ""
                )
                print(
                    f"    - {change.title} ({len(change.new_episodes)} eps): "
                    f"{ep_preview}{suffix}"
                )
            if len(plan.stremio_shows_to_watch) > 30:
                print(f"    ... and {len(plan.stremio_shows_to_watch) - 30} more shows")

        if plan.watchlist_movies_to_trakt or plan.watchlist_shows_to_trakt:
            print("\n  [Stremio -> Trakt] Watchlist items to add:")
            wl_all = plan.watchlist_movies_to_trakt + plan.watchlist_shows_to_trakt
            for item, _ in wl_all[:40]:
                print(f"    - [{item.media_type}] {item.title} ({item.media_id.key()})")
            if len(wl_all) > 40:
                print(f"    ... and {len(wl_all) - 40} more")

        if plan.stremio_watchlist_to_pin:
            print("\n  [Trakt -> Stremio] Watchlist items to pin in Library:")
            for change in plan.stremio_watchlist_to_pin[:40]:
                print(f"    - [{change.media_type}] {change.title} ({change.stremio_id})")
            if len(plan.stremio_watchlist_to_pin) > 40:
                print(f"    ... and {len(plan.stremio_watchlist_to_pin) - 40} more")

    result_summary: dict[str, Any] = {
        "dry_run": dry_run,
        "two_way": two_way,
        "watchlist_enabled": watchlist_enabled,
        "lib_stats": lib_stats,
        "planned_movies_watched": len(plan.movies_to_watch),
        "planned_episodes_watched": plan.total_new_episodes,
        "planned_movie_ratings": len(plan.movies_to_rate),
        "planned_show_ratings": len(plan.shows_to_rate),
        "planned_watchlist_to_trakt": len(plan.watchlist_movies_to_trakt) + len(plan.watchlist_shows_to_trakt),
        "preserved_manual_ratings": len(plan.preserved_manual_ratings),
        "skipped_not_found_count": plan.skipped_not_found_count,
        "planned_stremio_movies_watched": len(plan.stremio_movies_to_watch),
        "planned_stremio_episodes_watched": plan.total_stremio_new_episodes,
        "planned_stremio_watchlist_pins": len(plan.stremio_watchlist_to_pin),
    }

    if dry_run:
        print("\nDry run complete — no changes were written to Trakt or Stremio.")
        return result_summary

    # Prune expired not_found entries
    nf_state = {
        k: exp
        for k, exp in (state.get("not_found") or {}).items()
        if isinstance(exp, (int, float)) and exp > now_ts
    }

    if not plan.has_changes:
        print("\nEverything is already up to date on both Stremio and Trakt!")
    else:
        if plan.movies_to_watch or plan.shows_to_watch:
            print("\n  Pushing watch history to Trakt...")
            hist_res = trakt.add_to_history(
                movies=[p for _, p in plan.movies_to_watch],
                shows=[s.payload for s in plan.shows_to_watch],
            )
            result_summary["history_result"] = hist_res
            print(
                f"  Trakt history updated: +{hist_res['added_movies']} movies, "
                f"+{hist_res['added_episodes']} episodes"
            )
            new_nf_keys = hist_res.get("not_found_keys") or []
            if new_nf_keys:
                expiry = now_ts + NOT_FOUND_TTL_SECONDS
                for nf_key in new_nf_keys:
                    nf_state[nf_key] = expiry
                print(
                    f"  [note] {len(new_nf_keys)} item(s) not recognized by Trakt "
                    f"(will skip retrying for 30 days; use --retry-not-found to force)"
                )

        if plan.movies_to_rate or plan.shows_to_rate:
            print("  Pushing Liked/Loved ratings to Trakt...")
            rate_res = trakt.add_ratings(
                movies=[c.payload for c in plan.movies_to_rate],
                shows=[c.payload for c in plan.shows_to_rate],
            )
            result_summary["ratings_result"] = rate_res
            print(
                f"  Trakt ratings updated: +{rate_res['added_movies']} movies, "
                f"+{rate_res['added_shows']} shows"
            )
            rating_nf = rate_res.get("not_found_keys") or []
            if rating_nf:
                expiry = now_ts + NOT_FOUND_TTL_SECONDS
                for nf_key in rating_nf:
                    nf_state[nf_key] = expiry
            rating_nf_set = set(rating_nf)
            synced_ratings = state.setdefault("synced_ratings", {})
            for change in plan.movies_to_rate + plan.shows_to_rate:
                key = _state_rating_key(change.item.media_type, change.item.media_id.key())
                if f"rating:{key}" not in rating_nf_set:
                    synced_ratings[key] = change.target_rating

        if plan.watchlist_movies_to_trakt or plan.watchlist_shows_to_trakt:
            print("  Pushing Stremio Library items to Trakt watchlist...")
            wl_res = trakt.add_to_watchlist(
                movies=[p for _, p in plan.watchlist_movies_to_trakt],
                shows=[p for _, p in plan.watchlist_shows_to_trakt],
            )
            result_summary["watchlist_result"] = wl_res
            print(
                f"  Trakt watchlist updated: +{wl_res['added_movies']} movies, "
                f"+{wl_res['added_shows']} shows"
            )
            wl_nf = wl_res.get("not_found_keys") or []
            if wl_nf:
                expiry = now_ts + NOT_FOUND_TTL_SECONDS
                for nf_key in wl_nf:
                    nf_state[nf_key] = expiry

        if two_way and plan.has_stremio_changes:
            print("  Pushing updates to Stremio...")
            # Deduplicate by _id so watchlist pin updates layer cleanly on top of watched updates
            merged_by_id: dict[str, dict[str, Any]] = {}
            for mc in plan.stremio_movies_to_watch:
                merged_by_id[mc.stremio_id] = mc.library_item
            for sc in plan.stremio_shows_to_watch:
                merged_by_id[sc.stremio_id] = sc.library_item
            for wc in plan.stremio_watchlist_to_pin:
                merged_by_id[wc.stremio_id] = wc.library_item
            written = put_library_items(auth_key, list(merged_by_id.values()))
            result_summary["stremio_written_items"] = written
            wl_msg = (
                f", +{len(plan.stremio_watchlist_to_pin)} watchlist pins"
                if plan.stremio_watchlist_to_pin
                else ""
            )
            print(
                f"  Stremio library updated: +{len(plan.stremio_movies_to_watch)} movies, "
                f"+{plan.total_stremio_new_episodes} episodes across "
                f"{len(plan.stremio_shows_to_watch)} shows{wl_msg}"
            )

    state["not_found"] = nf_state
    state["last_counts"] = {
        "stremio_movies": len(watched_movies),
        "stremio_shows": len(watched_shows),
        "trakt_movies": len(trakt_movies_list),
        "trakt_shows": len(trakt_shows_list),
    }
    state["consecutive_failures"] = 0
    state.pop("last_error", None)
    state.pop("last_error_utc", None)
    state["last_sync_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_state(state)
    print("\nSync complete.")
    return result_summary
