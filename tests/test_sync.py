"""Unit tests for Stremio bitfield decoding and Stremio -> Trakt sync planning."""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from stremio_trakt_sync.bitfield import (
    BitField8,
    decode_watched_video_ids,
    encode_watched_video_ids,
    sort_series_videos,
)
from stremio_trakt_sync.config import SyncLockedError, sync_lock
from stremio_trakt_sync.launchd import trim_log_file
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
    compute_sync_plan,
    populate_trakt_to_stremio_plan,
)
from stremio_trakt_sync.trakt import TraktWatchedMovie, TraktWatchedShow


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


if __name__ == "__main__":
    unittest.main()
