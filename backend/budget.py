"""Spotify Web API call ledger and background budget.

Spotify does not publish Development-mode quotas, and since July 2026 they are counted per
developer account across every client (the CLI scripts, this site and the hourly collector
share one bucket). This module counts every API response by endpoint, notices 429s, and lets
background jobs check a conservative daily budget so they never starve the play collector.

Render's free instance sleeps between hourly runs, so the day's counts and any rate-limit block
are persisted in the api_budget table (flushed after each request that called Spotify, and loaded
again on startup and before each collection).
"""

import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Background jobs (snapshots, library scans, enrichment) stop here; interactive requests and the
# play collector are never blocked by this cap, only by a Spotify rate-limit block.
DAILY_BACKGROUND_CAP = 1500
# A 429 asking us to wait longer than this blocks background work until it expires.
LONG_RETRY_AFTER_SECONDS = 30
MAX_BLOCK_SECONDS = 6 * 3600

# Path words that are part of Spotify's API routes; every other segment is an ID and is masked,
# so ledger keys never carry user IDs or other caller-supplied text.
_ROUTE_WORDS = {
    "me", "player", "recently-played", "currently-playing", "queue", "devices", "play", "pause", "next",
    "previous", "seek", "repeat", "volume", "shuffle", "top", "artists", "tracks", "albums", "playlists",
    "items", "following", "library", "contains", "users", "search", "browse", "new-releases", "categories",
    "recommendations", "audio-features", "audio-analysis", "images", "followers", "episodes", "shows",
    "audiobooks", "chapters", "markets", "related-artists", "top-tracks", "genre-seeds",
}

_lock = threading.Lock()
_day: str | None = None
_calls: Counter = Counter()
_limited: Counter = Counter()
_stored_calls = 0          # today's calls already persisted (loaded from or written to the store)
_pending_calls = 0         # calls since the last flush
_pending_limited = 0
_blocked_until = 0.0
_block_dirty = False
_session: requests.Session | None = None


class _SharedSession(requests.Session):
    """A Session that spotipy cannot close: Spotify.__del__ closes whatever session it was given."""

    def close(self) -> None:  # noqa: D401 - intentionally a no-op
        pass


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _iso(ts: float) -> str:
    # Fixed width so stored values compare correctly as text in SQLite and Postgres.
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _roll_day() -> None:
    global _day, _stored_calls, _pending_calls, _pending_limited
    today = _today()
    if _day != today:
        _day = today
        _calls.clear()
        _limited.clear()
        _stored_calls = _pending_calls = _pending_limited = 0


def endpoint_group(url: str) -> str:
    """'/v1/playlists/<id>/tracks' -> 'playlists/:id/tracks'; user IDs become ':id' too."""
    path = urlparse(url).path
    if path.startswith("/v1/"):
        path = path[4:]
    parts = [p if p in _ROUTE_WORDS else ":id" for p in path.strip("/").split("/") if p]
    return "/".join(parts) or "root"


def record_response(resp: requests.Response, *args, **kwargs) -> None:
    """requests response hook: count Spotify API calls and react to rate limits."""
    global _blocked_until, _pending_calls, _pending_limited, _block_dirty
    if "api.spotify.com" not in (resp.url or ""):
        return
    group = endpoint_group(resp.url)
    wait = 0
    if resp.status_code == 429:
        # Read headers and body before taking the lock (the body may still be streaming in).
        try:
            retry_after = int(float(resp.headers.get("Retry-After", "0") or 0))
        except ValueError:
            retry_after = 0
        quota = "QUOTA_EXCEEDED" in (resp.text or "")[:500]
        if quota or retry_after > LONG_RETRY_AFTER_SECONDS:
            wait = min(max(retry_after, 600 if quota else retry_after), MAX_BLOCK_SECONDS)
    with _lock:
        _roll_day()
        _calls[group] += 1
        _pending_calls += 1
        if resp.status_code == 429:
            _limited[group] += 1
            _pending_limited += 1
            if wait:
                _blocked_until = max(_blocked_until, time.time() + wait)
                _block_dirty = True


def session() -> requests.Session:
    """Shared HTTP session for every spotipy client.

    Retries connection errors and 5xx responses on GETs with backoff, like spotipy's own default,
    but never 429s: spotipy's adapter sleeps for the full Retry-After (urllib3 does not cap it),
    which can hang a request for hours on a quota block. Callers handle 429 with bounded waits.
    """
    global _session
    with _lock:
        if _session is None:
            s = _SharedSession()
            retry = Retry(
                total=3, connect=2, read=0, status=2, backoff_factor=0.5,
                status_forcelist=(500, 502, 503, 504), allowed_methods=frozenset(["GET"]),
                respect_retry_after_header=False, raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=8)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            s.hooks["response"].append(record_response)
            _session = s
        return _session


def has_pending() -> bool:
    return bool(_pending_calls or _pending_limited or _block_dirty)


def blocked() -> bool:
    return time.time() < _blocked_until


def calls_today() -> int:
    with _lock:
        _roll_day()
        return _stored_calls + _pending_calls


def can_spend(calls: int) -> bool:
    """True when a background job may make about `calls` more requests today."""
    return not blocked() and calls_today() + calls <= DAILY_BACKGROUND_CAP


def usage() -> dict:
    with _lock:
        _roll_day()
        return {
            "day": _day,
            "calls": _stored_calls + _pending_calls,
            "by_endpoint": dict(_calls.most_common(15)),
            "rate_limited": sum(_limited.values()),
            "background_cap": DAILY_BACKGROUND_CAP,
            "blocked_until": (
                datetime.fromtimestamp(_blocked_until, timezone.utc).isoformat() if time.time() < _blocked_until else None
            ),
        }


# ── Persistence ────────────────────────────────────────────────────────────────


def init_store(settings) -> None:
    from .history import _execute

    _execute(
        settings,
        "CREATE TABLE IF NOT EXISTS api_budget (day TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0,"
        " rate_limited INTEGER NOT NULL DEFAULT 0, blocked_until TEXT)",
    )
    load(settings)


def load(settings) -> None:
    """Adopt today's persisted count and any rate-limit block (e.g. after a cold start)."""
    global _stored_calls, _blocked_until
    from .history import _execute

    with _lock:
        _roll_day()
        day = _day
    rows = _execute(settings, "SELECT calls, blocked_until FROM api_budget WHERE day = %s", (day,), fetch=True)
    blocks = _execute(
        settings,
        "SELECT MAX(blocked_until) FROM api_budget WHERE blocked_until IS NOT NULL",
        fetch=True,
    )
    with _lock:
        if rows:
            _stored_calls = max(_stored_calls, int(rows[0][0] or 0))
        latest = blocks[0][0] if blocks else None
        if latest:
            try:
                _blocked_until = max(_blocked_until, datetime.fromisoformat(latest).timestamp())
            except ValueError:
                pass


def flush(settings) -> None:
    """Persist calls made since the last flush and any new rate-limit block. Never raises."""
    global _stored_calls, _pending_calls, _pending_limited, _block_dirty
    from .history import _execute

    with _lock:
        _roll_day()
        day, calls, limited = _day, _pending_calls, _pending_limited
        block = _iso(_blocked_until) if _block_dirty else None
        if not calls and not limited and not block:
            return
        _stored_calls += calls
        _pending_calls = _pending_limited = 0
        _block_dirty = False
    try:
        _execute(
            settings,
            "INSERT INTO api_budget (day, calls, rate_limited) VALUES (%s, %s, %s)"
            " ON CONFLICT (day) DO UPDATE SET calls = api_budget.calls + excluded.calls,"
            " rate_limited = api_budget.rate_limited + excluded.rate_limited",
            (day, calls, limited),
        )
        if block:
            _execute(
                settings,
                "UPDATE api_budget SET blocked_until = %s WHERE day = %s AND (blocked_until IS NULL OR blocked_until < %s)",
                (block, day, block),
            )
    except Exception:
        # Losing a count is better than failing the user's request; it is retried next flush.
        with _lock:
            _stored_calls -= calls
            _pending_calls += calls
            _pending_limited += limited
            if block:
                _block_dirty = True


def reset_for_tests() -> None:
    global _blocked_until, _day, _stored_calls, _pending_calls, _pending_limited, _block_dirty
    with _lock:
        _calls.clear()
        _limited.clear()
        _blocked_until = 0.0
        _day = None
        _stored_calls = _pending_calls = _pending_limited = 0
        _block_dirty = False
