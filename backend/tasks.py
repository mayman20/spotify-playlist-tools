import math
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import spotipy
from spotipy.exceptions import SpotifyException

EXCLUDE_DESCRIPTION_FLAG = "-*"
VAULTED_TAG = "[spotipy:vaulted_add]"
LIKED_TAG = "[spotipy:liked_mirror]"
VALID_TIME_RANGES = {"short_term", "medium_term", "long_term"}
_CACHE_TTL_SECONDS = 120
_CACHE: dict[str, tuple[float, dict]] = {}


BACKOFF_MAX_ATTEMPTS = 5  # total attempts (first call + retries) for any failure
BACKOFF_BASE_DELAY_SECONDS = 1.0  # generic exceptions: 1, 2, 4, 8 ... capped below
BACKOFF_MAX_DELAY_SECONDS = 16.0
RETRY_AFTER_MAX_SECONDS = 30.0  # a 429 asking for a longer wait is re-raised, not retried early
RETRY_AFTER_MIN_SECONDS = 2.0  # floor for 429 waits
RETRY_AFTER_FALLBACK_SECONDS = 2.0  # used when Retry-After is missing/invalid


def _retry_after_seconds(exc: SpotifyException) -> float:
    """Return the numeric Retry-After value in seconds, or the fallback if missing/invalid."""
    headers = getattr(exc, "headers", None)
    value = None
    try:
        if headers:
            for key, val in headers.items():
                if str(key).lower() == "retry-after":
                    value = val
                    break
        seconds = float(value)
    except (TypeError, ValueError, AttributeError):
        return RETRY_AFTER_FALLBACK_SECONDS
    if not math.isfinite(seconds) or seconds < 0:
        return RETRY_AFTER_FALLBACK_SECONDS
    return seconds


def _backoff(call, *args, **kwargs):
    """Call with bounded retries.

    - Generic exceptions: up to BACKOFF_MAX_ATTEMPTS attempts, capped exponential delay,
      last original exception re-raised.
    - SpotifyException 429: honor Retry-After (min RETRY_AFTER_MIN_SECONDS); if it exceeds
      RETRY_AFTER_MAX_SECONDS or attempts are exhausted, re-raise the original 429.
    - Other SpotifyException: raised immediately.
    """
    delay = BACKOFF_BASE_DELAY_SECONDS
    attempt = 0
    while True:
        attempt += 1
        try:
            return call(*args, **kwargs)
        except SpotifyException as exc:
            if exc.http_status != 429 or attempt >= BACKOFF_MAX_ATTEMPTS:
                raise
            retry_after = _retry_after_seconds(exc)
            if retry_after > RETRY_AFTER_MAX_SECONDS:
                raise
            time.sleep(max(retry_after, RETRY_AFTER_MIN_SECONDS))
        except Exception:
            if attempt >= BACKOFF_MAX_ATTEMPTS:
                raise
            time.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_DELAY_SECONDS)


def _cache_get(key: str) -> dict | None:
    record = _CACHE.get(key)
    if not record:
        return None
    expires_at, value = record
    if time.time() > expires_at:
        _CACHE.pop(key, None)
        return None
    return value


def _cache_set(key: str, value: dict, ttl: int = _CACHE_TTL_SECONDS) -> dict:
    _CACHE[key] = (time.time() + ttl, value)
    return value


def _all_user_playlists(sp: spotipy.Spotify) -> list[dict]:
    playlists = []
    response = _backoff(sp.current_user_playlists, limit=50)
    while response:
        playlists.extend(response.get("items", []))
        response = _backoff(sp.next, response) if response.get("next") else None
    return playlists


def _find_playlist_by_tag(playlists: list[dict], user_id: str, tag: str) -> dict | None:
    for playlist in playlists:
        if (playlist.get("owner") or {}).get("id") != user_id:
            continue
        description = (playlist.get("description") or "").lower()
        if tag.lower() in description:
            return playlist
    return None


def _has_vaulted_marker(description: str) -> bool:
    desc = (description or "").lower()
    return VAULTED_TAG.lower() in desc or "spotipy:vaulted" in desc


def _find_vaulted_playlist(playlists: list[dict], user_id: str) -> dict | None:
    for playlist in playlists:
        if (playlist.get("owner") or {}).get("id") != user_id:
            continue
        description = playlist.get("description") or ""
        if _has_vaulted_marker(description):
            return playlist
    return _find_owned_playlist_by_name(playlists, user_id, "_vaulted")


AUTOMATION_PLAYLIST_NAMES = {"_vaulted", "liked songs mirror"}


class OverwriteConfirmationRequired(Exception):
    """Raised when an automation would rewrite a playlist that is not its managed playlist."""

    def __init__(self, action: str, playlist_name: str, track_count: int):
        super().__init__(f"{action} would rewrite '{playlist_name}' ({track_count} tracks).")
        self.action = action
        self.playlist_name = playlist_name
        self.track_count = track_count


def _is_automation_playlist(playlist: dict) -> bool:
    """Playlists managed by these scripts (tagged or using a managed name) must never be archived."""
    description = (playlist.get("description") or "").lower()
    name = (playlist.get("name") or "").strip().casefold()
    return "[spotipy:" in description or "spotipy:vaulted" in description or name in AUTOMATION_PLAYLIST_NAMES


def _playlist_track_total(playlist: dict) -> int:
    # Feb 2026 Dev Mode renames the playlist "tracks" object to "items"; accept both.
    container = playlist.get("tracks") or playlist.get("items") or {}
    return int(container.get("total") or 0) if isinstance(container, dict) else 0


def _require_overwrite_confirmation(
    playlist: dict | None, tag: str, action: str, confirm_overwrite: bool
) -> None:
    if confirm_overwrite or not playlist or _has_tag(playlist.get("description") or "", tag):
        return
    count = _playlist_track_total(playlist)
    if count > 0:
        raise OverwriteConfirmationRequired(action, playlist.get("name") or "playlist", count)


def _is_excluded_playlist(playlist: dict) -> bool:
    description = (playlist.get("description") or "")
    return EXCLUDE_DESCRIPTION_FLAG in description


def _find_owned_playlist_by_name(playlists: list[dict], user_id: str, playlist_name: str) -> dict | None:
    expected = (playlist_name or "").strip().casefold()
    if not expected:
        return None
    for playlist in playlists:
        if (playlist.get("owner") or {}).get("id") != user_id:
            continue
        name = (playlist.get("name") or "").strip().casefold()
        if name == expected:
            return playlist
    return None


def _find_owned_playlist_by_id(playlists: list[dict], user_id: str, playlist_id: str | None) -> dict | None:
    if not playlist_id:
        return None
    for playlist in playlists:
        if (playlist.get("owner") or {}).get("id") != user_id:
            continue
        if playlist.get("id") == playlist_id:
            return playlist
    return None


def _has_tag(description: str, tag: str) -> bool:
    return tag.lower() in (description or "").lower()


def _ensure_playlist_tag(sp: spotipy.Spotify, playlist: dict, tag: str) -> None:
    description = playlist.get("description") or ""
    if _has_tag(description, tag):
        return
    new_description = f"{description.strip()} {tag}".strip()
    _backoff(sp.playlist_change_details, playlist["id"], description=new_description)


def _playlist_track_ids(sp: spotipy.Spotify, playlist_id: str) -> list[str]:
    tracks: list[str] = []
    results = _backoff(sp.playlist_tracks, playlist_id, fields="items(track.id),next", limit=100)
    while results:
        for item in results.get("items", []):
            track = item.get("track") or {}
            tid = track.get("id")
            if tid:
                tracks.append(tid)
        results = _backoff(sp.next, results) if results.get("next") else None
    return tracks


def _artist_albums(sp: spotipy.Spotify, artist_id: str, album_type: str = "album", country: str = "US") -> list[dict]:
    """All of an artist's albums. Spotify documents 10 per page; older clients still accept 50."""
    try:
        resp = _backoff(sp.artist_albums, artist_id, album_type=album_type, limit=50, country=country)
    except SpotifyException as exc:
        if exc.http_status != 400:
            raise
        resp = _backoff(sp.artist_albums, artist_id, album_type=album_type, limit=10, country=country)
    albums = []
    while resp:
        albums.extend((resp or {}).get("items") or [])
        resp = _backoff(sp.next, resp) if (resp or {}).get("next") else None
    return albums


def _liked_track_ids(sp: spotipy.Spotify) -> list[str]:
    liked: list[str] = []
    results = _backoff(sp.current_user_saved_tracks, limit=50)
    while results:
        for item in results.get("items", []):
            track = item.get("track") or {}
            tid = track.get("id")
            if tid:
                liked.append(tid)
        results = _backoff(sp.next, results) if results.get("next") else None
    return liked


def _library_track_source(sp: spotipy.Spotify, user_id: str) -> dict:
    """Track IDs and artist IDs of the vault (or liked songs), cached for 10 minutes.

    One read serves the genre breakdown and the artist catalog. The field filter returns each
    track's artists on the same pages as the IDs, so no batch GET /tracks lookups are needed
    (Development mode is removing that endpoint).
    """
    cache_key = f"library_source:{user_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    playlists = _all_user_playlists(sp)
    vaulted = _find_vaulted_playlist(playlists, user_id)
    if vaulted:
        results = _backoff(sp.playlist_tracks, vaulted["id"], fields="items(track(id,artists(id))),next", limit=100)
        payload = {
            "source": "vaulted_playlist",
            "source_playlist_id": vaulted.get("id"),
            "source_playlist_name": vaulted.get("name") or "_vaulted",
        }
    else:
        results = _backoff(sp.current_user_saved_tracks, limit=50)
        payload = {"source": "liked_songs", "source_playlist_id": None, "source_playlist_name": None}

    track_ids: list[str] = []
    artist_ids: set[str] = set()
    while results:
        for item in results.get("items") or []:
            track = (item or {}).get("track") or {}
            if not track.get("id"):
                continue
            track_ids.append(track["id"])
            for artist in track.get("artists") or []:
                if (artist or {}).get("id"):
                    artist_ids.add(artist["id"])
        results = _backoff(sp.next, results) if results.get("next") else None
    payload.update(track_ids=track_ids, artist_ids=sorted(artist_ids))
    return _cache_set(cache_key, payload, ttl=600)


def _playlist_last_added_at(sp: spotipy.Spotify, playlist_id: str, total: int) -> datetime | None:
    """Latest added_at from the first and last pages.

    Playlists grow by appending (newest at the end) or prepending (newest first), so reading
    both ends finds recent activity without scanning thousands of items.
    """
    page = 50
    offsets = [0] if total <= page else [0, total - page]
    latest: datetime | None = None
    for offset in offsets:
        results = _backoff(sp.playlist_tracks, playlist_id, fields="items(added_at)", limit=page, offset=offset)
        for item in (results or {}).get("items") or []:
            dt = _parse_spotify_date((item or {}).get("added_at") or "")
            if dt and (latest is None or dt > latest):
                latest = dt
    return latest

def _freshness_score_from_days(days_since_activity: int) -> int:
    # 100 = very fresh, 0 = stale. Linear decay over one year.
    clamped = max(0, min(days_since_activity, 365))
    return int(round(100 - (clamped / 365) * 100))


def _parse_spotify_date(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _fetch_top_lists(sp: spotipy.Spotify, time_range: str, limit: int = 25) -> dict:
    top_artists_resp = _backoff(sp.current_user_top_artists, time_range=time_range, limit=limit)
    top_tracks_resp = _backoff(sp.current_user_top_tracks, time_range=time_range, limit=limit)

    top_artists = []
    for artist in top_artists_resp.get("items", []):
        images = artist.get("images") or []
        image_url = images[0]["url"] if images else None
        top_artists.append(
            {
                "id": artist.get("id"),
                "name": artist.get("name"),
                "genres": artist.get("genres") or [],
                "popularity": artist.get("popularity"),
                "image_url": image_url,
            }
        )

    top_tracks = []
    for track in top_tracks_resp.get("items", []):
        album = track.get("album") or {}
        images = album.get("images") or []
        image_url = images[0]["url"] if images else None
        artists = [a.get("name") for a in (track.get("artists") or []) if a.get("name")]
        top_tracks.append(
            {
                "id": track.get("id"),
                "name": track.get("name"),
                "artists": artists,
                "popularity": track.get("popularity"),
                "image_url": image_url,
            }
        )

    return {"top_artists": top_artists, "top_tracks": top_tracks}


def get_dashboard_overview(sp: spotipy.Spotify, time_range: str = "short_term") -> dict:
    if time_range not in VALID_TIME_RANGES:
        time_range = "short_term"

    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"overview:{user_id}:{time_range}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    # Playlist totals and owned count.
    playlists_total = 0
    playlists_owned = 0
    playlist_resp = _backoff(sp.current_user_playlists, limit=50, offset=0)
    playlists_total = int(playlist_resp.get("total", 0))
    while playlist_resp:
        for pl in playlist_resp.get("items", []):
            if (pl.get("owner") or {}).get("id") == user_id:
                playlists_owned += 1
        if playlist_resp.get("next"):
            playlist_resp = _backoff(sp.next, playlist_resp)
        else:
            break

    # Saved tracks total and recent adds (7d/30d), scanning newest-first until older than 30d.
    saved_resp = _backoff(sp.current_user_saved_tracks, limit=50, offset=0)
    saved_total = int(saved_resp.get("total", 0))
    now = datetime.now(timezone.utc)
    cut_7 = now - timedelta(days=7)
    cut_30 = now - timedelta(days=30)
    added_7d = 0
    added_30d = 0
    while saved_resp:
        items = saved_resp.get("items", [])
        stop = False
        for item in items:
            dt = _parse_spotify_date(item.get("added_at") or "")
            if not dt:
                continue
            if dt >= cut_30:
                added_30d += 1
                if dt >= cut_7:
                    added_7d += 1
            else:
                stop = True
                break
        if stop or not saved_resp.get("next"):
            break
        saved_resp = _backoff(sp.next, saved_resp)

    payload = {
        "time_range": time_range,
        "counts": {
            "playlists_total": playlists_total,
            "playlists_owned": playlists_owned,
            "saved_tracks_total": saved_total,
            "added_7d": added_7d,
            "added_30d": added_30d,
        },
        # Top lists are loaded via /stats/top to keep this endpoint fast/reliable.
        "top_artists": [],
        "top_tracks": [],
    }
    return _cache_set(cache_key, payload)


def get_top_lists(sp: spotipy.Spotify, time_range: str = "short_term") -> dict:
    if time_range not in VALID_TIME_RANGES:
        time_range = "short_term"
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"top_lists:{user_id}:{time_range}"
    cached = _cache_get(cache_key)
    if cached:
        return cached
    payload = {"time_range": time_range, **_fetch_top_lists(sp, time_range=time_range, limit=25)}
    return _cache_set(cache_key, payload)


def get_track_longevity(sp: spotipy.Spotify) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"track_longevity:{user_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    ranges = ("short_term", "medium_term", "long_term")
    weights = {"short_term": 1.0, "medium_term": 1.2, "long_term": 1.4}
    tracks_by_id: dict[str, dict] = {}

    for time_range in ranges:
        resp = _backoff(sp.current_user_top_tracks, time_range=time_range, limit=50)
        for idx, track in enumerate(resp.get("items", []) or [], start=1):
            tid = track.get("id")
            if not tid:
                continue
            if tid not in tracks_by_id:
                album = track.get("album") or {}
                images = album.get("images") or []
                image_url = images[0]["url"] if images else None
                artists = [a.get("name") for a in (track.get("artists") or []) if a.get("name")]
                tracks_by_id[tid] = {
                    "id": tid,
                    "name": track.get("name") or "",
                    "artists": artists,
                    "image_url": image_url,
                    "popularity": track.get("popularity") or 0,
                    "ranks": {},
                }
            tracks_by_id[tid]["ranks"][time_range] = idx

    items = []
    for track in tracks_by_id.values():
        ranks = track["ranks"]
        overlap_count = len(ranks)
        rank_score = 0.0
        for r, rank in ranks.items():
            rank_score += (51 - rank) * weights.get(r, 1.0)
        longevity_score = round(overlap_count * 100 + rank_score, 1)

        items.append(
            {
                "id": track["id"],
                "name": track["name"],
                "artists": track["artists"],
                "image_url": track["image_url"],
                "popularity": track["popularity"],
                "overlap_count": overlap_count,
                "present_in": sorted(list(ranks.keys())),
                "ranks": ranks,
                "longevity_score": longevity_score,
            }
        )

    # Prefer tracks appearing in multiple windows, then highest score.
    items.sort(key=lambda x: (x["overlap_count"], x["longevity_score"]), reverse=True)

    payload = {
        "tracks": items[:25],
        "scoring": {
            "base_per_range": 100,
            "rank_formula": "sum((51-rank) * weight)",
            "weights": weights,
        },
    }
    return _cache_set(cache_key, payload, ttl=300)


def get_genre_playlist_recommendations(sp: spotipy.Spotify, time_range: str = "medium_term") -> dict:
    if time_range not in VALID_TIME_RANGES:
        time_range = "medium_term"
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"genre_recs:{user_id}:{time_range}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    top_artists_resp = _backoff(sp.current_user_top_artists, time_range=time_range, limit=30)
    artists = top_artists_resp.get("items", [])

    genre_scores: dict[str, int] = defaultdict(int)
    for idx, artist in enumerate(artists):
        weight = max(1, 30 - idx)
        for genre in artist.get("genres") or []:
            g = (genre or "").strip()
            if g:
                genre_scores[g] += weight

    top_genres = [g for g, _ in sorted(genre_scores.items(), key=lambda kv: kv[1], reverse=True)[:5]]

    recommendations = []
    seen_ids: set[str] = set()
    for genre in top_genres:
        # Query Spotify playlists by genre and keep only unique IDs globally.
        result = _backoff(sp.search, q=genre, type="playlist", limit=8)
        items = (((result or {}).get("playlists") or {}).get("items") or [])
        picks = []
        for playlist in items:
            if not playlist:
                continue
            pid = playlist.get("id")
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            images = playlist.get("images") or []
            image_url = images[0]["url"] if images else None
            picks.append(
                {
                    "id": pid,
                    "name": playlist.get("name") or "",
                    "description": playlist.get("description") or "",
                    "owner_name": (playlist.get("owner") or {}).get("display_name") or "",
                    "url": ((playlist.get("external_urls") or {}).get("spotify") or ""),
                    "open_url": f"https://open.spotify.com/playlist/{pid}",
                    "image_url": image_url,
                }
            )
            if len(picks) >= 4:
                break

        recommendations.append({"genre": genre, "playlists": picks})

    payload = {"time_range": time_range, "genres": top_genres, "recommendations": recommendations}
    return _cache_set(cache_key, payload)


def get_recently_played(sp: spotipy.Spotify) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"recently_played:{user_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    results = _backoff(sp.current_user_recently_played, limit=50)
    items = (results or {}).get("items") or []
    tracks = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        track = item.get("track") or {}
        tid = track.get("id")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        album = track.get("album") or {}
        images = album.get("images") or []
        image_url = images[0]["url"] if images else None
        artists = [a.get("name") for a in (track.get("artists") or []) if a.get("name")]
        tracks.append({
            "id": tid,
            "name": track.get("name") or "",
            "artists": artists,
            "image_url": image_url,
            "played_at": item.get("played_at") or "",
        })

    payload = {"tracks": tracks}
    return _cache_set(cache_key, payload, ttl=60)


def search_artists(sp: spotipy.Spotify, query: str, limit: int = 6) -> dict:
    if not (query or "").strip():
        return {"artists": []}
    result = _backoff(sp.search, q=query.strip(), type="artist", limit=limit)
    artists = []
    for artist in (((result or {}).get("artists") or {}).get("items") or []):
        if not artist:
            continue
        images = artist.get("images") or []
        image_url = images[0]["url"] if images else None
        artists.append({
            "id": artist.get("id") or "",
            "name": artist.get("name") or "",
            "genres": artist.get("genres") or [],
            "popularity": artist.get("popularity") or 0,
            "image_url": image_url,
        })
    return {"artists": artists}


def get_artist_catalog_depth(sp: spotipy.Spotify, artist_id: str) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"catalog:{user_id}:{artist_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    artist_info = _backoff(sp.artist, artist_id) or {}
    artist_name = artist_info.get("name") or ""

    library = _library_track_source(sp, user_id)
    library_track_ids = set(library.get("track_ids") or [])

    all_albums = _artist_albums(sp, artist_id, album_type="album", country="US")

    seen_names: set[str] = set()
    unique_albums = []
    for album in all_albums:
        if not album:
            continue
        name = (album.get("name") or "").strip().lower()
        if name in seen_names:
            continue
        seen_names.add(name)
        images = album.get("images") or []
        image_url = images[0]["url"] if images else None
        unique_albums.append({
            "id": album["id"],
            "name": album.get("name") or "",
            "year": (album.get("release_date") or "")[:4],
            "total_tracks": 0,
            "image_url": image_url,
            "saved_tracks": 0,
            "saved": False,
        })

    unique_albums.sort(key=lambda a: a["year"], reverse=True)

    total_albums = len(unique_albums)
    saved_albums_count = 0
    total_tracks = 0
    saved_tracks_est = 0

    for album in unique_albums:
        tracks_resp = _backoff(sp.album_tracks, album["id"], limit=50)
        album_track_ids: list[str] = []
        while tracks_resp:
            for track in (tracks_resp.get("items") or []):
                tid = (track or {}).get("id")
                if tid:
                    album_track_ids.append(tid)
            tracks_resp = _backoff(sp.next, tracks_resp) if tracks_resp.get("next") else None

        album_total = len(album_track_ids)
        album_saved = sum(1 for tid in album_track_ids if tid in library_track_ids)
        album["total_tracks"] = album_total
        album["saved_tracks"] = album_saved
        album["saved"] = album_saved > 0

        total_tracks += album_total
        saved_tracks_est += album_saved
        if album["saved"]:
            saved_albums_count += 1

    pct = round(saved_tracks_est / total_tracks * 100, 1) if total_tracks else 0.0

    payload = {
        "artist_id": artist_id,
        "artist_name": artist_name,
        "source": library["source"],
        "source_playlist_id": library.get("source_playlist_id"),
        "source_playlist_name": library.get("source_playlist_name"),
        "total_albums": total_albums,
        "saved_albums": saved_albums_count,
        "total_tracks": total_tracks,
        "saved_tracks_est": saved_tracks_est,
        "pct": pct,
        "albums": unique_albums,
    }
    return _cache_set(cache_key, payload, ttl=300)


def get_genre_breakdown(sp: spotipy.Spotify) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"genre_breakdown:{user_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    library = _library_track_source(sp, user_id)
    artist_ids: set[str] = set(library.get("artist_ids") or [])
    scanned = len(library.get("track_ids") or [])

    genre_counts: dict[str, int] = defaultdict(int)
    artist_id_list = list(artist_ids)
    for i in range(0, len(artist_id_list), 50):
        batch = artist_id_list[i:i + 50]
        artists_resp = _backoff(sp.artists, batch)
        for artist in ((artists_resp or {}).get("artists") or []):
            for genre in ((artist or {}).get("genres") or []):
                if genre:
                    genre_counts[genre] += 1

    top = sorted(genre_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]
    total = sum(c for _, c in top)
    genres = [{"genre": g, "count": c, "pct": round(c / total * 100, 1) if total else 0} for g, c in top]

    payload = {
        "genres": genres,
        "total_artists": len(artist_ids),
        "songs_scanned": scanned,
        "source": library["source"],
        "source_playlist_id": library.get("source_playlist_id"),
        "source_playlist_name": library.get("source_playlist_name"),
    }
    return _cache_set(cache_key, payload, ttl=600)


def get_playlist_freshness(sp: spotipy.Spotify) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    cache_key = f"playlist_freshness:{user_id}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    now = datetime.now(timezone.utc)
    playlists = _all_user_playlists(sp)
    owned = [p for p in playlists if (p.get("owner") or {}).get("id") == user_id]
    rows = []
    for p in owned:
        pid = p.get("id")
        if not pid:
            continue
        if _is_excluded_playlist(p):
            continue
        name = p.get("name") or ""
        description = p.get("description") or ""
        track_total = _playlist_track_total(p)
        images = p.get("images") or []
        image_url = ((images[0] or {}).get("url")) if images else None
        last_added = _playlist_last_added_at(sp, pid, track_total)
        if last_added:
            days_since = max(0, (now - last_added).days)
            freshness_score = _freshness_score_from_days(days_since)
            last_added_iso = last_added.isoformat()
        else:
            days_since = 999
            freshness_score = 0
            last_added_iso = None

        rows.append(
            {
                "id": pid,
                "name": name,
                "description": description,
                "track_count": track_total,
                "last_added_at": last_added_iso,
                "days_since_activity": days_since,
                "freshness_score": freshness_score,
                "image_url": image_url,
                "spotify_url": f"https://open.spotify.com/playlist/{pid}",
                "is_vaulted_tagged": _has_vaulted_marker(description),
                "is_liked_tagged": LIKED_TAG.lower() in description.lower(),
                "is_automation": _is_automation_playlist(p),
            }
        )

    rows.sort(key=lambda r: (r["freshness_score"], r["days_since_activity"], r["name"]))
    payload = {
        "playlists": rows,
        "scoring": {
            "method": "linear_decay_365d",
            "description": "Score 100 for very recent activity, decays to 0 by 365 days.",
        },
    }
    return _cache_set(cache_key, payload, ttl=180)


def run_archive_stale_playlists(
    sp: spotipy.Spotify,
    max_freshness_score: int = 30,
    prefix: str = "[Archive]",
    dry_run: bool = False,
) -> dict:
    """Rename stale owned playlists with an archive prefix. dry_run lists them without renaming.

    Automation playlists (vault, liked mirror, monthly picks) are never archived.
    """
    me = _backoff(sp.me)
    user_id = me["id"]
    freshness = get_playlist_freshness(sp)
    candidates = freshness.get("playlists") or []
    threshold = max(0, min(int(max_freshness_score), 100))
    archive_prefix = (prefix or "[Archive]").strip()
    selected: list[dict] = []
    protected: list[str] = []

    for pl in candidates:
        if pl.get("freshness_score", 101) > threshold:
            continue
        name = (pl.get("name") or "").strip()
        pid = pl.get("id")
        if not name or not pid or name.startswith(archive_prefix):
            continue
        if pl.get("is_automation"):
            protected.append(name)
            continue
        selected.append(
            {
                "id": pid,
                "old_name": name,
                "new_name": f"{archive_prefix} {name}".strip(),
                "freshness_score": pl.get("freshness_score"),
                "days_since_activity": pl.get("days_since_activity"),
            }
        )

    if not dry_run:
        for item in selected:
            _backoff(sp.playlist_change_details, playlist_id=item["id"], name=item["new_name"])
        # Clear freshness cache so UI reflects archive names quickly.
        _CACHE.pop(f"playlist_freshness:{user_id}", None)

    return {
        "dry_run": dry_run,
        "threshold": threshold,
        "prefix": archive_prefix,
        "archived_count": 0 if dry_run else len(selected),
        "archived": [] if dry_run else selected,
        "would_archive": selected if dry_run else [],
        "protected": protected,
    }

def run_vaulted_add(
    sp: spotipy.Spotify,
    playlist_name: str = "_vaulted",
    playlist_id: str | None = None,
    dry_run: bool = False,
    confirm_overwrite: bool = False,
) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    playlists = _all_user_playlists(sp)

    existing_playlist = _find_owned_playlist_by_id(playlists, user_id, playlist_id)
    if not existing_playlist:
        existing_playlist = _find_playlist_by_tag(playlists, user_id, VAULTED_TAG)
    if not existing_playlist:
        existing_playlist = _find_owned_playlist_by_name(playlists, user_id, playlist_name)

    if not dry_run and playlist_id:
        explicit = _find_owned_playlist_by_id(playlists, user_id, playlist_id)
        _require_overwrite_confirmation(explicit, VAULTED_TAG, "Vaulted Add", confirm_overwrite)

    if dry_run:
        # Read-only preview: only GET-style calls below; no mutation methods are touched.
        target_id = existing_playlist.get("id") if existing_playlist else None
        all_tracks_p: set[str] = set()
        excluded_p = 0
        for playlist in playlists:
            owner_id = (playlist.get("owner") or {}).get("id")
            if owner_id != user_id:
                continue
            if _is_excluded_playlist(playlist):
                excluded_p += 1
                continue
            if target_id is None or playlist.get("id") != target_id:
                all_tracks_p.update(_playlist_track_ids(sp, playlist["id"]))
        all_tracks_p.update(_liked_track_ids(sp))
        current = set(_playlist_track_ids(sp, target_id)) if target_id else set()
        add_n = len([t for t in (all_tracks_p - current) if t])
        remove_n = len([t for t in (current - all_tracks_p) if t])
        return {
            "dry_run": True,
            "preview": True,
            "playlist_id": target_id,
            "playlist_name": (existing_playlist.get("name") or playlist_name) if existing_playlist else playlist_name,
            "would_create": existing_playlist is None,
            "would_tag": bool(existing_playlist) and not _has_tag(existing_playlist.get("description") or "", VAULTED_TAG),
            "would_add": add_n,
            "would_remove": remove_n,
            "excluded_playlists": excluded_p,
            "tag": VAULTED_TAG,
        }

    if not existing_playlist:
        created = _backoff(
            sp.user_playlist_create,
            user=user_id,
            name=playlist_name,
            public=False,
            description=f"Managed by Spotipy Scripts {VAULTED_TAG}",
        )
        existing_playlist = created
    else:
        # Keep existing description and append automation tag if missing.
        _ensure_playlist_tag(sp, existing_playlist, VAULTED_TAG)

    existing_playlist_id = existing_playlist["id"]
    existing_playlist_name = existing_playlist.get("name") or playlist_name

    all_tracks: set[str] = set()
    excluded = 0
    for playlist in playlists:
        owner_id = (playlist.get("owner") or {}).get("id")
        if owner_id == user_id and _is_excluded_playlist(playlist):
            excluded += 1
        if owner_id == user_id and playlist.get("id") != existing_playlist_id and not _is_excluded_playlist(playlist):
            all_tracks.update(_playlist_track_ids(sp, playlist["id"]))

    all_tracks.update(_liked_track_ids(sp))
    existing = set(_playlist_track_ids(sp, existing_playlist_id))

    to_add = [tid for tid in (all_tracks - existing) if tid]
    to_remove = [tid for tid in (existing - all_tracks) if tid]

    for i in range(0, len(to_add), 100):
        _backoff(sp.playlist_add_items, existing_playlist_id, to_add[i : i + 100])

    for i in range(0, len(to_remove), 100):
        _backoff(sp.playlist_remove_all_occurrences_of_items, existing_playlist_id, to_remove[i : i + 100])

    return {
        "playlist_id": existing_playlist_id,
        "playlist_name": existing_playlist_name,
        "added": len(to_add),
        "removed": len(to_remove),
        "excluded_playlists": excluded,
        "tag": VAULTED_TAG,
    }


def _get_or_create_playlist(
    sp: spotipy.Spotify,
    user_id: str,
    playlist_name: str,
    public: bool = False,
    tag: str | None = None,
    playlist_id: str | None = None,
) -> dict:
    playlists = _all_user_playlists(sp)
    explicit = _find_owned_playlist_by_id(playlists, user_id, playlist_id)
    if explicit:
        if tag:
            _ensure_playlist_tag(sp, explicit, tag)
        return explicit
    if tag:
        tagged = _find_playlist_by_tag(playlists, user_id, tag)
        if tagged:
            return tagged
    named = _find_owned_playlist_by_name(playlists, user_id, playlist_name)
    if named:
        if tag:
            _ensure_playlist_tag(sp, named, tag)
        return named
    description = "Managed by Spotipy Scripts"
    if tag:
        description = f"{description} {tag}"
    created = _backoff(sp.user_playlist_create, user=user_id, name=playlist_name, public=public, description=description)
    return created


def run_liked_add(
    sp: spotipy.Spotify,
    playlist_name: str = "Liked Songs Mirror",
    playlist_id: str | None = None,
    dry_run: bool = False,
    confirm_overwrite: bool = False,
) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    if dry_run:
        # Same resolution order as _get_or_create_playlist, but strictly read-only.
        playlists = _all_user_playlists(sp)
        target = (
            _find_owned_playlist_by_id(playlists, user_id, playlist_id)
            or _find_playlist_by_tag(playlists, user_id, LIKED_TAG)
            or _find_owned_playlist_by_name(playlists, user_id, playlist_name)
        )
        desired_p = _liked_track_ids(sp)
        current_n = len(_playlist_track_ids(sp, target["id"])) if target else 0
        return {
            "dry_run": True,
            "preview": True,
            "playlist_id": target.get("id") if target else None,
            "playlist_name": (target.get("name") or playlist_name) if target else playlist_name,
            "would_create": target is None,
            "would_tag": bool(target) and not _has_tag(target.get("description") or "", LIKED_TAG),
            "current_tracks": current_n,
            "would_remove": current_n,
            "would_replace": min(len(desired_p), 100),
            "would_add": max(len(desired_p) - 100, 0),
            "total_tracks": len(desired_p),
            "tag": LIKED_TAG,
        }
    if playlist_id and not confirm_overwrite:
        explicit = _find_owned_playlist_by_id(_all_user_playlists(sp), user_id, playlist_id)
        _require_overwrite_confirmation(explicit, LIKED_TAG, "Liked Songs Mirror", confirm_overwrite)
    playlist = _get_or_create_playlist(
        sp,
        user_id,
        playlist_name,
        public=False,
        tag=LIKED_TAG,
        playlist_id=playlist_id,
    )
    playlist_id = playlist["id"]
    resolved_playlist_name = playlist.get("name") or playlist_name

    desired = _liked_track_ids(sp)  # API returns newest -> oldest

    head = desired[:100]
    _backoff(sp.playlist_replace_items, playlist_id, head)
    for i in range(100, len(desired), 100):
        _backoff(sp.playlist_add_items, playlist_id, desired[i : i + 100])

    return {"playlist_id": playlist_id, "playlist_name": resolved_playlist_name, "total_tracks": len(desired), "tag": LIKED_TAG}


def get_automation_targets(sp: spotipy.Spotify) -> dict:
    me = _backoff(sp.me)
    user_id = me["id"]
    playlists = _all_user_playlists(sp)
    owned = [p for p in playlists if (p.get("owner") or {}).get("id") == user_id]

    def resolve_default(tag: str, fallback_name: str) -> tuple[str, dict | None]:
        tagged = _find_playlist_by_tag(owned, user_id, tag)
        if tagged:
            return "tag", tagged
        named = _find_owned_playlist_by_name(owned, user_id, fallback_name)
        if named:
            return "name", named
        return "none", None

    liked_match, liked_default = resolve_default(LIKED_TAG, "liked songs mirror")
    vaulted_match, vaulted_default = resolve_default(VAULTED_TAG, "_vaulted")

    options = []
    for playlist in owned:
        options.append(
            {
                "id": playlist.get("id"),
                "name": playlist.get("name") or "",
                "description": playlist.get("description") or "",
            }
        )

    return {
        "playlists": options,
        "liked": {
            "tag": LIKED_TAG,
            "name_fallback": "Liked Songs Mirror",
            "matched_by": liked_match,
            "default_playlist_id": liked_default.get("id") if liked_default else None,
            "default_playlist_name": liked_default.get("name") if liked_default else None,
        },
        "vaulted": {
            "tag": VAULTED_TAG,
            "name_fallback": "_vaulted",
            "matched_by": vaulted_match,
            "default_playlist_id": vaulted_default.get("id") if vaulted_default else None,
            "default_playlist_name": vaulted_default.get("name") if vaulted_default else None,
        },
    }
