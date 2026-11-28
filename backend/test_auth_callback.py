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


if __name__ == "__main__":
    unittest.main()
