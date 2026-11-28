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


def play(when: datetime, name="Song", artist="Artist", ms=180_000, source="recent", track_id=None) -> dict:
    return {
        "played_at": when,
        "track_id": track_id,
        "track_name": name,
        "artist_name": artist,
        "primary_artist": artist,
        "album_name": "Album",
        "ms_played": ms,
        "source": source,
    }


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_insert_is_idempotent_and_round_trips(self):
        t = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
        plays = [play(t, track_id="t1"), play(t + timedelta(minutes=4), name="Other", track_id="t2")]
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

    def test_parse_extended_history_keeps_skips_and_fields_drops_podcasts(self):
        entries = [
            {"ts": "2026-01-01T12:03:00Z", "ms_played": 180_000, "master_metadata_track_name": "Keep",
             "master_metadata_album_artist_name": "Tyler, The Creator", "spotify_track_uri": "spotify:track:xyz",
             "skipped": False, "shuffle": True, "platform": "ios", "conn_country": "US",
             "reason_start": "clickrow", "reason_end": "trackdone", "offline": False, "incognito_mode": False,
             "ip_addr": "203.0.113.9", "user_agent_decrypted": "secret-ish"},
            {"ts": "2026-01-01T12:05:00Z", "ms_played": 5_000, "master_metadata_track_name": "Skip", "skipped": True},
            {"ts": "2026-01-01T12:09:00Z", "ms_played": 600_000, "master_metadata_track_name": None,
             "episode_name": "Podcast"},
            {"ts": "2026-01-01T12:10:00Z", "ms_played": 0, "master_metadata_track_name": "Zero"},
        ]
        plays = history.parse_extended_history(entries)
        self.assertEqual([p["track_name"] for p in plays], ["Keep", "Skip"])
        keep = plays[0]
        self.assertEqual(keep["played_at"], datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))
        self.assertEqual((keep["track_id"], keep["primary_artist"]), ("xyz", "Tyler, The Creator"))
        self.assertEqual((keep["shuffle"], keep["platform"], keep["reason_end"]), (True, "ios", "trackdone"))
        self.assertNotIn("ip_addr", keep)
        self.assertNotIn("secret-ish", repr(plays))
        self.assertTrue(plays[1]["skipped"])


class ImportMergeTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_imported_plays_replace_matching_collected_plays_only(self):
        t = datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
        history.insert_plays(self.settings, "u1", [
            play(t + timedelta(minutes=3), name="X"),            # end-of-play timestamp of the imported X
            play(t + timedelta(minutes=10), name="Y"),            # no import covers this: keep
            play(t + timedelta(minutes=3, seconds=5), name="Z"),  # same time, different song: keep
        ])
        imported = [play(t, name="x ", ms=180_000, source="import")]
        self.assertEqual(history.remove_recent_duplicates(self.settings, "u1", imported), 1)
        history.insert_plays(self.settings, "u1", imported)
        names = sorted((p["track_name"], p["source"]) for p in history.fetch_plays(self.settings, "u1"))
        self.assertEqual(names, [("Y", "recent"), ("Z", "recent"), ("x ", "import")])

    def test_old_table_gains_new_columns(self):
        tmp = tempfile.mkdtemp()
        env = {"APP_ENV": "development", "DATABASE_URL": f"sqlite:///{tmp}/old.db"}
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()
        history._execute(settings, "CREATE TABLE plays (spotify_user_id TEXT NOT NULL, played_at TEXT NOT NULL,"
                         " track_id TEXT, track_name TEXT NOT NULL, artist_name TEXT NOT NULL, album_name TEXT,"
                         " ms_played INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY (spotify_user_id, played_at))")
        history.init_history(settings)
        columns = {row[1] for row in history._execute(settings, "PRAGMA table_info(plays)", fetch=True)}
        self.assertTrue({"primary_artist", "skipped", "platform", "context_uri"} <= columns)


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

    def test_skips_add_minutes_not_plays_and_commas_stay_in_artist_names(self):
        now = datetime(2026, 11, 28, 22, 0, tzinfo=NY)
        plays = [
            play(datetime(2026, 11, 28, 20, 0, tzinfo=NY), name="Song", artist="Tyler, The Creator", source="import"),
            play(datetime(2026, 11, 28, 20, 5, tzinfo=NY), name="Skipped", artist="Other", ms=6_000, source="import"),
        ]
        stats = history.compute_listening_stats(plays, NY, now, days=7)
        self.assertEqual(stats["totals"]["today_minutes"], 3.1)
        self.assertEqual(stats["totals"]["week_plays"], 1)
        self.assertEqual(stats["top_artists"][0]["name"], "Tyler, The Creator")
        self.assertFalse(stats["minutes_are_estimates"])

    def test_daily_average_uses_tracked_days_and_long_ranges_bucket(self):
        now = datetime(2026, 11, 28, 22, 0, tzinfo=NY)
        recent = [play(datetime(2026, 11, 27, 20, 0, tzinfo=NY), ms=600_000),
                  play(datetime(2026, 11, 28, 20, 0, tzinfo=NY), ms=600_000)]
        stats = history.compute_listening_stats(recent, NY, now, days=30)
        self.assertEqual(stats["totals"]["tracked_days"], 2)
        self.assertEqual(stats["totals"]["daily_average_minutes"], 10.0)
        self.assertEqual(stats["granularity"], "day")
        lifetime = recent + [play(datetime(2019, 3, 5, 9, 0, tzinfo=NY), name="Old", ms=240_000, source="import")]
        all_time = history.compute_listening_stats(lifetime, NY, now, days=0)
        self.assertEqual(all_time["granularity"], "month")
        self.assertEqual(all_time["daily"][0]["date"], "2019-03-01")
        self.assertEqual(all_time["totals"]["window_plays"], 3)
        year = history.compute_listening_stats(lifetime, NY, now, days=365)
        self.assertEqual(year["granularity"], "week")
        self.assertEqual(year["totals"]["window_plays"], 2)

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
