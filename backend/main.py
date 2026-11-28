import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

from dotenv import load_dotenv
import httpx

load_dotenv("backend/.env")

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from .config import Settings
import psycopg
from spotipy.exceptions import SpotifyException

from .db import delete_tokens, get_authorized_at, get_tokens, init_db
from .history import (
    collect_recent_plays,
    compute_listening_stats,
    compute_streak,
    count_plays,
    fetch_play_days,
    fetch_stat_rows,
    init_history,
    insert_plays,
    list_user_ids,
    parse_extended_history,
    play_dates,
    remove_recent_duplicates,
    resolve_timezone,
)
from .security import (
    build_session_callback_url,
    frontend_origins,
    is_session_key_current,
    is_allowed_return_url,
    make_session_token,
    make_state,
    read_session_token,
    read_state,
)
from .spotify_auth import (
    ReconnectRequired,
    build_authorize_url,
    exchange_code_for_tokens,
    get_spotify_client_for_user,
    store_login_tokens,
)
from .tasks import (
    OverwriteConfirmationRequired,
    get_artist_catalog_depth,
    get_automation_targets,
    get_dashboard_overview,
    get_genre_breakdown,
    get_genre_playlist_recommendations,
    get_playlist_freshness,
    get_recently_played,
    get_track_longevity,
    get_top_lists,
    run_archive_stale_playlists,
    run_liked_add,
    run_vaulted_add,
    search_artists,
)

logger = logging.getLogger("uvicorn.error")


def _spotify_error_code(exc: httpx.HTTPStatusError) -> str:
    """Return Spotify's short OAuth/Web API error code (e.g. invalid_client), sanitized for URLs and logs."""
    try:
        body = exc.response.json()
    except ValueError:
        return ""
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, dict):
        code = code.get("message")
    return re.sub(r"[^a-z0-9]+", "_", str(code or "").lower()).strip("_")[:48]


settings = Settings()
app = FastAPI(title="Spotipy Scripts API", version="0.2.0")

REAUTH_AFTER_DAYS = 180  # Spotify refresh tokens expire 6 months after sign-in.


@app.middleware("http")
async def json_errors(request: Request, call_next):
    """Turn unhandled errors into JSON the dashboard can act on (registered inside CORS)."""
    try:
        return await call_next(request)
    except ReconnectRequired:
        return JSONResponse(
            {"detail": "Spotify sign-in expired. Reconnect Spotify.", "reconnect_required": True}, status_code=401
        )
    except OverwriteConfirmationRequired as exc:
        return JSONResponse(
            {
                "detail": str(exc),
                "confirm_required": True,
                "playlist_name": exc.playlist_name,
                "track_count": exc.track_count,
            },
            status_code=409,
        )
    except SpotifyException as exc:
        status = exc.http_status or 502
        if status == 401:
            return JSONResponse({"detail": "Spotify rejected the session.", "reconnect_required": True}, status_code=401)
        if status == 429:
            headers = {}
            retry_after = (exc.headers or {}).get("Retry-After") if hasattr(exc, "headers") else None
            if retry_after:
                headers["Retry-After"] = str(retry_after)
            return JSONResponse({"detail": "Spotify rate limit reached. Try again shortly."}, status_code=429, headers=headers)
        logger.warning("Spotify API error %s on %s", status, request.url.path)
        return JSONResponse({"detail": f"Spotify API error ({status})."}, status_code=502 if status >= 500 else status)
    except psycopg.Error as exc:
        logger.warning("Database error on %s: %s", request.url.path, type(exc).__name__)
        return JSONResponse({"detail": "Database temporarily unavailable."}, status_code=503)
    except Exception as exc:
        logger.warning("Unhandled error on %s: %s", request.url.path, type(exc).__name__)
        return JSONResponse({"detail": "Internal server error."}, status_code=500)


app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins(settings.frontend_url, settings.app_env),
    allow_origin_regex=(
        r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$" if settings.app_env == "development" else None
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup() -> None:
    settings.validate()
    init_db(settings)
    init_history(settings)


def _extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header.")
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid Authorization header.")
    token = parts[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    return token


def _current_user_id(authorization: str | None) -> str:
    token = _extract_bearer_token(authorization)
    session = read_session_token(settings, token)
    if not session:
        raise HTTPException(status_code=401, detail="Invalid or expired session token.")
    row = get_tokens(settings, session["spotify_user_id"])
    if not row or not is_session_key_current(session["session_key"], row.get("session_key_hash")):
        raise HTTPException(status_code=401, detail="Session has been revoked. Please connect Spotify again.")
    return session["spotify_user_id"]


@app.get("/")
def root() -> dict:
    return {"ok": True, "service": "spotipy_scripts_backend"}


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/auth/login")
def auth_login(request: Request, return_to: str | None = None) -> RedirectResponse:
    resolved_return_to = settings.frontend_url
    if return_to and is_allowed_return_url(return_to, settings.frontend_url, settings.app_env):
        resolved_return_to = return_to
    else:
        referer = request.headers.get("referer", "")
        if referer and is_allowed_return_url(referer, settings.frontend_url, settings.app_env):
            resolved_return_to = referer
    state = make_state(settings, {"return_to": resolved_return_to})
    return RedirectResponse(build_authorize_url(settings, state), status_code=302)


@app.get("/auth/callback")
def auth_callback(code: str | None = None, state: str | None = None, error: str | None = None) -> RedirectResponse:
    if error:
        target = f"{settings.frontend_url}?login_error={quote_plus(error)}"
        return RedirectResponse(target, status_code=302)
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state.")

    payload = read_state(settings, state)
    if not payload:
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")

    return_to = str(payload.get("return_to") or settings.frontend_url)
    if not is_allowed_return_url(return_to, settings.frontend_url, settings.app_env):
        return_to = settings.frontend_url

    try:
        token_data = exchange_code_for_tokens(settings, code)
        user = store_login_tokens(settings, token_data)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        code = _spotify_error_code(exc)
        # Common case: app is still in development mode and this Spotify user is not allowlisted.
        if status == 403:
            err = "spotify_forbidden_user_or_app_mode"
        else:
            err = f"spotify_http_{status}"
        if code:
            err = f"{err}_{code}"
        logger.warning("Spotify login failed: %s %s -> %s", exc.request.method, exc.request.url.path, err)
        target = f"{return_to}?login_error={quote_plus(err)}"
        return RedirectResponse(target, status_code=302)
    except Exception as exc:
        logger.warning("Spotify login failed after token exchange: %s", type(exc).__name__)
        target = f"{return_to}?login_error={quote_plus('spotify_auth_failed')}"
        return RedirectResponse(target, status_code=302)

    session_token = make_session_token(settings, user["spotify_user_id"], user["session_key"])
    target = build_session_callback_url(return_to, session_token, user["spotify_user_id"])
    return RedirectResponse(target, status_code=302)


@app.get("/me")
def me(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    spotify_user_id = _current_user_id(authorization)
    row = get_tokens(settings, spotify_user_id)
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    authorized_at = get_authorized_at(settings, spotify_user_id)
    reauth_by = authorized_at + timedelta(days=REAUTH_AFTER_DAYS) if authorized_at else None
    return {
        "spotify_user_id": row["spotify_user_id"],
        "display_name": row["display_name"],
        "reauth_by": reauth_by.isoformat() if reauth_by else None,
    }


@app.get("/stats/overview")
def stats_overview(
    time_range: str = "short_term",
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    overview = get_dashboard_overview(sp, time_range=time_range)
    return {"ok": True, "overview": overview}


@app.get("/stats/top")
def stats_top(
    time_range: str = "short_term",
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_top_lists(sp, time_range=time_range)
    return {"ok": True, "data": data}


@app.get("/stats/track-longevity")
def stats_track_longevity(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_track_longevity(sp)
    return {"ok": True, "data": data}


@app.get("/recommendations/genre-playlists")
def recommendations_genre_playlists(
    time_range: str = "medium_term",
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_genre_playlist_recommendations(sp, time_range=time_range)
    return {"ok": True, "data": data}


@app.get("/automation/targets")
def automation_targets(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    targets = get_automation_targets(sp)
    return {"ok": True, "targets": targets}


class RunRequest(BaseModel):
    target_playlist_id: str | None = None
    target_playlist_name: str | None = None
    dry_run: bool = False
    confirm_overwrite: bool = False


class ArchiveStaleRequest(BaseModel):
    max_freshness_score: int = 30
    prefix: str = "[Archive]"
    dry_run: bool = False


@app.post("/run/vaulted")
def run_vaulted(
    body: RunRequest | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    playlist_name = body.target_playlist_name if body and body.target_playlist_name else "_vaulted"
    playlist_id = body.target_playlist_id if body and body.target_playlist_id else None
    result = run_vaulted_add(
        sp,
        playlist_name=playlist_name,
        playlist_id=playlist_id,
        dry_run=body.dry_run if body else False,
        confirm_overwrite=body.confirm_overwrite if body else False,
    )
    return {"ok": True, "script": "vaulted_add", "result": result}


@app.post("/run/liked")
def run_liked(
    body: RunRequest | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    playlist_name = body.target_playlist_name if body and body.target_playlist_name else "Liked Songs Mirror"
    playlist_id = body.target_playlist_id if body and body.target_playlist_id else None
    result = run_liked_add(
        sp,
        playlist_name=playlist_name,
        playlist_id=playlist_id,
        dry_run=body.dry_run if body else False,
        confirm_overwrite=body.confirm_overwrite if body else False,
    )
    return {"ok": True, "script": "liked_add", "result": result}


@app.post("/logout")
def logout(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    spotify_user_id = _current_user_id(authorization)
    delete_tokens(settings, spotify_user_id)
    return {"ok": True}


@app.get("/stats/recently-played")
def stats_recently_played(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_recently_played(sp)
    return {"ok": True, "data": data}


@app.get("/search/artists")
def search_artists_endpoint(
    q: str = "",
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = search_artists(sp, q)
    return {"ok": True, "data": data}


@app.get("/stats/artist-catalog")
def stats_artist_catalog(
    artist_id: str,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_artist_catalog_depth(sp, artist_id)
    return {"ok": True, "data": data}


@app.get("/stats/genre-breakdown")
def stats_genre_breakdown(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_genre_breakdown(sp)
    return {"ok": True, "data": data}


@app.get("/stats/playlist-freshness")
def stats_playlist_freshness(
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    data = get_playlist_freshness(sp)
    return {"ok": True, "data": data}


@app.post("/run/archive-stale")
def run_archive_stale(
    body: ArchiveStaleRequest | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    spotify_user_id = _current_user_id(authorization)
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    threshold = body.max_freshness_score if body else 30
    prefix = body.prefix if body else "[Archive]"
    result = run_archive_stale_playlists(
        sp, max_freshness_score=threshold, prefix=prefix, dry_run=body.dry_run if body else False
    )
    return {"ok": True, "script": "archive_stale_playlists", "result": result}


# ── Listening history ──────────────────────────────────────────────────────────

COLLECT_ALL_MIN_INTERVAL_SECONDS = 600
COLLECT_USER_MIN_INTERVAL_SECONDS = 300
IMPORT_MAX_ENTRIES_PER_REQUEST = 20_000
_last_collect_all = 0.0
_last_collect_user: dict[str, float] = {}


def _collect_user(spotify_user_id: str, *, force: bool = False) -> int:
    """Collect one user's recent plays at most every 5 minutes. Never raises."""
    now = time.monotonic()
    if not force and now - _last_collect_user.get(spotify_user_id, -1e9) < COLLECT_USER_MIN_INTERVAL_SECONDS:
        return 0
    _last_collect_user[spotify_user_id] = now
    try:
        return collect_recent_plays(settings, spotify_user_id)
    except Exception as exc:  # token revoked, Spotify outage, etc.; the next run retries
        logger.warning("Play collection failed for one user: %s", type(exc).__name__)
        return 0


@app.post("/internal/collect")
def internal_collect() -> dict:
    """Save recent plays for every signed-in user. Called hourly by the Claire timer.

    Unauthenticated on purpose: it only writes data Spotify already holds, returns no user
    data, and is throttled to one run per 10 minutes per server process.
    """
    global _last_collect_all
    now = time.monotonic()
    if now - _last_collect_all < COLLECT_ALL_MIN_INTERVAL_SECONDS:
        return {"ok": True, "status": "skipped"}
    _last_collect_all = now
    users = list_user_ids(settings)
    inserted = sum(_collect_user(user_id, force=True) for user_id in users)
    logger.info("Collected %s new plays for %s users", inserted, len(users))
    return {"ok": True, "status": "collected"}


@app.get("/stats/listening")
def stats_listening(
    days: int = 30,
    tz: str | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Listening Explorer data. days=0 means all time; otherwise 7-3650 days."""
    spotify_user_id = _current_user_id(authorization)
    days = 0 if days <= 0 else max(7, min(days, 3650))
    _collect_user(spotify_user_id)
    zone = resolve_timezone(tz)
    now = datetime.now(timezone.utc)
    lookback = None if days == 0 else now - timedelta(days=max(days, 30) + 8)
    data = compute_listening_stats(fetch_stat_rows(settings, spotify_user_id, since=lookback), zone, now, days=days)
    if lookback is not None and data["streak_days"] >= max(days, 30):
        # The streak may run past the fetched window; recount it from play dates alone.
        moments = fetch_play_days(settings, spotify_user_id, now - timedelta(days=3650))
        data["streak_days"] = compute_streak(play_dates(moments, zone), now.astimezone(zone).date())
    data["stored_plays"] = count_plays(settings, spotify_user_id)
    return {"ok": True, "data": data}


class HistoryImportRequest(BaseModel):
    entries: list[dict]


@app.post("/import/streaming-history")
def import_streaming_history(
    body: HistoryImportRequest,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Import a chunk of Spotify Extended Streaming History entries (the frontend splits files)."""
    spotify_user_id = _current_user_id(authorization)
    if len(body.entries) > IMPORT_MAX_ENTRIES_PER_REQUEST:
        raise HTTPException(status_code=413, detail=f"Send at most {IMPORT_MAX_ENTRIES_PER_REQUEST} entries per request.")
    plays = parse_extended_history(body.entries)
    # Imported plays are exact, so they replace the collector's estimates for the same listens.
    replaced = remove_recent_duplicates(settings, spotify_user_id, plays)
    inserted = insert_plays(settings, spotify_user_id, plays)
    return {
        "ok": True,
        "received": len(body.entries),
        "music_plays": sum(1 for p in plays if p["ms_played"] >= 30_000),
        "inserted": inserted,
        "replaced_estimates": replaced,
    }
