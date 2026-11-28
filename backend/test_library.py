import os
import secrets
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import library
from backend.config import Settings

NOW = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)


def make_settings() -> Settings:
    tmp = tempfile.mkdtemp()
    env = {"APP_ENV": "development", "DATABASE_URL": f"sqlite:///{tmp}/lib.db", "APP_SECRET_KEY": secrets.token_urlsafe(32)}
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
    library.init_library(settings)
    from backend import db
    db.init_db(settings)
    db.upsert_tokens(settings, "u", "U", "a", "r", datetime(2030, 1, 1, tzinfo=timezone.utc), "h")
    return settings


def saved(track_id, added, release="2020-05-01", precision="day", artist="Artist", name=None):
    return {
        "added_at": added,
        "track": {
            "id": track_id, "name": name or f"Song {track_id}", "duration_ms": 200_000, "explicit": False,
            "external_ids": {"isrc": f"ISRC{track_id}"},
            "artists": [{"id": f"id-{artist}", "name": artist}],
            "album": {"id": "al", "name": "Album", "release_date": release, "release_date_precision": precision,
                      "images": [{"url": "big"}, {"url": "small"}]},
        },
    }


class FakeLibrary:
    """Pages over a list of saved items, newest first, like GET /me/tracks."""

    def __init__(self, items, reported_total=None):
        self.items, self.reported_total, self.calls = items, reported_total, 0

    def current_user_saved_tracks(self, limit=50, offset=0):
        self.calls += 1
        page = self.items[offset:offset + limit]
        nxt = "more" if offset + limit < len(self.items) else None
        return {"items": page, "total": self.reported_total if self.reported_total is not None else len(self.items), "next": nxt}


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()

    def test_full_scan_indexes_and_records_unlikes(self):
        items = [saved(f"t{i}", f"2026-11-{20 - (i % 10):02d}T10:00:00Z") for i in range(120)]
        result = library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        self.assertEqual((result["indexed"], result["added"], result["removed"]), (120, 120, 0))
        later = NOW + timedelta(days=1)
        result = library.full_scan(self.settings, FakeLibrary(items[1:]), "u", later)
        self.assertEqual(result["removed"], 1)
        removed = [r for r in library.liked_rows(self.settings, "u", include_removed=True) if r["removed_at"]]
        self.assertEqual([r["track_id"] for r in removed], ["t0"])
        # Re-liking brings it back.
        library.full_scan(self.settings, FakeLibrary(items), "u", later + timedelta(hours=1))
        self.assertEqual(len(library.liked_rows(self.settings, "u")), 120)

    def test_hourly_refresh_reads_one_page_until_a_full_scan_is_due(self):
        items = [saved(f"t{i}", "2026-11-01T10:00:00Z") for i in range(120)]
        fake = FakeLibrary(items)
        first = library.refresh_liked(self.settings, fake, "u", lambda calls: True, NOW)
        self.assertEqual(first["kind"], "full")  # empty index
        fake.calls = 0
        second = library.refresh_liked(self.settings, fake, "u", lambda calls: True, NOW + timedelta(hours=1))
        self.assertEqual((second["kind"], fake.calls), ("head", 1))
        # A new like at the top is picked up by the cheap refresh.
        fake.items = [saved("new", "2026-11-28T14:00:00Z")] + items
        third = library.refresh_liked(self.settings, fake, "u", lambda calls: True, NOW + timedelta(hours=2))
        self.assertEqual((third["kind"], third["added"]), ("head", 1))
        # Weekly full scan regardless.
        weekly = library.refresh_liked(self.settings, fake, "u", lambda calls: True, NOW + timedelta(days=8))
        self.assertEqual(weekly["kind"], "full")

    def test_unexplained_mismatch_does_not_rescan_every_hour(self):
        items = [saved(f"t{i}", "2026-11-01T10:00:00Z") for i in range(10)]
        fake = FakeLibrary(items, reported_total=12)  # Spotify counts 2 tracks it no longer returns
        self.assertEqual(library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW)["kind"], "full")
        status = library.ledger_status(self.settings, "u")
        self.assertEqual((status["unavailable"], status["count_matches"]), (2, False))
        self.assertIsNotNone(status["set_verified_at"])
        again = library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW + timedelta(hours=1))
        self.assertEqual(again["kind"], "head")

    def test_budget_veto_keeps_the_cheap_refresh(self):
        fake = FakeLibrary([saved("t1", "2026-11-01T10:00:00Z")])
        result = library.refresh_liked(self.settings, fake, "u", lambda calls: False, NOW)
        self.assertEqual(result["kind"], "head")

    def test_ledger_status_and_csv(self):
        items = [saved("t1", "2026-11-01T10:00:00Z", name='Quote "this", ok')]
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        status = library.ledger_status(self.settings, "u")
        self.assertTrue(status["count_matches"])
        self.assertIsNotNone(status["set_verified_at"])
        text = library.export_csv(library.liked_rows(self.settings, "u"))
        self.assertIn('"Quote ""this"", ok"', text)
        self.assertIn("https://open.spotify.com/track/t1", text)
        self.assertIn("ISRCt1", text)

    def test_csv_neutralizes_spreadsheet_formulas(self):
        items = [saved("t1", "2026-11-01T10:00:00Z", name='=HYPERLINK("http://x")', artist="@admin")]
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        text = library.export_csv(library.liked_rows(self.settings, "u"))
        self.assertIn("'=HYPERLINK", text)
        self.assertIn("'@admin", text)

    def test_delete_user_library(self):
        library.full_scan(self.settings, FakeLibrary([saved("t1", "2026-11-01T10:00:00Z")]), "u", NOW)
        self.assertEqual(library.delete_user_library(self.settings, "u"), 1)
        self.assertEqual(library.liked_rows(self.settings, "u", include_removed=True), [])


class ReviewRegressionTests(unittest.TestCase):
    """Regressions for the Increment B review findings."""

    def setUp(self):
        self.settings = make_settings()

    def library(self, n, start=0):
        return [saved(f"t{i}", "2026-11-01T10:00:00Z") for i in range(start, start + n)]

    def test_like_then_unlike_with_same_total_triggers_a_full_scan(self):
        items = self.library(200)
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        churned = [saved("n1", "2026-11-28T10:00:00Z"), saved("n2", "2026-11-28T10:01:00Z")] + \
            [it for it in items if it["track"]["id"] not in ("t100", "t150")]
        result = library.refresh_liked(self.settings, FakeLibrary(churned), "u", lambda c: True, NOW + timedelta(hours=1))
        self.assertEqual((result["kind"], result["removed"]), ("full", 2))
        active = {r["track_id"] for r in library.liked_rows(self.settings, "u")}
        self.assertNotIn("t100", active)
        self.assertIn("n1", active)

    def test_standing_gap_does_not_rescan_on_every_new_like(self):
        items = self.library(30)
        fake = FakeLibrary(items, reported_total=32)  # Spotify counts 2 songs it never returns
        library.full_scan(self.settings, fake, "u", NOW)
        fake.items = [saved("new", "2026-11-28T10:00:00Z")] + items
        fake.reported_total = 33
        result = library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW + timedelta(hours=1))
        self.assertEqual((result["kind"], result["added"]), ("head", 1))

    def test_unlike_during_a_scan_marks_nothing_removed(self):
        items = self.library(120)
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)

        class Shifting(FakeLibrary):
            def current_user_saved_tracks(self, limit=50, offset=0):
                page = super().current_user_saved_tracks(limit, offset)
                if offset == 0 and self.calls == 1:
                    self.items = [it for it in self.items if it["track"]["id"] != "t10"]  # unliked mid-scan
                return page

        result = library.full_scan(self.settings, Shifting(items), "u", NOW + timedelta(days=8))
        self.assertEqual((result["kind"], result["removed"]), ("partial", 0))
        self.assertEqual(len(library.liked_rows(self.settings, "u")), 120)
        self.assertIsNotNone(library.ledger_status(self.settings, "u")["set_verified_at"])  # from the first, stable scan

    def test_short_page_does_not_wipe_the_index(self):
        items = self.library(150)
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)

        class ShortPage(FakeLibrary):
            def current_user_saved_tracks(self, limit=50, offset=0):
                if offset == 100:
                    return {"items": [], "total": len(self.items), "next": None}
                return super().current_user_saved_tracks(limit, offset)

        result = library.full_scan(self.settings, ShortPage(items), "u", NOW + timedelta(days=8))
        self.assertEqual((result["kind"], result["removed"]), ("partial", 0))
        self.assertEqual(len(library.liked_rows(self.settings, "u")), 150)

    def test_partial_scan_is_retried_after_a_pause_not_every_hour(self):
        items = self.library(10)
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        library._latest_scan  # noqa: B018 - exercised below
        with patch.object(library, "full_scan", wraps=library.full_scan) as spy:
            # Record a partial attempt, then check the hourly job waits PARTIAL_RETRY_AFTER.
            history_rows = [it for it in items][:-1]
            fake = FakeLibrary(history_rows, reported_total=12)
            library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW + timedelta(hours=1))
            calls_after_first = spy.call_count
            library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW + timedelta(hours=2))
            self.assertEqual(spy.call_count, calls_after_first)

    def test_first_refresh_counts_every_song_as_added_and_reads_page_0_once_plus_reread(self):
        fake = FakeLibrary(self.library(120))
        result = library.refresh_liked(self.settings, fake, "u", lambda c: True, NOW)
        self.assertEqual((result["kind"], result["added"]), ("full", 120))
        self.assertEqual(fake.calls, 4)  # pages at 0, 50, 100 plus the stability re-read of page 0

    def test_refresh_racing_account_deletion_recreates_nothing(self):
        from backend import db

        class DeletesAccount(FakeLibrary):
            def current_user_saved_tracks(self, limit=50, offset=0):
                db.delete_tokens(self_settings, "u")  # DELETE /me/data lands mid-refresh
                return super().current_user_saved_tracks(limit, offset)

        self_settings = self.settings
        result = library.refresh_liked(self.settings, DeletesAccount(self.library(5)), "u", lambda c: True, NOW)
        self.assertEqual(result["kind"], "skipped")
        self.assertEqual(library.liked_rows(self.settings, "u", include_removed=True), [])

    def test_head_rows_are_pruned_and_scans_export(self):
        items = self.library(5)
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        for d in (1, 2, 4):
            library.refresh_liked(self.settings, FakeLibrary(items), "u", lambda c: False, NOW + timedelta(days=d))
        kinds = [s["kind"] for s in library.iter_scans(self.settings, "u")]
        self.assertEqual(kinds.count("head"), 2)  # the day-1 row is older than 2 days on day 4 and is pruned
        self.assertIn("full", kinds)

    def test_csv_neutralizes_all_formula_prefixes(self):
        items = [saved("p", "2026-11-01T10:00:00Z", name="+44", artist="-Interlude-"),
                 saved("q", "2026-11-01T10:00:00Z", name="\tTabbed", artist="ok")]
        library.full_scan(self.settings, FakeLibrary(items), "u", NOW)
        text = library.export_csv(library.liked_rows(self.settings, "u"))
        self.assertIn("'+44", text)
        self.assertIn("'-Interlude-", text)
        self.assertIn("'\tTabbed", text)


class AccountGuardTests(unittest.TestCase):
    def test_scan_writes_nothing_for_a_deleted_account(self):
        settings = make_settings()
        result = library.full_scan(settings, FakeLibrary([saved("t1", "2026-11-01T10:00:00Z")]), "deleted", NOW)
        self.assertEqual(result["kind"], "skipped")
        self.assertEqual(library.liked_rows(settings, "deleted", include_removed=True), [])


class TimelineTests(unittest.TestCase):
    def rows(self, specs):
        out = []
        for i, (added, release, precision) in enumerate(specs):
            parsed = library.parse_saved_item(saved(f"t{i}", added, release, precision, artist="A" if i % 2 else "B"), i)
            parsed["removed_at"] = None
            out.append(parsed)
        return out

    def test_growth_decades_lag_capsules(self):
        rows = self.rows([
            ("2024-11-28T12:00:00Z", "2024-11-25", "day"),   # release week, capsule 2 years ago
            ("2025-01-10T12:00:00Z", "1999", "year"),        # 20+ years later
            ("2026-11-20T12:00:00Z", "2026-10-25", "day"),   # within a month
            ("2026-11-21T12:00:00Z", "2016-06-01", "day"),   # 5-20 years
        ])
        t = library.compute_timeline(rows, date(2026, 11, 28))
        self.assertEqual(t["total"], 4)
        self.assertEqual(t["growth"][0], {"month": "2024-11", "added": 1, "total": 1})
        self.assertEqual(t["growth"][-1]["total"], 4)
        self.assertEqual({d["decade"]: d["count"] for d in t["decades"]}, {"1990s": 1, "2010s": 1, "2020s": 2})
        buckets = {b["label"]: b["count"] for b in t["save_lag"]["buckets"]}
        # The year-only "1999" release is left out of save timing (its exact day is unknown).
        self.assertEqual((buckets["Release week"], buckets["Within a month"], buckets["20+ years later"], buckets["5-20 years later"]),
                         (1, 1, 0, 1))
        self.assertEqual(t["save_lag"]["sample"], 3)
        self.assertEqual([c["years_ago"] for c in t["time_capsules"]], [2])
        self.assertEqual(t["oldest_release"]["release_date"], "1999")
        self.assertEqual(t["added_30d"], 2)
        self.assertEqual(t["median_release_year"], 2020)

    def test_presaves_and_bad_dates_are_ignored_in_lag(self):
        rows = self.rows([("2026-01-01T00:00:00Z", "2026-03-01", "day"), ("2026-01-01T00:00:00Z", "0000", "year")])
        t = library.compute_timeline(rows, date(2026, 11, 28))
        self.assertEqual(t["save_lag"]["sample"], 0)
        self.assertEqual(t["decades"], [{"decade": "2020s", "count": 1}])

    def test_empty(self):
        t = library.compute_timeline([], date(2026, 11, 28))
        self.assertEqual((t["total"], t["growth"], t["median_release_year"]), (0, [], None))


if __name__ == "__main__":
    unittest.main()


class LikedEndpointTests(unittest.TestCase):
    def setUp(self):
        from backend import test_auth_callback  # noqa: F401  (imports the app under a test environment)
        from backend import db, main
        from fastapi.testclient import TestClient
        self.main, self.db = main, db
        self.client = TestClient(main.app)
        self.client.__enter__()
        db.upsert_tokens(main.settings, "liked-user", "L", "a", "r", datetime(2030, 1, 1, tzinfo=timezone.utc), "h")
        library.delete_user_library(main.settings, "liked-user")  # tests share one database
        main._last_liked_refresh.clear()
        self.fake = FakeLibrary([saved("t1", "2025-11-28T10:00:00Z"), saved("t2", "2026-11-01T10:00:00Z", release="1999", precision="year")])
        self.user = patch.object(main, "_current_user_id", return_value="liked-user")
        self.client_patch = patch.object(main, "get_spotify_client_for_user", return_value=(self.fake, {}))
        self.user.start()
        self.client_patch.start()

    def tearDown(self):
        self.user.stop()
        self.client_patch.stop()
        self.client.__exit__(None, None, None)

    def test_manual_refresh_respects_the_daily_full_scan_limit(self):
        with patch.object(self.main, "MANUAL_FULL_SCANS_PER_DAY", 0):
            result = self.client.post("/library/liked/refresh").json()["data"]
        self.assertEqual(result["kind"], "head")

    def test_refresh_timeline_and_backup(self):
        first = self.client.post("/library/liked/refresh").json()["data"]
        self.assertEqual((first["kind"], first["indexed"]), ("full", 2))
        self.assertEqual(self.client.post("/library/liked/refresh").status_code, 429)  # throttled
        timeline = self.client.get("/library/liked/timeline", params={"tz": "America/New_York"}).json()["data"]
        self.assertEqual(timeline["total"], 2)
        self.assertTrue(timeline["ledger"]["count_matches"])
        csv_resp = self.client.get("/library/liked/export.csv")
        self.assertIn("attachment", csv_resp.headers["content-disposition"])
        self.assertEqual(csv_resp.text.count("open.spotify.com/track/"), 2)
        export_lines = self.client.get("/me/export").text.splitlines()
        self.assertEqual(len([line for line in export_lines if '"liked_song"' in line]), 2)
        self.assertTrue(any('"liked_scan"' in line for line in export_lines))
        deleted = self.client.delete("/me/data").json()
        self.assertEqual(deleted["liked_deleted"], 2)

    def test_hourly_run_refreshes_liked_songs(self):
        with patch.object(self.main, "list_user_ids", return_value=["liked-user"]), \
                patch.object(self.main, "collect_recent_plays", return_value=0), \
                patch.object(self.main, "_snapshot_user", return_value=0):
            self.main._last_collect_all = 0.0
            self.client.post("/internal/collect")
        self.assertEqual(len(library.liked_rows(self.main.settings, "liked-user")), 2)
