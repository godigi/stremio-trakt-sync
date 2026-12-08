"""Trakt API v2 client with Device OAuth and automatic token refresh."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from . import __version__

TRAKT_API_BASE = "https://api.trakt.tv"
TRAKT_AUTH_BASE = "https://auth.trakt.tv"
TRAKT_API_VERSION = "2"
TRAKT_REDIRECT_URI = "urn:ietf:wg:oauth:2.0:oob"
USER_AGENT = f"stremio-trakt-sync/{__version__}"
SHOW_CACHE_TTL_SECONDS = 30 * 86400
MAX_PAGINATED_PAGES = 500


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


class TraktError(RuntimeError):
    """Raised when a Trakt API call fails."""


@dataclass
class TraktWatchedMovie:
    imdb_id: str | None
    tmdb_id: int | None
    title: str
    last_watched_at: str | None = None

    def keys(self) -> list[str]:
        out: list[str] = []
        if self.imdb_id:
            out.append(f"imdb:{self.imdb_id}")
        if self.tmdb_id:
            out.append(f"tmdb:{self.tmdb_id}")
        return out

    def stremio_id(self) -> str | None:
        if self.imdb_id:
            return self.imdb_id
        if self.tmdb_id:
            return f"tmdb:{self.tmdb_id}"
        return None


@dataclass
class TraktWatchedShow:
    imdb_id: str | None
    tmdb_id: int | None
    trakt_id: int | None
    title: str
    last_watched_at: str | None = None
    last_updated_at: str | None = None
    episodes: set[tuple[int, int]] = field(default_factory=set)
    fetch_failed: bool = False

    def keys(self) -> list[str]:
        out: list[str] = []
        if self.imdb_id:
            out.append(f"imdb:{self.imdb_id}")
        if self.tmdb_id:
            out.append(f"tmdb:{self.tmdb_id}")
        return out

    def stremio_id(self) -> str | None:
        if self.imdb_id:
            return self.imdb_id
        if self.tmdb_id:
            return f"tmdb:{self.tmdb_id}"
        return None


@dataclass
class TraktWatchlistItem:
    media_type: str  # "movie" or "show"
    imdb_id: str | None
    tmdb_id: int | None
    title: str

    def keys(self) -> list[str]:
        out: list[str] = []
        if self.imdb_id:
            out.append(f"imdb:{self.imdb_id}")
        if self.tmdb_id is not None:
            out.append(f"tmdb:{self.tmdb_id}")
        return out

    def stremio_id(self) -> str | None:
        if self.imdb_id:
            return self.imdb_id
        if self.tmdb_id is not None:
            return f"tmdb:{self.tmdb_id}"
        return None


class TraktClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
        created_at: int | None = None,
        expires_in: int | None = None,
        on_token_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret or None
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.created_at = created_at or 0
        self.expires_in = expires_in or 0
        self.on_token_update = on_token_update
        self._token_lock = threading.Lock()

    def _headers(self, authenticated: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "trakt-api-version": TRAKT_API_VERSION,
            "trakt-api-key": self.client_id,
        }
        if authenticated and self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _raw_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        authenticated: bool = True,
        max_retries: int = 4,
        base_url: str = TRAKT_API_BASE,
    ) -> tuple[int, Any, dict[str, str]]:
        url = f"{base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None

        for attempt in range(max_retries + 1):
            req = urllib.request.Request(
                url,
                data=data,
                headers=self._headers(authenticated=authenticated),
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    if not raw.strip():
                        return resp.status, None, hdrs
                    try:
                        return resp.status, json.loads(raw), hdrs
                    except json.JSONDecodeError as exc:
                        if attempt < max_retries:
                            time.sleep(2 ** attempt)
                            continue
                        snippet = raw.strip().replace("\n", " ")[:160]
                        raise TraktError(
                            f"Non-JSON response from Trakt {path}: {snippet!r}"
                        ) from exc
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in exc.headers.items()}
                if exc.code == 429 and attempt < max_retries:
                    retry_after = exc.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else (2 ** attempt)
                    time.sleep(min(delay, 30.0))
                    continue
                if exc.code >= 500 and attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                try:
                    parsed = json.loads(raw) if raw.strip() else raw
                except json.JSONDecodeError:
                    parsed = raw
                return exc.code, parsed, hdrs
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                    continue
                reason = getattr(exc, "reason", str(exc))
                raise TraktError(f"Network error calling Trakt {path}: {reason}") from exc

        raise TraktError(f"Exceeded retries calling Trakt {path}")

    def request_device_code(self) -> dict[str, Any]:
        status, body, _ = self._raw_request(
            "POST",
            "/oauth/device/code",
            payload={"client_id": self.client_id},
            authenticated=False,
            base_url=TRAKT_AUTH_BASE,
        )
        if status != 200 or not isinstance(body, dict):
            raise TraktError(f"Failed to request Trakt device code (HTTP {status}): {body}")
        return body

    def poll_device_token(self, device_code: str, interval: int, expires_in: int) -> dict[str, Any]:
        deadline = time.time() + expires_in
        poll_interval = max(1, interval)
        token_payload: dict[str, Any] = {
            "code": device_code,
            "client_id": self.client_id,
        }
        if self.client_secret:
            token_payload["client_secret"] = self.client_secret

        while time.time() < deadline:
            time.sleep(poll_interval)
            status, body, _ = self._raw_request(
                "POST",
                "/oauth/device/token",
                payload=token_payload,
                authenticated=False,
                max_retries=0,
                base_url=TRAKT_AUTH_BASE,
            )
            if status == 200 and isinstance(body, dict) and body.get("access_token"):
                self._apply_token_response(body)
                return body
            if status == 400:
                # Pending authorization
                continue
            if status == 429:
                poll_interval += 2
                continue
            if status == 404:
                raise TraktError("Invalid device code.")
            if status == 409:
                raise TraktError("Device code was already used.")
            if status == 410:
                raise TraktError("Device code expired before authorization.")
            if status == 418:
                raise TraktError("Authorization was denied on Trakt.")
            raise TraktError(f"Unexpected Trakt token poll response (HTTP {status}): {body}")
        raise TraktError("Timed out waiting for Trakt authorization.")

    def _apply_token_response(self, body: dict[str, Any]) -> None:
        self.access_token = body["access_token"]
        self.refresh_token = body.get("refresh_token") or self.refresh_token
        self.created_at = int(body.get("created_at") or time.time())
        self.expires_in = int(body.get("expires_in") or 86400)
        if self.on_token_update:
            self.on_token_update(
                {
                    "access_token": self.access_token,
                    "refresh_token": self.refresh_token,
                    "created_at": self.created_at,
                    "expires_in": self.expires_in,
                }
            )

    def refresh_access_token(self) -> dict[str, Any]:
        if not self.refresh_token:
            raise TraktError("No Trakt refresh_token stored; please re-run setup.")
        payload: dict[str, Any] = {
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "redirect_uri": TRAKT_REDIRECT_URI,
            "grant_type": "refresh_token",
        }
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        status, body, _ = self._raw_request(
            "POST",
            "/oauth/token",
            payload=payload,
            authenticated=False,
            base_url=TRAKT_AUTH_BASE,
        )
        if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
            raise TraktError(
                f"Failed to refresh Trakt token (HTTP {status}): {body}. "
                "Please re-run `stremio-trakt-sync setup`."
            )
        self._apply_token_response(body)
        return body

    def ensure_valid_token(self) -> None:
        with self._token_lock:
            if not self.access_token:
                raise TraktError("Trakt is not authenticated; run `stremio-trakt-sync setup`.")
            # Refresh 5 minutes before expiry (Trakt access tokens rotate on refresh)
            if self.expires_in and time.time() >= (self.created_at + self.expires_in - 300):
                self.refresh_access_token()

    def _refresh_if_still_stale(self, stale_access_token: str | None) -> None:
        """Thread-safe refresh after a 401: skips refresh if another thread already rotated it."""
        with self._token_lock:
            if self.access_token == stale_access_token and self.refresh_token:
                self.refresh_access_token()

    def request_with_headers(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, str]]:
        self.ensure_valid_token()
        used_token = self.access_token
        status, body, hdrs = self._raw_request(method, path, payload=payload, authenticated=True)
        if status == 401 and self.refresh_token:
            self._refresh_if_still_stale(used_token)
            status, body, hdrs = self._raw_request(method, path, payload=payload, authenticated=True)
        if status not in (200, 201, 204):
            raise TraktError(f"Trakt API {method} {path} failed (HTTP {status}): {body}")
        return body, hdrs

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        body, _ = self.request_with_headers(method, path, payload=payload)
        return body

    def request_paginated(self, path: str, limit: int = 100) -> list[Any]:
        """Fetch all pages of a paginated Trakt GET endpoint with schema & loop guards."""
        results: list[Any] = []
        page = 1
        sep = "&" if "?" in path else "?"
        while page <= MAX_PAGINATED_PAGES:
            body, hdrs = self.request_with_headers("GET", f"{path}{sep}page={page}&limit={limit}")
            if not isinstance(body, list):
                raise TraktError(
                    f"Unexpected Trakt response format for {path} (expected list, got {type(body).__name__})."
                )
            if not body:
                break
            results.extend(body)
            page_count_str = hdrs.get("x-pagination-page-count")
            if page_count_str and page_count_str.isdigit():
                if page >= int(page_count_str):
                    break
            elif len(body) < limit:
                break
            page += 1
        return results

    def get_user_settings(self) -> dict[str, Any]:
        return self.request("GET", "/users/settings") or {}

    def get_watched_movies_detailed(self) -> tuple[set[str], list[TraktWatchedMovie]]:
        """Return (watched_key_set, list[TraktWatchedMovie]) from Trakt."""
        items = self.request_paginated("/sync/watched/movies")
        keys: set[str] = set()
        detailed: list[TraktWatchedMovie] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            movie = entry.get("movie") or {}
            if not isinstance(movie, dict):
                continue
            ids = movie.get("ids") or {}
            if not isinstance(ids, dict):
                continue
            imdb_id = ids.get("imdb") if isinstance(ids.get("imdb"), str) and ids.get("imdb") else None
            tmdb_id = _safe_int(ids.get("tmdb"))
            if imdb_id:
                keys.add(f"imdb:{imdb_id}")
            if tmdb_id is not None:
                keys.add(f"tmdb:{tmdb_id}")
            if imdb_id or tmdb_id is not None:
                detailed.append(
                    TraktWatchedMovie(
                        imdb_id=imdb_id,
                        tmdb_id=tmdb_id,
                        title=movie.get("title") or imdb_id or f"tmdb:{tmdb_id}",
                        last_watched_at=entry.get("last_watched_at"),
                    )
                )
        return keys, detailed

    def get_watched_movies(self) -> set[str]:
        """Return a set of MediaId keys ('imdb:tt...', 'tmdb:123') already watched on Trakt."""
        keys, _ = self.get_watched_movies_detailed()
        return keys

    def _fetch_show_progress_episodes(self, lookup_id: Any) -> set[tuple[int, int]] | None:
        """Fetch completed (season, episode) pairs for a show, or None on API failure."""
        try:
            prog = self.request("GET", f"/shows/{lookup_id}/progress/watched?specials=true")
        except TraktError:
            return None
        if not isinstance(prog, dict):
            return None
        seasons = prog.get("seasons")
        if seasons is None:
            return set()
        if not isinstance(seasons, list):
            return None
        eps: set[tuple[int, int]] = set()
        for season in seasons:
            if not isinstance(season, dict):
                continue
            s_num = _safe_int(season.get("number"))
            if s_num is None:
                continue
            for ep in season.get("episodes") or []:
                if not isinstance(ep, dict):
                    continue
                e_num = _safe_int(ep.get("number"))
                if e_num is not None and ep.get("completed", True):
                    eps.add((s_num, e_num))
        return eps

    def get_watched_shows_detailed(
        self,
        target_show_keys: set[str] | None = None,
        shows_cache: dict[str, Any] | None = None,
        max_workers: int = 4,
        use_cache: bool = True,
        cache_ttl_seconds: int = SHOW_CACHE_TTL_SECONDS,
    ) -> tuple[dict[str, set[tuple[int, int]]], list[TraktWatchedShow], dict[str, Any]]:
        """Fetch watched shows & episodes from Trakt, using last_updated_at + TTL caching.

        Returns (watched_by_key, list[TraktWatchedShow], updated_cache).
        Shows whose progress request fails are marked `fetch_failed=True` and NOT cached as empty.
        """
        items = self.request_paginated("/sync/watched/shows")
        cache = dict(shows_cache or {}) if use_cache else {}
        updated_cache = dict(shows_cache or {})
        now_ts = int(time.time())

        pending_fetches: list[tuple[TraktWatchedShow, str, Any]] = []
        all_shows: list[TraktWatchedShow] = []

        for entry in items:
            if not isinstance(entry, dict):
                continue
            show = entry.get("show") or {}
            if not isinstance(show, dict):
                continue
            ids = show.get("ids") or {}
            if not isinstance(ids, dict):
                continue
            imdb_id = ids.get("imdb") if isinstance(ids.get("imdb"), str) and ids.get("imdb") else None
            tmdb_id = _safe_int(ids.get("tmdb"))
            trakt_id = _safe_int(ids.get("trakt"))

            tw_show = TraktWatchedShow(
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                trakt_id=trakt_id,
                title=show.get("title") or imdb_id or str(trakt_id or "Unknown"),
                last_watched_at=entry.get("last_watched_at"),
                last_updated_at=entry.get("last_updated_at") or entry.get("last_watched_at"),
            )
            keys = tw_show.keys()
            if not keys:
                continue
            if target_show_keys is not None and not any(k in target_show_keys for k in keys):
                continue

            all_shows.append(tw_show)

            # Inline seasons if provided by Trakt
            inline_seasons = entry.get("seasons")
            if isinstance(inline_seasons, list):
                for season in inline_seasons:
                    if not isinstance(season, dict):
                        continue
                    s_num = _safe_int(season.get("number"))
                    if s_num is None:
                        continue
                    for ep in season.get("episodes") or []:
                        if not isinstance(ep, dict):
                            continue
                        e_num = _safe_int(ep.get("number"))
                        if e_num is not None and ep.get("completed", True):
                            tw_show.episodes.add((s_num, e_num))
                continue

            cache_key = keys[0]
            cached = cache.get(cache_key)
            cached_at = (_safe_int(cached.get("cached_at")) or 0) if isinstance(cached, dict) else 0
            cache_fresh = (
                use_cache
                and isinstance(cached, dict)
                and cached.get("last_updated_at") == tw_show.last_updated_at
                and isinstance(cached.get("episodes"), list)
                and (cached_at == 0 or (now_ts - cached_at) < cache_ttl_seconds)
            )
            if cache_fresh:
                parsed_eps: set[tuple[int, int]] = set()
                for pair in cached["episodes"]:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        s_i, e_i = _safe_int(pair[0]), _safe_int(pair[1])
                        if s_i is not None and e_i is not None:
                            parsed_eps.add((s_i, e_i))
                tw_show.episodes = parsed_eps
                if cached_at == 0:
                    updated_cache[cache_key] = {**cached, "cached_at": now_ts}
                continue

            lookup_id = trakt_id or ids.get("slug") or imdb_id
            if lookup_id:
                pending_fetches.append((tw_show, cache_key, lookup_id))

        if pending_fetches:
            self.ensure_valid_token()
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = {
                    pool.submit(self._fetch_show_progress_episodes, lookup_id): (tw_show, cache_key)
                    for tw_show, cache_key, lookup_id in pending_fetches
                }
                for fut in as_completed(futs):
                    tw_show, cache_key = futs[fut]
                    try:
                        eps = fut.result()
                    except Exception:
                        eps = None
                    if eps is None:
                        tw_show.fetch_failed = True
                        # Do NOT overwrite cache with empty list on transient failure
                        continue
                    tw_show.episodes = eps
                    updated_cache[cache_key] = {
                        "last_updated_at": tw_show.last_updated_at,
                        "cached_at": now_ts,
                        "episodes": sorted([s, e] for s, e in eps),
                    }

        watched_map: dict[str, set[tuple[int, int]]] = {}
        for tw_show in all_shows:
            if tw_show.fetch_failed:
                continue
            for k in tw_show.keys():
                watched_map[k] = set(tw_show.episodes)

        return watched_map, all_shows, updated_cache

    def get_watched_shows(self, target_show_keys: set[str] | None = None) -> dict[str, set[tuple[int, int]]]:
        """Return mapping from MediaId key -> set of (season, episode) already watched on Trakt."""
        watched_map, _, _ = self.get_watched_shows_detailed(target_show_keys=target_show_keys)
        return watched_map

    def get_ratings(self) -> tuple[dict[str, int], dict[str, int]]:
        """Return (movie_ratings, show_ratings) mapping MediaId key -> rating (1..10)."""
        movie_ratings: dict[str, int] = {}
        for entry in self.request_paginated("/sync/ratings/movies"):
            if not isinstance(entry, dict):
                continue
            rating = _safe_int(entry.get("rating"))
            ids = (entry.get("movie") or {}).get("ids") or {}
            if rating is None or not isinstance(ids, dict):
                continue
            if ids.get("imdb"):
                movie_ratings[f"imdb:{ids['imdb']}"] = rating
            tmdb_id = _safe_int(ids.get("tmdb"))
            if tmdb_id is not None:
                movie_ratings[f"tmdb:{tmdb_id}"] = rating

        show_ratings: dict[str, int] = {}
        for entry in self.request_paginated("/sync/ratings/shows"):
            if not isinstance(entry, dict):
                continue
            rating = _safe_int(entry.get("rating"))
            ids = (entry.get("show") or {}).get("ids") or {}
            if rating is None or not isinstance(ids, dict):
                continue
            if ids.get("imdb"):
                show_ratings[f"imdb:{ids['imdb']}"] = rating
            tmdb_id = _safe_int(ids.get("tmdb"))
            if tmdb_id is not None:
                show_ratings[f"tmdb:{tmdb_id}"] = rating

        return movie_ratings, show_ratings

    def get_watchlist(self) -> tuple[set[str], set[str], list[TraktWatchlistItem]]:
        """Return (movie_keys, show_keys, list[TraktWatchlistItem]) from Trakt watchlist."""
        movie_keys: set[str] = set()
        show_keys: set[str] = set()
        items: list[TraktWatchlistItem] = []

        for media_type, endpoint, key_set in (
            ("movie", "/sync/watchlist/movies", movie_keys),
            ("show", "/sync/watchlist/shows", show_keys),
        ):
            for entry in self.request_paginated(endpoint):
                if not isinstance(entry, dict):
                    continue
                obj = entry.get(media_type) or {}
                if not isinstance(obj, dict):
                    continue
                ids = obj.get("ids") or {}
                if not isinstance(ids, dict):
                    continue
                imdb_id = ids.get("imdb") if isinstance(ids.get("imdb"), str) and ids.get("imdb") else None
                tmdb_id = _safe_int(ids.get("tmdb"))
                if not imdb_id and tmdb_id is None:
                    continue
                if imdb_id:
                    key_set.add(f"imdb:{imdb_id}")
                if tmdb_id is not None:
                    key_set.add(f"tmdb:{tmdb_id}")
                items.append(
                    TraktWatchlistItem(
                        media_type=media_type,
                        imdb_id=imdb_id,
                        tmdb_id=tmdb_id,
                        title=obj.get("title") or imdb_id or f"tmdb:{tmdb_id}",
                    )
                )

        return movie_keys, show_keys, items

    def add_to_watchlist(
        self,
        movies: list[dict[str, Any]],
        shows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Batch-add movies and shows to Trakt watchlist."""
        totals: dict[str, Any] = {
            "added_movies": 0,
            "added_shows": 0,
            "not_found_movies": 0,
            "not_found_shows": 0,
            "not_found_keys": [],
        }

        def _extract_id_keys(ids: dict[str, Any]) -> list[str]:
            out: list[str] = []
            if ids.get("imdb"):
                out.append(f"imdb:{ids['imdb']}")
            if ids.get("tmdb") is not None:
                out.append(f"tmdb:{ids['tmdb']}")
            return out

        for i in range(0, len(movies), 100):
            chunk = movies[i : i + 100]
            resp = self.request("POST", "/sync/watchlist", payload={"movies": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_movies = not_found.get("movies") or []
            totals["added_movies"] += int(added.get("movies") or 0)
            totals["not_found_movies"] += len(nf_movies)
            for item in nf_movies:
                for k in _extract_id_keys(item.get("ids") or {}):
                    totals["not_found_keys"].append(f"watchlist:movie:{k}")
            if i + 100 < len(movies):
                time.sleep(1.0)

        for i in range(0, len(shows), 100):
            chunk = shows[i : i + 100]
            resp = self.request("POST", "/sync/watchlist", payload={"shows": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_shows = not_found.get("shows") or []
            totals["added_shows"] += int(added.get("shows") or 0)
            totals["not_found_shows"] += len(nf_shows)
            for item in nf_shows:
                for k in _extract_id_keys(item.get("ids") or {}):
                    totals["not_found_keys"].append(f"watchlist:show:{k}")
            if i + 100 < len(shows):
                time.sleep(1.0)

        return totals

    def add_to_history(
        self,
        movies: list[dict[str, Any]],
        shows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Batch-add movies and shows/episodes to Trakt watch history."""
        totals: dict[str, Any] = {
            "added_movies": 0,
            "added_episodes": 0,
            "not_found_movies": 0,
            "not_found_shows": 0,
            "not_found_keys": [],
        }

        def _extract_id_keys(ids: dict[str, Any]) -> list[str]:
            out: list[str] = []
            if ids.get("imdb"):
                out.append(f"imdb:{ids['imdb']}")
            if ids.get("tmdb") is not None:
                out.append(f"tmdb:{ids['tmdb']}")
            return out

        # Chunk movies (100 per request)
        for i in range(0, len(movies), 100):
            chunk = movies[i : i + 100]
            resp = self.request("POST", "/sync/history", payload={"movies": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_movies = not_found.get("movies") or []
            totals["added_movies"] += int(added.get("movies") or 0)
            totals["not_found_movies"] += len(nf_movies)
            for item in nf_movies:
                for k in _extract_id_keys(item.get("ids") or {}):
                    totals["not_found_keys"].append(f"movie:{k}")
            if i + 100 < len(movies):
                time.sleep(1.0)

        # Chunk shows (25 per request to keep episode payloads reasonable)
        for i in range(0, len(shows), 25):
            chunk = shows[i : i + 25]
            resp = self.request("POST", "/sync/history", payload={"shows": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_shows = not_found.get("shows") or []
            added_eps = int(added.get("episodes") or 0)
            totals["added_episodes"] += added_eps
            totals["not_found_shows"] += len(nf_shows)
            for item in nf_shows:
                show_keys = _extract_id_keys(item.get("ids") or {})
                seasons = item.get("seasons") or []
                if seasons:
                    for season in seasons:
                        s_num = season.get("number")
                        if s_num is None:
                            continue
                        for ep in season.get("episodes") or []:
                            e_num = ep.get("number")
                            if e_num is not None:
                                for k in show_keys:
                                    totals["not_found_keys"].append(f"episode:{k}:{int(s_num)}:{int(e_num)}")
                else:
                    for k in show_keys:
                        totals["not_found_keys"].append(f"show:{k}")

            # If Trakt silently rejected all episodes in a small batch without listing them in not_found
            if added_eps == 0 and not nf_shows:
                for show_entry in chunk:
                    show_keys = _extract_id_keys(show_entry.get("ids") or {})
                    for season in show_entry.get("seasons") or []:
                        s_num = season.get("number")
                        if s_num is None:
                            continue
                        for ep in season.get("episodes") or []:
                            e_num = ep.get("number")
                            if e_num is not None:
                                for k in show_keys:
                                    totals["not_found_keys"].append(f"episode:{k}:{int(s_num)}:{int(e_num)}")

            if i + 25 < len(shows):
                time.sleep(1.0)

        return totals

    def add_ratings(
        self,
        movies: list[dict[str, Any]],
        shows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Batch-add/update movie and show ratings on Trakt."""
        totals: dict[str, Any] = {
            "added_movies": 0,
            "added_shows": 0,
            "not_found_movies": 0,
            "not_found_shows": 0,
            "not_found_keys": [],
        }

        def _extract_id_keys(ids: dict[str, Any]) -> list[str]:
            out: list[str] = []
            if ids.get("imdb"):
                out.append(f"imdb:{ids['imdb']}")
            if ids.get("tmdb") is not None:
                out.append(f"tmdb:{ids['tmdb']}")
            return out

        for i in range(0, len(movies), 100):
            chunk = movies[i : i + 100]
            resp = self.request("POST", "/sync/ratings", payload={"movies": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_movies = not_found.get("movies") or []
            totals["added_movies"] += int(added.get("movies") or 0)
            totals["not_found_movies"] += len(nf_movies)
            for item in nf_movies:
                for k in _extract_id_keys(item.get("ids") or {}):
                    totals["not_found_keys"].append(f"rating:movie:{k}")
            if i + 100 < len(movies):
                time.sleep(1.0)

        for i in range(0, len(shows), 100):
            chunk = shows[i : i + 100]
            resp = self.request("POST", "/sync/ratings", payload={"shows": chunk}) or {}
            added = resp.get("added") or {}
            not_found = resp.get("not_found") or {}
            nf_shows = not_found.get("shows") or []
            totals["added_shows"] += int(added.get("shows") or 0)
            totals["not_found_shows"] += len(nf_shows)
            for item in nf_shows:
                for k in _extract_id_keys(item.get("ids") or {}):
                    totals["not_found_keys"].append(f"rating:show:{k}")
            if i + 100 < len(shows):
                time.sleep(1.0)

        return totals
