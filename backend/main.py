import json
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
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

from . import budget
from .config import Settings
import psycopg
from spotipy.exceptions import SpotifyException

from .db import delete_tokens, get_authorized_at, get_tokens, init_db
from .history import (
    collect_recent_plays,
    compute_listening_stats,
    delete_user_plays,
    iter_plays,
    query_play_table,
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
from .library import (
    compute_timeline,
    delete_user_library,
    export_csv,
    full_scans_since,
    init_library,
    iter_scans,
    ledger_status,
    liked_rows,
    refresh_liked,
)
from .snapshots import (
    CALLS_PER_SNAPSHOT,
    ENTITIES,
    TIME_RANGES,
    delete_user_snapshots,
    init_snapshots,
    iter_user_snapshots,
    snapshot_taken,
    take_snapshot,
    top_history,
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
        response = await call_next(request)
        if budget.has_pending():
            await run_in_threadpool(budget.flush, settings)
        return response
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
    init_snapshots(settings)
    init_library(settings)
    budget.init_store(settings)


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
    if budget.blocked():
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
    budget.load(settings)  # adopt a rate-limit block recorded before the last sleep
    if budget.blocked():
        logger.warning("Collection skipped: Spotify rate limit block in effect")
        return {"ok": True, "status": "skipped"}
    users = list_user_ids(settings)
    inserted = sum(_collect_user(user_id, force=True) for user_id in users)
    snapshots = sum(_snapshot_user(user_id) for user_id in users)
    liked = sum(_refresh_liked_user(user_id) for user_id in users)
    logger.info(
        "Collected %s new plays, %s top-list snapshots and %s new likes for %s users", inserted, snapshots, liked, len(users)
    )
    return {"ok": True, "status": "collected"}


def _refresh_liked_user(spotify_user_id: str) -> int:
    """Hourly Liked Songs refresh: 1 call, or a budgeted full scan when due. Never raises."""
    if budget.blocked():
        return 0
    try:
        sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
        return refresh_liked(settings, sp, spotify_user_id, budget.can_spend, keep_going=lambda: not budget.blocked())["added"]
    except Exception as exc:
        logger.warning("Liked Songs refresh failed for one user: %s", type(exc).__name__)
        return 0


def _snapshot_user(spotify_user_id: str) -> int:
    """Take today's top-list snapshot once per user per UTC day. Never raises."""
    today = datetime.now(timezone.utc).date()
    try:
        if snapshot_taken(settings, spotify_user_id, today) or not budget.can_spend(CALLS_PER_SNAPSHOT):
            return 0
        sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
        return 1 if take_snapshot(settings, sp, spotify_user_id, today) else 0
    except Exception as exc:
        logger.warning("Top-list snapshot failed for one user: %s", type(exc).__name__)
        return 0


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


@app.get("/stats/plays")
def stats_plays(
    group: str = "track",
    sort: str = "plays",
    days: int = 0,
    q: str | None = None,
    limit: int = 100,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Personal play counts, minutes and skip rates per track, artist or album (days=0: all time)."""
    spotify_user_id = _current_user_id(authorization)
    since = None if days <= 0 else datetime.now(timezone.utc) - timedelta(days=min(days, 3650))
    data = query_play_table(settings, spotify_user_id, group=group, sort=sort, since=since, q=q, limit=limit)
    # Whether any imported history exists at all, independent of the range and search.
    data["has_skip_data"] = count_plays(settings, spotify_user_id).get("import", 0) > 0
    return {"ok": True, "data": data}


@app.get("/stats/top-history")
def stats_top_history(
    entity: str = "artists",
    time_range: str = "short_term",
    days: int = 90,
    limit: int = 10,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Daily rank history of Spotify's top lists, saved by the hourly job."""
    spotify_user_id = _current_user_id(authorization)
    if entity not in ENTITIES or time_range not in TIME_RANGES:
        raise HTTPException(status_code=400, detail="Unknown entity or time range.")
    data = top_history(settings, spotify_user_id, entity, time_range, days=max(7, min(days, 3650)), limit=max(1, min(limit, 25)))
    return {"ok": True, "data": data}


@app.get("/stats/api-usage")
def stats_api_usage(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    _current_user_id(authorization)
    return {"ok": True, "data": budget.usage()}


EXPORT_CHUNK_LINES = 1000


@app.get("/me/export")
def export_my_data(authorization: str | None = Header(default=None, alias="Authorization")) -> StreamingResponse:
    """Everything stored about the signed-in user, as JSON Lines (one record per line)."""
    spotify_user_id = _current_user_id(authorization)
    authorized_at = get_authorized_at(settings, spotify_user_id)

    def records():
        yield {"type": "account", "spotify_user_id": spotify_user_id,
               "authorized_at": authorized_at.isoformat() if authorized_at else None}
        for play in iter_plays(settings, spotify_user_id):
            yield {"type": "play", **play}
        for snap in iter_user_snapshots(settings, spotify_user_id):
            yield {"type": "top_snapshot", **snap}
        for track in liked_rows(settings, spotify_user_id, include_removed=True):
            yield {
                "type": "liked_song",
                **{k: v for k, v in track.items() if k not in ("added_at", "removed_at", "scanned_at", "explicit")},
                "explicit": None if track["explicit"] is None else bool(track["explicit"]),
                "added_at": track["added_at"].isoformat(),
                "removed_at": track["removed_at"].isoformat() if track["removed_at"] else None,
                "scanned_at": track["scanned_at"].isoformat() if track["scanned_at"] else None,
            }
        for scan in iter_scans(settings, spotify_user_id):
            yield {"type": "liked_scan", **scan}

    def lines():
        # About 1,000 lines per chunk: each chunk costs a threadpool hop, so per-line yields
        # made large exports CPU-bound.
        batch = []
        for record in records():
            batch.append(json.dumps(record))
            if len(batch) >= EXPORT_CHUNK_LINES:
                yield "\n".join(batch) + "\n"
                batch = []
        if batch:
            yield "\n".join(batch) + "\n"

    return StreamingResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="spotify-site-data.jsonl"'},
    )


@app.delete("/me/data")
def delete_my_data(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    """Delete every stored play, snapshot and token for the signed-in user (signs them out)."""
    spotify_user_id = _current_user_id(authorization)
    # Tokens first: collection, snapshots and token refresh only write while the token row exists.
    delete_tokens(settings, spotify_user_id)
    plays = delete_user_plays(settings, spotify_user_id)
    snapshots = delete_user_snapshots(settings, spotify_user_id)
    liked = delete_user_library(settings, spotify_user_id)
    _last_collect_user.pop(spotify_user_id, None)
    _last_liked_refresh.pop(spotify_user_id, None)
    return {"ok": True, "plays_deleted": plays, "snapshots_deleted": snapshots, "liked_deleted": liked}


# ── Liked Songs (index, Time-Travel Map, ledger) ─────────────────────────────────

LIKED_REFRESH_MIN_INTERVAL_SECONDS = 600
# A manual "Refresh now" may run a full scan only within these limits (the daily count is read
# from the scan log, so it survives restarts).
MANUAL_SCAN_MAX_CALLS = 250          # about 12,500 liked songs
MANUAL_FULL_SCANS_PER_DAY = 3
_last_liked_refresh: dict[str, float] = {}


@app.get("/library/liked/timeline")
def liked_timeline(
    tz: str | None = None,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict:
    """Library growth, save lag, decade mix, time capsules and unlike history, plus backup status."""
    spotify_user_id = _current_user_id(authorization)
    zone = resolve_timezone(tz)
    today = datetime.now(timezone.utc).astimezone(zone).date()
    data = compute_timeline(liked_rows(settings, spotify_user_id, include_removed=True), today, zone)
    data["ledger"] = ledger_status(settings, spotify_user_id)
    return {"ok": True, "data": data}


@app.post("/library/liked/refresh")
def liked_refresh(authorization: str | None = Header(default=None, alias="Authorization")) -> dict:
    """Refresh the Liked Songs index now (at most every 10 minutes per user)."""
    spotify_user_id = _current_user_id(authorization)
    now = time.monotonic()
    if now - _last_liked_refresh.get(spotify_user_id, -1e9) < LIKED_REFRESH_MIN_INTERVAL_SECONDS:
        raise HTTPException(status_code=429, detail="Refreshed recently; try again in a few minutes.")
    if budget.blocked():
        raise HTTPException(status_code=429, detail="Spotify asked us to slow down; try again later.")
    _last_liked_refresh[spotify_user_id] = now
    sp, _ = get_spotify_client_for_user(settings, spotify_user_id)
    scans_today = full_scans_since(settings, spotify_user_id, datetime.now(timezone.utc) - timedelta(days=1))

    def manual_budget(calls: int) -> bool:
        return (
            budget.can_spend(calls)
            and calls <= MANUAL_SCAN_MAX_CALLS
            and scans_today < MANUAL_FULL_SCANS_PER_DAY
        )

    result = refresh_liked(
        settings, sp, spotify_user_id, manual_budget, manual=True, keep_going=lambda: not budget.blocked()
    )
    return {"ok": True, "data": result}


@app.get("/library/liked/export.csv")
def liked_export(authorization: str | None = Header(default=None, alias="Authorization")) -> Response:
    """Liked Songs backup as CSV (newest first), with Spotify links and ISRCs."""
    spotify_user_id = _current_user_id(authorization)
    rows = liked_rows(settings, spotify_user_id)
    status = ledger_status(settings, spotify_user_id)
    headers = {
        "Content-Disposition": 'attachment; filename="liked-songs.csv"',
        "X-Indexed-Count": str(status["indexed"]),
        "X-Spotify-Count": "" if status["spotify_total"] is None else str(status["spotify_total"]),
    }
    return Response(export_csv(rows), media_type="text/csv; charset=utf-8", headers=headers)
