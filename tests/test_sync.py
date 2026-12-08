"""Unit tests for Stremio bitfield decoding and Stremio -> Trakt sync planning."""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stremio_trakt_sync.bitfield import (
    BitField8,
    decode_watched_video_ids,
    encode_watched_video_ids,
    sort_series_videos,
)
from stremio_trakt_sync.cli import build_parser
from stremio_trakt_sync.config import SyncLockedError, load_state, sync_lock
from stremio_trakt_sync.launchd import _build_plist, trim_log_file
from stremio_trakt_sync.stremio import (
    MediaId,
    ReactionItem,
    SeriesMetaCache,
    WatchedMovie,
    WatchedShow,
    extract_watched_from_library,
)
from stremio_trakt_sync.sync import (
    SyncPlan,
    check_empty_anomaly,
    compute_sync_plan,
    populate_trakt_to_stremio_plan,
    populate_watchlist_plan,
    wait_for_network,
)
from stremio_trakt_sync.trakt import (
    TraktClient,
    TraktError,
    TraktWatchedMovie,
    TraktWatchedShow,
    TraktWatchlistItem,
)


class TestBitfield(unittest.TestCase):
    def test_sort_series_videos_matches_stremio_core(self) -> None:
        videos = [
            {"id": "tt1:1:2", "season": 1, "episode": 2, "released": "2020-01-08T00:00:00.000Z"},
            {"id": "tt1:0:1", "season": 0, "episode": 1, "released": "2019-12-01T00:00:00.000Z"},
            {"id": "tt1:1:1", "season": 1, "episode": 1, "released": "2020-01-01T00:00:00.000Z"},
            {"id": "tt1:special", "released": "2019-01-01T00:00:00.000Z"},
        ]
        ordered = [v["id"] for v in sort_series_videos(videos)]
        self.assertEqual(ordered, ["tt1:special", "tt1:0:1", "tt1:1:1", "tt1:1:2"])

    def test_decode_watched_with_colons_and_offset(self) -> None:
        # Original video list had 4 episodes; episodes 0 and 2 were watched.
        orig_ids = ["tt0944947:1:1", "tt0944947:1:2", "tt0944947:1:3", "tt0944947:1:4"]
        bf = BitField8(len(orig_ids))
        bf.set(0, True)
        bf.set(2, True)
        b64 = base64.b64encode(bf.to_packed()).decode("ascii")
        # Anchor is last watched (index 2 -> anchor_length = 3)
        serialized = f"{orig_ids[2]}:3:{b64}"

        # Suppose Cinemeta later prepended 2 season-0 specials
        new_ids = ["tt0944947:0:1", "tt0944947:0:2"] + orig_ids
        decoded = decode_watched_video_ids(serialized, new_ids)
        self.assertEqual(decoded, ["tt0944947:1:1", "tt0944947:1:3"])

    def test_encode_decode_round_trip(self) -> None:
        video_ids = [f"tt123:1:{i}" for i in range(1, 13)]
        target = {"tt123:1:1", "tt123:1:4", "tt123:1:11"}
        serialized = encode_watched_video_ids(target, video_ids)
        self.assertTrue(serialized.startswith("tt123:1:11:11:"))
        self.assertEqual(set(decode_watched_video_ids(serialized, video_ids)), target)


class TestSyncPlan(unittest.TestCase):
    def test_extract_watched_includes_removed_from_library_items(self) -> None:
        bf = BitField8(2)
        bf.set(0, True)
        bf.set(1, True)
        b64 = base64.b64encode(bf.to_packed()).decode("ascii")
        watched_str = f"tt999:1:2:2:{b64}"

        library = [
            {
                "_id": "tt0133093",
                "type": "movie",
                "name": "The Matrix",
                "removed": True,  # Watched without adding to Library
                "state": {"timesWatched": 1, "lastWatched": "2026-05-01T12:00:00.000Z"},
            },
            {
                "_id": "tt0000001",
                "type": "movie",
                "name": "Unwatched Movie",
                "removed": False,
                "state": {"timesWatched": 0},
            },
            {
                "_id": "tt999",
                "type": "series",
                "name": "Test Show",
                "removed": True,
                "state": {"watched": watched_str},
            },
        ]

        def fake_meta(raw_id: str):
            self.assertEqual(raw_id, "tt999")
            return {
                "videos": [
                    {"id": "tt999:1:1", "season": 1, "episode": 1},
                    {"id": "tt999:1:2", "season": 1, "episode": 2},
                ]
            }

        movies, shows, _ = extract_watched_from_library(library, series_meta_fetcher=fake_meta)
        self.assertEqual(len(movies), 1)
        self.assertEqual(movies[0].media_id, MediaId("imdb", "tt0133093"))
        self.assertEqual(len(shows), 1)
        self.assertEqual(shows[0].episodes, {(1, 1), (1, 2)})

    def test_additive_diff_and_rating_rules(self) -> None:
        plan = compute_sync_plan(
            watched_movies=[
                WatchedMovie(MediaId("imdb", "tt1"), "Already On Trakt"),
                WatchedMovie(MediaId("imdb", "tt2"), "New Watched Movie", "2026-01-02T03:04:05.000Z"),
            ],
            watched_shows=[
                WatchedShow(MediaId("imdb", "tt10"), "Show A", {(1, 1), (1, 2), (1, 3)}),
            ],
            liked_items=[
                ReactionItem("movie", MediaId("imdb", "tt2"), "New Watched Movie"),
                ReactionItem("movie", MediaId("imdb", "tt3"), "Manual Rated Movie"),
                ReactionItem("show", MediaId("imdb", "tt10"), "Show A"),
            ],
            loved_items=[
                # Both liked and loved -> loved (10) wins
                ReactionItem("movie", MediaId("imdb", "tt2"), "New Watched Movie"),
                # Upgraded from 8 -> 10
                ReactionItem("movie", MediaId("imdb", "tt4"), "Upgraded Movie"),
            ],
            trakt_watched_movies={"imdb:tt1"},
            trakt_watched_shows={"imdb:tt10": {(1, 1)}},
            trakt_movie_ratings={"imdb:tt3": 6, "imdb:tt4": 8},
            trakt_show_ratings={},
            previously_synced_ratings={},
        )

        self.assertEqual([m.media_id.value for m, _ in plan.movies_to_watch], ["tt2"])
        self.assertEqual(plan.total_new_episodes, 2)
        self.assertEqual(plan.shows_to_watch[0].new_episodes, [(1, 2), (1, 3)])

        movie_rate_map = {c.item.media_id.value: c.target_rating for c in plan.movies_to_rate}
        self.assertEqual(movie_rate_map, {"tt2": 10, "tt4": 10})
        self.assertEqual(len(plan.shows_to_rate), 1)
        self.assertEqual(plan.shows_to_rate[0].target_rating, 8)

        # Manual rating of 6/10 on tt3 should be preserved
        self.assertEqual(len(plan.preserved_manual_ratings), 1)
        self.assertEqual(plan.preserved_manual_ratings[0][0].media_id.value, "tt3")

    def test_trakt_to_stremio_additive_union(self) -> None:
        # Existing Stremio library has S01E01 watched on tt500 and an unwatched movie tt600 in Library
        videos = [
            {"id": "tt500:1:1", "season": 1, "episode": 1},
            {"id": "tt500:1:2", "season": 1, "episode": 2},
            {"id": "tt500:1:3", "season": 1, "episode": 3},
        ]
        existing_w = encode_watched_video_ids({"tt500:1:1"}, [v["id"] for v in videos])
        library_items = [
            {
                "_id": "tt500",
                "type": "series",
                "name": "Existing Show",
                "removed": False,
                "temp": False,
                "_ctime": "2025-01-01T00:00:00.000Z",
                "_mtime": "2025-01-01T00:00:00.000Z",
                "state": {"watched": existing_w, "timesWatched": 1},
            },
            {
                "_id": "tt600",
                "type": "movie",
                "name": "In Library Unwatched",
                "removed": False,
                "temp": False,
                "_ctime": "2025-01-01T00:00:00.000Z",
                "_mtime": "2025-01-01T00:00:00.000Z",
                "state": {"timesWatched": 0, "timeOffset": 120},
            },
        ]
        plan = SyncPlan()
        cache = SeriesMetaCache(fetcher=lambda sid: {"videos": videos} if sid == "tt500" else None)
        populate_trakt_to_stremio_plan(
            plan=plan,
            library_items=library_items,
            stremio_watched_movies=[],
            stremio_watched_shows=[WatchedShow(MediaId("imdb", "tt500"), "Existing Show", {(1, 1)})],
            trakt_movies=[
                TraktWatchedMovie("tt600", None, "In Library Unwatched", "2026-06-01T00:00:00.000Z"),
                TraktWatchedMovie("tt700", None, "Brand New Movie", "2026-06-02T00:00:00.000Z"),
            ],
            trakt_shows=[
                # Trakt has E02 & E03 (not E01) -> Stremio result MUST union E01 + E02 + E03!
                TraktWatchedShow("tt500", None, 1, "Existing Show", "2026-06-03T00:00:00.000Z", "2026-06-03T00:00:00.000Z", {(1, 2), (1, 3)}),
            ],
            meta_cache=cache,
        )

        self.assertEqual(len(plan.stremio_movies_to_watch), 2)
        by_id = {c.stremio_id: c for c in plan.stremio_movies_to_watch}
        # Existing library item keeps removed=False, temp=False
        self.assertFalse(by_id["tt600"].library_item["removed"])
        self.assertEqual(by_id["tt600"].library_item["state"]["timesWatched"], 1)
        # Brand new movie gets removed=True, temp=True so it doesn't clutter Library tab
        self.assertTrue(by_id["tt700"].library_item["removed"])
        self.assertTrue(by_id["tt700"].library_item["temp"])

        # Series bitfield should contain union {1:1, 1:2, 1:3} and report 2 newly added eps
        self.assertEqual(len(plan.stremio_shows_to_watch), 1)
        show_change = plan.stremio_shows_to_watch[0]
        self.assertEqual(show_change.new_episodes, [(1, 2), (1, 3)])
        decoded = decode_watched_video_ids(
            show_change.library_item["state"]["watched"],
            [v["id"] for v in videos],
        )
        self.assertEqual(decoded, ["tt500:1:1", "tt500:1:2", "tt500:1:3"])

    def test_not_found_items_are_skipped_when_ignored(self) -> None:
        plan = compute_sync_plan(
            watched_movies=[
                WatchedMovie(MediaId("imdb", "tt999"), "Unknown Movie"),
                WatchedMovie(MediaId("imdb", "tt888"), "Known Movie"),
            ],
            watched_shows=[
                WatchedShow(MediaId("imdb", "tt777"), "Show X", {(0, 9), (1, 1)}),
            ],
            liked_items=[],
            loved_items=[],
            trakt_watched_movies=set(),
            trakt_watched_shows={},
            trakt_movie_ratings={},
            trakt_show_ratings={},
            ignored_not_found={"movie:imdb:tt999", "episode:imdb:tt777:0:9"},
        )
        self.assertEqual([m.media_id.value for m, _ in plan.movies_to_watch], ["tt888"])
        self.assertEqual(len(plan.shows_to_watch), 1)
        self.assertEqual(plan.shows_to_watch[0].new_episodes, [(1, 1)])
        self.assertEqual(plan.skipped_not_found_count, 2)


class TestReliabilityHelpers(unittest.TestCase):
    def test_sync_lock_blocks_concurrent_acquisition(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = Path(tmpdir) / "sync.lock"
            with sync_lock(lock_path):
                with self.assertRaises(SyncLockedError):
                    with sync_lock(lock_path):
                        pass

    def test_trim_log_file_keeps_clean_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "test.log"
            lines = [f"line {i:04d} payload\n" for i in range(100)]
            log_path.write_text("".join(lines), encoding="utf-8")
            trimmed = trim_log_file(log_path, max_bytes=500, keep_bytes=200)
            self.assertTrue(trimmed)
            content = log_path.read_text(encoding="utf-8")
            self.assertLessEqual(len(content), 200)
            self.assertTrue(content.startswith("line "))
            self.assertTrue(content.endswith("line 0099 payload\n"))

    def test_corrupt_state_file_recovers_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            state_path.write_text("{broken json!!!", encoding="utf-8")
            state = load_state(state_path)
            self.assertEqual(state["synced_ratings"], {})
            self.assertEqual(state["consecutive_failures"], 0)
            self.assertTrue((Path(tmpdir) / "state.json.corrupt").exists())

    def test_empty_anomaly_guard(self) -> None:
        prev = {"stremio_movies": 50, "stremio_shows": 10, "trakt_movies": 60, "trakt_shows": 12}
        with self.assertRaises(RuntimeError):
            check_empty_anomaly(prev, 0, 0, 60, 12, allow_empty=False)
        with self.assertRaises(RuntimeError):
            check_empty_anomaly(prev, 50, 10, 0, 0, allow_empty=False)
        # Explicit override works
        check_empty_anomaly(prev, 0, 0, 0, 0, allow_empty=True)
        # Normal populated counts pass
        check_empty_anomaly(prev, 50, 10, 60, 12, allow_empty=False)

    def test_malformed_stremio_and_cinemeta_records_do_not_crash(self) -> None:
        library = [
            "not-a-dict",
            {"_id": "tt0133093", "type": "movie", "name": "Bad Count", "state": {"timesWatched": "weird"}},
            {
                "_id": "tt0944947",
                "type": "series",
                "name": "Bad Bitfield",
                "state": {"watched": "tt0944947:1:1:1:NOT_VALID_ZLIB!!!", "flaggedWatched": "nope"},
            },
        ]
        bad_meta = lambda _sid: {
            "videos": [
                "garbage",
                {"id": "tt0944947:1:1", "season": "bad", "episode": ""},
            ]
        }
        movies, shows, _ = extract_watched_from_library(library, series_meta_fetcher=bad_meta)
        self.assertEqual(movies, [])
        self.assertEqual(shows, [])

    def test_failed_trakt_show_is_skipped_and_rating_not_found_ignored(self) -> None:
        plan = compute_sync_plan(
            watched_movies=[],
            watched_shows=[
                WatchedShow(MediaId("imdb", "tt111"), "Failed Show", {(1, 1)}),
                WatchedShow(MediaId("imdb", "tt222"), "Healthy Show", {(1, 1)}),
            ],
            liked_items=[
                ReactionItem("movie", MediaId("imdb", "tt333"), "Unknown Indie"),
            ],
            loved_items=[],
            trakt_watched_movies=set(),
            trakt_watched_shows={},
            trakt_movie_ratings={},
            trakt_show_ratings={},
            ignored_not_found={"rating:movie:imdb:tt333"},
            skipped_show_keys={"imdb:tt111"},
        )
        self.assertEqual([s.show.media_id.value for s in plan.shows_to_watch], ["tt222"])
        self.assertEqual(plan.movies_to_rate, [])
        self.assertEqual(plan.skipped_not_found_count, 1)

    def test_trakt_paginated_rejects_schema_drift_non_list(self) -> None:
        client = TraktClient(client_id="cid", access_token="tok")
        client.request_with_headers = lambda method, path, payload=None: ({"unexpected": "wrapper"}, {})  # type: ignore[method-assign]
        with self.assertRaises(TraktError):
            client.request_paginated("/sync/watched/movies")

    def test_trakt_refresh_guard_prevents_double_refresh(self) -> None:
        refresh_calls = 0
        client = TraktClient(client_id="cid", access_token="old_tok", refresh_token="ref_tok")

        def fake_refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            client.access_token = "new_tok"
            return {"access_token": "new_tok"}

        client.refresh_access_token = fake_refresh  # type: ignore[method-assign]
        client._refresh_if_still_stale("old_tok")
        # Second thread arriving with the same stale token sees it's already rotated
        client._refresh_if_still_stale("old_tok")
        self.assertEqual(refresh_calls, 1)

    def test_failed_trakt_show_progress_does_not_poison_cache(self) -> None:
        client = TraktClient(client_id="cid", access_token="tok", created_at=9999999999, expires_in=86400)
        client.request_paginated = lambda path, limit=100: [  # type: ignore[method-assign]
            {
                "show": {"title": "Broken Show", "ids": {"imdb": "tt404", "trakt": 404}},
                "last_updated_at": "2026-01-01T00:00:00.000Z",
            }
        ]
        client._fetch_show_progress_episodes = lambda lookup_id: None  # type: ignore[method-assign]
        watched_map, shows, updated_cache = client.get_watched_shows_detailed(shows_cache={})
        self.assertEqual(watched_map, {})
        self.assertEqual(len(shows), 1)
        self.assertTrue(shows[0].fetch_failed)
        self.assertNotIn("imdb:tt404", updated_cache)

    def test_launchd_plist_uses_env_python_for_source_checkout(self) -> None:
        plist = _build_plist(4, 0)
        self.assertEqual(plist["ProgramArguments"][:2], ["/usr/bin/env", "python3"])

    def test_watchlist_sync_additive_and_skips_watched_on_trakt(self) -> None:
        library_items = [
            {
                "_id": "tt100",
                "type": "movie",
                "name": "Pinned Unwatched",
                "removed": False,
                "temp": False,
                "state": {"timesWatched": 0},
            },
            {
                "_id": "tt101",
                "type": "movie",
                "name": "Pinned Already Watched On Trakt",
                "removed": False,
                "temp": False,
                "state": {"timesWatched": 1},
            },
            {
                "_id": "tt200",
                "type": "movie",
                "name": "Previously Removed",
                "removed": True,
                "temp": True,
                "state": {"timesWatched": 0},
            },
        ]
        plan = SyncPlan()
        populate_watchlist_plan(
            plan=plan,
            library_items=library_items,
            trakt_watchlist_movie_keys=set(),
            trakt_watchlist_show_keys=set(),
            trakt_watchlist_items=[
                TraktWatchlistItem("movie", "tt200", None, "Previously Removed"),
                TraktWatchlistItem("show", "tt300", None, "New Trakt Show"),
            ],
            trakt_watched_movies={"imdb:tt101"},
            trakt_watched_shows={},
            two_way=True,
        )
        # Only tt100 should go to Trakt Watchlist (tt101 is already watched on Trakt)
        self.assertEqual([i.media_id.value for i, _ in plan.watchlist_movies_to_trakt], ["tt100"])
        self.assertEqual(plan.watchlist_shows_to_trakt, [])
        # Both tt200 (un-removed) and tt300 (new) should be pinned in Stremio Library
        pin_by_id = {c.stremio_id: c.library_item for c in plan.stremio_watchlist_to_pin}
        self.assertEqual(set(pin_by_id.keys()), {"tt200", "tt300"})
        self.assertFalse(pin_by_id["tt200"]["removed"])
        self.assertFalse(pin_by_id["tt200"]["temp"])
        self.assertFalse(pin_by_id["tt300"]["removed"])
        self.assertEqual(pin_by_id["tt300"]["type"], "series")

    def test_wait_for_network_succeeds_and_times_out_cleanly(self) -> None:
        with mock.patch("socket.create_connection") as fake_conn:
            fake_conn.return_value.__enter__.return_value = None
            self.assertTrue(wait_for_network(timeout_seconds=1, hosts=("api.trakt.tv",)))
        with mock.patch("socket.create_connection", side_effect=OSError("offline")):
            self.assertFalse(wait_for_network(timeout_seconds=0, hosts=("api.trakt.tv",), poll_interval=0.01))

    def test_cli_parses_setup_preferences_and_watchlist_flags(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            ["setup", "--preferences-only", "--liked-rating", "7", "--loved-rating", "9", "--sync-watchlist"]
        )
        self.assertTrue(args.preferences_only)
        self.assertEqual(args.liked_rating, 7)
        self.assertEqual(args.loved_rating, 9)
        self.assertTrue(args.sync_watchlist)

        sync_args = parser.parse_args(["sync", "--sync-watchlist", "--no-wait-for-network", "--dry-run"])
        self.assertTrue(sync_args.sync_watchlist)
        self.assertFalse(sync_args.wait_for_network)
        self.assertTrue(sync_args.dry_run)


if __name__ == "__main__":
    unittest.main()
