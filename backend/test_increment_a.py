import json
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

from backend import budget, history, snapshots, tasks
from backend.config import Settings


def make_settings() -> Settings:
    tmp = tempfile.mkdtemp()
    env = {"APP_ENV": "development", "DATABASE_URL": f"sqlite:///{tmp}/a.db", "APP_SECRET_KEY": secrets.token_urlsafe(32)}
    with patch.dict(os.environ, env, clear=True):
        settings = Settings()
    history.init_history(settings)
    snapshots.init_snapshots(settings)
    return settings


class FakeResponse:
    def __init__(self, url, status=200, headers=None, text=""):
        self.url, self.status_code, self.headers, self.text = url, status, headers or {}, text


class BudgetTests(unittest.TestCase):
    def setUp(self):
        budget.reset_for_tests()

    def test_endpoint_groups_hide_ids(self):
        self.assertEqual(budget.endpoint_group("https://api.spotify.com/v1/playlists/37i9dQZF1DXcBWIGoYBM5M/tracks?limit=50"),
                         "playlists/:id/tracks")
        self.assertEqual(budget.endpoint_group("https://api.spotify.com/v1/me/player/recently-played"), "me/player/recently-played")
        # User IDs and odd-length IDs are masked too, so usage never exposes them.
        self.assertEqual(budget.endpoint_group("https://api.spotify.com/v1/users/victimuser/playlists"), "users/:id/playlists")
        self.assertEqual(budget.endpoint_group("https://api.spotify.com/v1/artists/abc123xyz/albums"), "artists/:id/albums")

    def test_counts_calls_and_blocks_on_quota(self):
        budget.record_response(FakeResponse("https://api.spotify.com/v1/me"))
        budget.record_response(FakeResponse("https://accounts.spotify.com/api/token"))  # not the Web API
        self.assertEqual(budget.calls_today(), 1)
        self.assertTrue(budget.can_spend(10))
        budget.record_response(FakeResponse("https://api.spotify.com/v1/me/top/artists", 429, {"Retry-After": "5"},
                                            '{"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}}'))
        self.assertTrue(budget.blocked())
        self.assertFalse(budget.can_spend(1))
        self.assertEqual(budget.usage()["rate_limited"], 1)

    def test_short_retry_after_does_not_block(self):
        budget.record_response(FakeResponse("https://api.spotify.com/v1/me", 429, {"Retry-After": "2"}, "{}"))
        self.assertFalse(budget.blocked())

    def test_cap_limits_background_work(self):
        with patch.object(budget, "DAILY_BACKGROUND_CAP", 3):
            for _ in range(3):
                budget.record_response(FakeResponse("https://api.spotify.com/v1/me"))
            self.assertFalse(budget.can_spend(1))

    def test_shared_session_retries_5xx_but_not_429(self):
        session = budget.session()
        retry = session.get_adapter("https://api.spotify.com").max_retries
        self.assertIn(503, retry.status_forcelist)
        self.assertNotIn(429, retry.status_forcelist)
        self.assertFalse(retry.respect_retry_after_header)
        self.assertIn(budget.record_response, session.hooks["response"])
        session.close()  # spotipy's __del__ does this; the shared session must survive it
        self.assertIs(budget.session(), session)

    def test_transient_503_is_retried_and_429_is_not(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        hits = {"/flaky": 0, "/limited": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                hits[self.path] += 1
                if self.path == "/flaky" and hits[self.path] == 1:
                    self.send_response(503)
                elif self.path == "/limited":
                    self.send_response(429)
                    self.send_header("Retry-After", "3600")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with patch("urllib3.util.retry.Retry.sleep", lambda *a, **k: None):
                self.assertEqual(budget.session().get(base + "/flaky", timeout=5).status_code, 200)
                self.assertEqual(budget.session().get(base + "/limited", timeout=5).status_code, 429)
        finally:
            server.shutdown()
        self.assertEqual(hits, {"/flaky": 2, "/limited": 1})

    def test_block_and_counts_survive_a_restart(self):
        settings = make_settings()
        budget.init_store(settings)
        budget.record_response(FakeResponse("https://api.spotify.com/v1/me"))
        budget.record_response(FakeResponse("https://api.spotify.com/v1/me/top/artists", 429, {"Retry-After": "900"}, "{}"))
        self.assertTrue(budget.has_pending())
        budget.flush(settings)
        self.assertFalse(budget.has_pending())
        budget.reset_for_tests()  # a cold start on Render
        self.assertFalse(budget.blocked())
        budget.load(settings)
        self.assertTrue(budget.blocked())
        self.assertEqual(budget.calls_today(), 2)


def artist(i):
    return {"id": f"a{i}", "name": f"Artist {i}", "images": [{"url": f"big{i}"}, {"url": f"small{i}"}]}


def track(i):
    return {"id": f"t{i}", "name": f"Track {i}", "artists": [{"name": f"Artist {i}"}], "album": {"images": [{"url": f"art{i}"}]}}


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        from backend import db
        self.settings = make_settings()
        db.init_db(self.settings)
        db.upsert_tokens(self.settings, "u", "U", "a", "r", datetime(2030, 1, 1, tzinfo=timezone.utc), "h")

    def test_snapshot_is_dropped_if_the_account_was_deleted_meanwhile(self):
        self.assertEqual(snapshots.take_snapshot(self.settings, self.fake_sp([1]), "deleted-user", date(2026, 11, 28)), 0)
        self.assertFalse(snapshots.snapshot_taken(self.settings, "deleted-user", date(2026, 11, 28)))

    def fake_sp(self, order):
        sp = MagicMock()
        sp.current_user_top_artists.side_effect = lambda time_range, limit: {"items": [artist(i) for i in order]}
        sp.current_user_top_tracks.side_effect = lambda time_range, limit: {"items": [track(i) for i in order]}
        return sp

    def test_snapshot_once_per_day_with_movement(self):
        week_ago, today = date(2026, 11, 21), date(2026, 11, 28)
        self.assertEqual(snapshots.take_snapshot(self.settings, self.fake_sp([1, 2, 3]), "u", week_ago), 6)
        snapshots.take_snapshot(self.settings, self.fake_sp([3, 1, 4]), "u", today)
        self.assertTrue(snapshots.snapshot_taken(self.settings, "u", today))
        self.assertFalse(snapshots.snapshot_taken(self.settings, "u", date(2026, 11, 29)))
        with patch.object(snapshots, "datetime") as fake_dt:
            fake_dt.now.return_value = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
            hist = snapshots.top_history(self.settings, "u", "artists", "short_term", days=30, limit=2)
        self.assertEqual(hist["dates"], ["2026-11-21", "2026-11-28"])
        self.assertEqual([s["name"] for s in hist["series"]], ["Artist 3", "Artist 1"])
        self.assertEqual(hist["series"][0]["ranks"], [3, 1])
        self.assertEqual(hist["series"][0]["image_url"], "small3")
        moves = {m["id"]: m for m in hist["movement"]}
        self.assertEqual(moves["a3"]["change"], 2)
        self.assertEqual(moves["a1"]["change"], -1)
        self.assertTrue(moves["a4"]["is_new"])

    def test_track_meta_keeps_artists_and_storage_is_ids_only(self):
        snapshots.take_snapshot(self.settings, self.fake_sp([7]), "u", date(2026, 11, 28))
        rows = history._execute(self.settings, "SELECT item_ids FROM top_snapshots WHERE entity = 'tracks'", fetch=True)
        self.assertEqual(json.loads(rows[0][0]), ["t7"])
        meta = snapshots._load_meta(self.settings, "tracks", ["t7"])
        self.assertEqual(meta["t7"]["subtitle"], "Artist 7")

    def test_empty_history(self):
        hist = snapshots.top_history(self.settings, "nobody", "tracks", "long_term")
        self.assertEqual((hist["dates"], hist["series"]), ([], []))


def play(name, artist, ms=200_000, source="import", skipped=False, when=None, album="LP", track_id=None):
    when = when or datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    return {"played_at": when, "track_id": track_id, "track_name": name, "artist_name": artist, "primary_artist": artist,
            "album_name": album, "ms_played": ms, "source": source, "skipped": skipped}


class PlayTableTests(unittest.TestCase):
    def setUp(self):
        self.settings = make_settings()
        self.t0 = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)

    def load(self, specs):
        plays = []
        for i, spec in enumerate(specs):
            spec = dict(spec)
            spec.setdefault("when", self.t0 + timedelta(minutes=i))
            plays.append(play(**spec))
        history.insert_plays(self.settings, "u", plays)

    def table(self, **kw):
        return history.query_play_table(self.settings, "u", **kw)

    def test_counts_minutes_and_skip_rates(self):
        self.load([{"name": "A", "artist": "X"}] * 6 + [{"name": "A", "artist": "X", "ms": 4_000}] * 2
                  + [{"name": "B", "artist": "Y", "skipped": True}] + [{"name": "C", "artist": "Y", "source": "recent"}])
        t = self.table(group="track")
        top = t["rows"][0]
        self.assertEqual((top["name"], top["plays"], top["skips"], top["skip_sample"]), ("A", 6, 2, 8))
        self.assertEqual(top["skip_rate"], 0.25)
        c = next(r for r in t["rows"] if r["name"] == "C")
        self.assertIsNone(c["skip_rate"])  # collected plays carry no skip data
        self.assertEqual(t["total_items"], 3)

    def test_groups_sorting_search_and_limit(self):
        self.load([{"name": "A", "artist": "X"}] * 3 + [{"name": "B", "artist": "Y", "ms": 900_000}]
                  + [{"name": "Z", "artist": "Y", "album": "Other"}] * 6)
        self.assertEqual([r["name"] for r in self.table(group="artist")["rows"]], ["Y", "X"])
        self.assertEqual(self.table(sort="minutes")["rows"][0]["name"], "Z")
        albums = self.table(group="album")["rows"]
        self.assertEqual({(r["name"], r["artist"]) for r in albums}, {("LP", "X"), ("LP", "Y"), ("Other", "Y")})
        self.assertEqual([r["name"] for r in self.table(q="  z ")["rows"]], ["Z"])
        self.assertEqual([r["name"] for r in self.table(q="100%_")["rows"]], [])  # LIKE wildcards are literal
        limited = self.table(limit=1)
        self.assertEqual((len(limited["rows"]), limited["total_items"]), (1, 3))

    def test_artist_search_matches_artist_not_song(self):
        self.load([{"name": "Yesterday", "artist": "Beatles"}, {"name": "Other", "artist": "Yes"}])
        self.assertEqual([r["name"] for r in self.table(group="artist", q="yes")["rows"]], ["Yes"])

    def test_skip_rate_sort_puts_tiny_samples_last(self):
        self.load([{"name": "One", "artist": "X", "skipped": True}] + [{"name": "Many", "artist": "Y"}] * 4
                  + [{"name": "Many", "artist": "Y", "skipped": True}] * 2)
        self.assertEqual([r["name"] for r in self.table(sort="skip_rate")["rows"]], ["Many", "One"])

    def test_window(self):
        self.load([{"name": "Old", "artist": "X", "when": self.t0 - timedelta(days=60)}, {"name": "New", "artist": "X"}])
        rows = self.table(since=self.t0 - timedelta(days=30))["rows"]
        self.assertEqual([r["name"] for r in rows], ["New"])


class CollectorTests(unittest.TestCase):
    def test_collect_after_import_does_not_double_count(self):
        settings = make_settings()
        from backend import db
        db.init_db(settings)
        db.upsert_tokens(settings, "u", "U", "a", "r", datetime(2030, 1, 1, tzinfo=timezone.utc), "h")
        start = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
        recent_items = [
            {"played_at": (start + timedelta(minutes=4 * i + 3)).isoformat(),
             "track": {"id": f"t{i}", "name": f"Song {i}", "duration_ms": 200_000, "artists": [{"name": "A"}], "album": {}}}
            for i in range(5)
        ]
        sp = MagicMock()
        sp.current_user_recently_played.return_value = {"items": recent_items}
        with patch.object(history, "get_spotify_client_for_user", return_value=(sp, {})):
            self.assertEqual(history.collect_recent_plays(settings, "u"), 5)
            imported = [play(f"Song {i}", "A", ms=180_000, when=start + timedelta(minutes=4 * i)) for i in range(3)]
            self.assertEqual(history.remove_recent_duplicates(settings, "u", imported), 3)
            history.insert_plays(settings, "u", imported)
            # The next hourly run re-reads the same 50 plays: the 3 imported listens must not come back.
            self.assertEqual(history.collect_recent_plays(settings, "u"), 0)
        self.assertEqual(history.count_plays(settings, "u"), {"import": 3, "recent": 2})

    def test_collector_writes_nothing_after_account_deletion(self):
        settings = make_settings()
        from backend import db
        db.init_db(settings)  # token table exists, but this user has no row (deleted)
        sp = MagicMock()
        sp.current_user_recently_played.return_value = {"items": [
            {"played_at": "2026-11-28T20:00:00Z", "track": {"id": "t", "name": "S", "duration_ms": 1000, "artists": [], "album": {}}}]}
        with patch.object(history, "get_spotify_client_for_user", return_value=(sp, {})):
            self.assertEqual(history.collect_recent_plays(settings, "gone"), 0)
        self.assertEqual(history.fetch_plays(settings, "gone"), [])

    def test_collector_reads_latest_50_without_cursor(self):
        settings = make_settings()
        from backend import db
        db.init_db(settings)
        sp = MagicMock()
        sp.current_user_recently_played.return_value = {"items": []}
        with patch.object(history, "get_spotify_client_for_user", return_value=(sp, {})):
            history.collect_recent_plays(settings, "u")
        sp.current_user_recently_played.assert_called_once_with(limit=50)


class GenreScanTests(unittest.TestCase):
    def test_one_vault_read_serves_track_and_artist_ids(self):
        tasks._CACHE.clear()
        sp = MagicMock()
        sp.current_user_playlists.return_value = {
            "items": [{"id": "v", "name": "_vaulted", "description": "[spotipy:vaulted_add]", "owner": {"id": "me"}}], "next": None}
        sp.playlist_tracks.return_value = {"items": [{"track": {"id": "t1", "artists": [{"id": "a1"}, {"id": "a2"}]}},
                                                     {"track": {"id": None}}], "next": None}
        out = tasks._library_track_source(sp, "me")
        self.assertEqual((out["track_ids"], out["artist_ids"]), (["t1"], ["a1", "a2"]))
        self.assertIn("artists(id)", sp.playlist_tracks.call_args.kwargs["fields"])
        tasks._library_track_source(sp, "me")  # cached: the catalog card reuses it
        self.assertEqual(sp.playlist_tracks.call_count, 1)
        sp.tracks.assert_not_called()


def load_app():
    # test_auth_callback imports the app under a throwaway development environment.
    from backend import test_auth_callback  # noqa: F401
    from backend import main
    return main


class ExportThreadingTests(unittest.TestCase):
    def test_sqlite_export_can_resume_on_another_thread(self):
        import threading
        settings = make_settings()
        history.insert_plays(settings, "u", [play(f"S{i}", "A", when=datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(minutes=i))
                                             for i in range(3)])
        gen = history.iter_plays(settings, "u")
        first = next(gen)
        rest = []
        worker = threading.Thread(target=lambda: rest.extend(gen))
        worker.start()
        worker.join()
        self.assertEqual([first["track_name"]] + [r["track_name"] for r in rest], ["S0", "S1", "S2"])


class DataRightsEndpointTests(unittest.TestCase):
    def test_export_streams_and_delete_purges(self):
        from fastapi.testclient import TestClient
        main = load_app()
        with TestClient(main.app) as client, patch.object(main, "_current_user_id", return_value="dr-user"):
            history.insert_plays(main.settings, "dr-user", [{
                "played_at": datetime(2026, 11, 2, tzinfo=timezone.utc), "track_name": "S", "artist_name": "A",
                "ms_played": 100_000, "source": "import", "shuffle": True, "platform": "ios"}])
            resp = client.get("/me/export")
            lines = [json.loads(line) for line in resp.text.strip().splitlines()]
            self.assertEqual(lines[0]["type"], "account")
            self.assertEqual(lines[1]["type"], "play")
            self.assertIs(lines[1]["shuffle"], True)
            self.assertIn("attachment", resp.headers["content-disposition"])
            self.assertTrue(client.get("/stats/plays", params={"days": 1}).json()["data"]["has_skip_data"])
            deleted = client.delete("/me/data").json()
            self.assertEqual(deleted["plays_deleted"], 1)
            self.assertEqual(history.fetch_plays(main.settings, "dr-user"), [])

    def test_play_table_and_top_history_endpoints(self):
        from fastapi.testclient import TestClient
        main = load_app()
        with TestClient(main.app) as client, patch.object(main, "_current_user_id", return_value="pt-user"):
            self.assertEqual(client.get("/stats/plays", params={"group": "artist"}).json()["data"]["total_items"], 0)
            self.assertEqual(client.get("/stats/top-history", params={"entity": "nope"}).status_code, 400)
            self.assertEqual(client.get("/stats/top-history").json()["data"]["series"], [])
            self.assertIn("calls", client.get("/stats/api-usage").json()["data"])


if __name__ == "__main__":
    unittest.main()
