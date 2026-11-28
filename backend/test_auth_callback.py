import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = tempfile.mkdtemp()
_ENV = {
    "APP_ENV": "development",
    "SPOTIPY_CLIENT_ID": "client-id",
    "SPOTIPY_CLIENT_SECRET": "client-secret",
    "SPOTIPY_REDIRECT_URI": "http://127.0.0.1:8000/auth/callback",
    "DATABASE_URL": f"sqlite:///{_TMP}/test.db",
    "APP_SECRET_KEY": secrets.token_urlsafe(32),
    "FRONTEND_URL": "http://localhost:5173",
}

with patch.dict(os.environ, _ENV, clear=True):
    from fastapi.testclient import TestClient

    from backend import main
    from backend.security import make_state


def _status_error(status: int, body: dict, url: str = "https://accounts.spotify.com/api/token") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError("failed", request=request, response=response)


class AuthCallbackErrorTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.state = make_state(main.settings, {"return_to": "http://localhost:5173/"})

    def callback(self):
        return self.client.get(
            "/auth/callback", params={"code": "abc", "state": self.state}, follow_redirects=False
        )

    def test_token_exchange_error_reports_spotify_code(self):
        exc = _status_error(400, {"error": "invalid_client", "error_description": "Invalid client secret"})
        with patch.object(main, "exchange_code_for_tokens", side_effect=exc), self.assertLogs("uvicorn.error", "WARNING") as logs:
            resp = self.callback()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "http://localhost:5173/?login_error=spotify_http_400_invalid_client")
        self.assertNotIn("Invalid client secret", "".join(logs.output))

    def test_web_api_403_keeps_forbidden_label_and_adds_message(self):
        exc = _status_error(403, {"error": {"status": 403, "message": "User not registered in the Developer Dashboard"}},
                            url="https://api.spotify.com/v1/me")
        with patch.object(main, "exchange_code_for_tokens", return_value={}), patch.object(
            main, "store_login_tokens", side_effect=exc
        ), self.assertLogs("uvicorn.error", "WARNING"):
            resp = self.callback()
        self.assertIn(
            "login_error=spotify_forbidden_user_or_app_mode_user_not_registered_in_the_developer_dashboard",
            resp.headers["location"],
        )

    def test_unexpected_error_logs_type_only(self):
        with patch.object(main, "exchange_code_for_tokens", return_value={}), patch.object(
            main, "store_login_tokens", side_effect=RuntimeError("secret-ish detail")
        ), self.assertLogs("uvicorn.error", "WARNING") as logs:
            resp = self.callback()
        self.assertIn("login_error=spotify_auth_failed", resp.headers["location"])
        self.assertIn("RuntimeError", "".join(logs.output))
        self.assertNotIn("secret-ish detail", "".join(logs.output))


class TokenRefreshTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timedelta, timezone
        from backend import db, spotify_auth
        self.db, self.auth = db, spotify_auth
        db.init_db(main.settings)
        self.soon = datetime.now(timezone.utc) + timedelta(minutes=2)  # inside the 5-minute skew
        db.upsert_tokens(main.settings, "tok-user", "T", "old-access", "refresh-1", self.soon, "h")

    def test_refresh_happens_before_expiry_and_keeps_refresh_token(self):
        with patch.object(self.auth, "refresh_access_token", return_value={"access_token": "new-access", "expires_in": 3600}) as refresh:
            self.auth.get_spotify_client_for_user(main.settings, "tok-user")
        refresh.assert_called_once()
        row = self.db.get_tokens(main.settings, "tok-user")
        self.assertEqual((row["access_token"], row["refresh_token"]), ("new-access", "refresh-1"))

    def test_invalid_grant_requires_reconnect(self):
        err = _status_error(400, {"error": "invalid_grant"})
        with patch.object(self.auth, "refresh_access_token", side_effect=err), self.assertRaises(self.auth.ReconnectRequired):
            self.auth.get_spotify_client_for_user(main.settings, "tok-user")

    def test_refresh_finishing_after_account_deletion_does_not_recreate_it(self):
        def refresh_then_account_gone(settings, refresh_token):
            self.db.delete_tokens(main.settings, "tok-user")  # DELETE /me/data lands mid-refresh
            return {"access_token": "new-access", "expires_in": 3600}

        with patch.object(self.auth, "refresh_access_token", side_effect=refresh_then_account_gone), \
                self.assertRaises(self.auth.ReconnectRequired):
            self.auth.get_spotify_client_for_user(main.settings, "tok-user")
        self.assertIsNone(self.db.get_tokens(main.settings, "tok-user"))

    def test_sign_in_records_authorization_time(self):
        self.db.mark_authorized(main.settings, "tok-user")
        self.assertIsNotNone(self.db.get_authorized_at(main.settings, "tok-user"))


class ErrorLayerTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def get(self, side_effect):
        with patch.object(main, "_current_user_id", return_value="u1"), patch.object(
            main, "get_spotify_client_for_user", side_effect=side_effect
        ):
            return self.client.get("/stats/overview", headers={"Origin": "http://localhost:5173"})

    def test_expired_grant_returns_reconnect_json_with_cors(self):
        resp = self.get(main.ReconnectRequired("expired"))
        self.assertEqual(resp.status_code, 401)
        self.assertTrue(resp.json()["reconnect_required"])
        self.assertEqual(resp.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_spotify_rate_limit_maps_to_429(self):
        from spotipy.exceptions import SpotifyException
        resp = self.get(SpotifyException(429, -1, "rate", headers={"Retry-After": "7"}))
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.headers.get("retry-after"), "7")

    def test_unexpected_error_is_json_500_with_cors(self):
        with self.assertLogs("uvicorn.error", "WARNING"):
            resp = self.get(RuntimeError("boom"))
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {"detail": "Internal server error."})
        self.assertEqual(resp.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_overwrite_guard_returns_409_with_details(self):
        with patch.object(main, "_current_user_id", return_value="u1"), patch.object(
            main, "get_spotify_client_for_user", return_value=(object(), {})
        ), patch.object(main, "run_liked_add", side_effect=main.OverwriteConfirmationRequired("Liked Songs Mirror", "Gym", 40)):
            resp = self.client.post("/run/liked", json={"target_playlist_id": "g"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["playlist_name"], "Gym")
        self.assertTrue(resp.json()["confirm_required"])


class HistoryEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)  # startup creates tables in the temp SQLite DB
        self.client.__enter__()
        main._last_collect_all = 0.0
        main._last_collect_user.clear()

    def tearDown(self):
        self.client.__exit__(None, None, None)

    def test_internal_collect_runs_then_throttles(self):
        with patch.object(main, "list_user_ids", return_value=["u1", "u2"]), patch.object(
            main, "collect_recent_plays", return_value=3
        ) as collect:
            first = self.client.post("/internal/collect").json()
            second = self.client.post("/internal/collect").json()
        self.assertEqual(first, {"ok": True, "status": "collected"})
        self.assertEqual(second, {"ok": True, "status": "skipped"})
        self.assertEqual(collect.call_count, 2)

    def test_collect_stops_calling_spotify_once_rate_limited(self):
        from backend import budget

        def collect_and_hit_quota(settings, user_id):
            budget._blocked_until = 9e12  # the first user's call hit a long 429
            return 1

        with patch.object(main, "list_user_ids", return_value=["u1", "u2", "u3"]), patch.object(
            main, "collect_recent_plays", side_effect=collect_and_hit_quota
        ) as collect, patch.object(main, "_snapshot_user", return_value=0):
            self.client.post("/internal/collect")
        budget.reset_for_tests()
        self.assertEqual(collect.call_count, 1)

    def test_collect_failure_for_one_user_does_not_break_run(self):
        with patch.object(main, "list_user_ids", return_value=["bad", "good"]), patch.object(
            main, "collect_recent_plays", side_effect=[RuntimeError("revoked"), 2]
        ), self.assertLogs("uvicorn.error", "WARNING"):
            resp = self.client.post("/internal/collect")
        self.assertEqual(resp.status_code, 200)

    def test_listening_and_import_require_session(self):
        self.assertEqual(self.client.get("/stats/listening").status_code, 401)
        self.assertEqual(self.client.post("/import/streaming-history", json={"entries": []}).status_code, 401)

    def test_import_and_listening_for_signed_in_user(self):
        entries = [{"ts": "2026-11-01T12:03:00Z", "ms_played": 180_000, "master_metadata_track_name": "Song",
                    "master_metadata_album_artist_name": "Artist"}]
        with patch.object(main, "_current_user_id", return_value="u9"), patch.object(
            main, "collect_recent_plays", return_value=0
        ):
            imported = self.client.post("/import/streaming-history", json={"entries": entries}).json()
            again = self.client.post("/import/streaming-history", json={"entries": entries}).json()
            stats = self.client.get("/stats/listening", params={"days": 400, "tz": "America/Chicago"}).json()
        self.assertEqual(imported["inserted"], 1)
        self.assertEqual(imported["music_plays"], 1)
        self.assertEqual(again["inserted"], 0)
        self.assertEqual(stats["data"]["days"], 400)
        self.assertEqual(stats["data"]["timezone"], "America/Chicago")
        self.assertEqual(stats["data"]["stored_plays"], {"import": 1})
        self.assertFalse(stats["data"]["minutes_are_estimates"])


if __name__ == "__main__":
    unittest.main()
