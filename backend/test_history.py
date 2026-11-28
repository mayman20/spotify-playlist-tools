import os
import secrets
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config import Settings
from backend import history

NY = ZoneInfo("America/New_York")


def make_settings() -> Settings:
    tmp = tempfile.mkdtemp()
    env = {
        "APP_ENV": "development",
        "DATABASE_URL": f"sqlite:///{tmp}/history.db",
        "APP_SECRET_KEY": secrets.token_urlsafe(32),
    }
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
    history.init_history(settings)
    return settings


def play(when: datetime, name="Song", artist="Artist", ms=180_000, source="recent", track_id="t1") -> dict:
    return {
        "played_at": when,
        "track_id": track_id,
        "track_name": name,
        "artist_name": artist,
        "album_name": "Album",
        "ms_played": ms,
        "source": source,
    }


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_insert_is_idempotent_and_round_trips(self):
        t = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        plays = [play(t), play(t + timedelta(minutes=4), name="Other")]
        self.assertEqual(history.insert_plays(self.settings, "u1", plays), 2)
        self.assertEqual(history.insert_plays(self.settings, "u1", plays), 0)
        stored = history.fetch_plays(self.settings, "u1")
        self.assertEqual([p["track_name"] for p in stored], ["Song", "Other"])
        self.assertEqual(stored[0]["played_at"], t)
        self.assertEqual(history.latest_played_at(self.settings, "u1"), t + timedelta(minutes=4))
        self.assertEqual(history.count_plays(self.settings, "u1"), {"recent": 2})
        self.assertEqual(history.fetch_plays(self.settings, "u2"), [])

    def test_fetch_since_filters_by_time(self):
        t = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        history.insert_plays(self.settings, "u1", [play(t), play(t + timedelta(days=2), name="Later")])
        recent = history.fetch_plays(self.settings, "u1", since=t + timedelta(days=1))
        self.assertEqual([p["track_name"] for p in recent], ["Later"])


class ParsingTests(unittest.TestCase):
    def test_parse_recent_items(self):
        items = [
            {
                "played_at": "2026-11-28T14:00:00.123Z",
                "track": {"id": "abc", "name": "Track", "duration_ms": 200_000,
                          "artists": [{"name": "A"}, {"name": "B"}], "album": {"name": "LP"}},
            },
            {"played_at": "2026-11-28T15:00:00Z", "track": None},
        ]
        plays = history.parse_recent_items(items)
        self.assertEqual(len(plays), 1)
        self.assertEqual(plays[0]["artist_name"], "A, B")
        self.assertEqual(plays[0]["ms_played"], 200_000)
        self.assertEqual(plays[0]["source"], "recent")

    def test_parse_extended_history_skips_short_podcast_and_overlap(self):
        cutoff = datetime(2026, 11, 28, tzinfo=timezone.utc)
        entries = [
            {"ts": "2026-01-01T12:03:00Z", "ms_played": 180_000, "master_metadata_track_name": "Keep",
             "master_metadata_album_artist_name": "Art", "spotify_track_uri": "spotify:track:xyz"},
            {"ts": "2026-01-01T12:05:00Z", "ms_played": 5_000, "master_metadata_track_name": "Skip"},
            {"ts": "2026-01-01T12:09:00Z", "ms_played": 600_000, "master_metadata_track_name": None,
             "episode_name": "Podcast"},
            {"ts": "2026-11-28T10:00:00Z", "ms_played": 100_000, "master_metadata_track_name": "Overlap"},
        ]
        plays = history.parse_extended_history(entries, before=cutoff)
        self.assertEqual([p["track_name"] for p in plays], ["Keep"])
        self.assertEqual(plays[0]["played_at"], datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(plays[0]["track_id"], "xyz")
        self.assertEqual(plays[0]["source"], "import")


class StatsTests(unittest.TestCase):
    def test_week_totals_change_streak_heatmap_and_tops(self):
        now = datetime(2026, 11, 28, 22, 0, tzinfo=NY)  # Saturday
        plays = [
            play(datetime(2026, 11, 28, 21, 0, tzinfo=NY), name="A", ms=600_000),   # today, evening
            play(datetime(2026, 11, 27, 9, 0, tzinfo=NY), name="A", ms=600_000),    # yesterday, morning
            play(datetime(2026, 11, 26, 1, 0, tzinfo=NY), name="B", artist="Other", ms=300_000),  # late night
            play(datetime(2026, 11, 18, 12, 0, tzinfo=NY), name="C", ms=750_000),   # previous week
        ]
        stats = history.compute_listening_stats(plays, NY, now, days=30)
        totals = stats["totals"]
        self.assertEqual(totals["today_minutes"], 10.0)
        self.assertEqual(totals["week_minutes"], 25.0)
        self.assertEqual(totals["prev_week_minutes"], 12.5)
        self.assertEqual(totals["week_change"], 1.0)
        self.assertEqual(totals["week_plays"], 3)
        self.assertEqual(stats["streak_days"], 3)
        self.assertEqual(stats["heatmap"]["grid"][5][21], 10.0)  # Saturday 9 PM
        self.assertEqual(stats["peak"], {"day": "Wed", "hour": 12})  # 12.5 min on Nov 18
        self.assertEqual(stats["top_tracks"][0]["name"], "A")
        self.assertEqual(stats["top_tracks"][0]["plays"], 2)
        self.assertEqual(stats["top_artists"][0]["name"], "Artist")
        self.assertEqual(len(stats["daily"]), 30)
        self.assertEqual(stats["daily"][-1]["minutes"], 10.0)
        late = next(d for d in stats["dayparts"] if d["name"] == "Late night")
        self.assertEqual(late["minutes"], 5.0)
        self.assertTrue(stats["minutes_are_estimates"])

    def test_empty_history(self):
        stats = history.compute_listening_stats([], NY, datetime(2026, 11, 28, tzinfo=timezone.utc))
        self.assertEqual(stats["totals"]["week_minutes"], 0)
        self.assertIsNone(stats["totals"]["week_change"])
        self.assertIsNone(stats["peak"])
        self.assertEqual(stats["streak_days"], 0)
        self.assertIsNone(stats["tracking_since"])

    def test_streak_counts_from_yesterday_when_nothing_today(self):
        now = datetime(2026, 11, 28, 8, 0, tzinfo=NY)
        plays = [play(datetime(2026, 11, 27, 20, 0, tzinfo=NY)), play(datetime(2026, 11, 26, 20, 0, tzinfo=NY))]
        self.assertEqual(history.compute_listening_stats(plays, NY, now)["streak_days"], 2)

    def test_bad_timezone_falls_back(self):
        self.assertEqual(history.resolve_timezone("Not/AZone").key, "America/New_York")


if __name__ == "__main__":
    unittest.main()
