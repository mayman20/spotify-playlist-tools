"""Listening history: stored plays, the recently-played collector, and listening stats.

Spotify's recently-played endpoint only returns the last 50 plays, so weekly minutes and
time-of-day patterns require saving plays over time. Plays come from two sources:
  - "recent": the collector (`collect_recent_plays`), run on a schedule and on dashboard loads.
    Minutes are estimated from track duration (Spotify does not report how long you listened).
  - "import": Spotify's Extended Streaming History export, which includes exact ms_played.
"""

import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from .config import Settings
from .db import _sqlite_path, _use_sqlite
from .spotify_auth import get_spotify_client_for_user

# Extended-history entries shorter than this are skips, not listens (Spotify Wrapped uses 30 s).
MIN_IMPORT_MS = 30_000

_PLAYS_DDL = """
CREATE TABLE IF NOT EXISTS plays (
    spotify_user_id TEXT NOT NULL,
    played_at {ts} NOT NULL,
    track_id TEXT,
    track_name TEXT NOT NULL,
    artist_name TEXT NOT NULL,
    album_name TEXT,
    ms_played INTEGER NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (spotify_user_id, played_at)
)
"""

_COLUMNS = ("played_at", "track_id", "track_name", "artist_name", "album_name", "ms_played", "source")


def _execute(settings: Settings, sql: str, params: tuple = (), *, many: list[tuple] | None = None, fetch: bool = False):
    """Run one statement on SQLite or PostgreSQL. SQL uses %s placeholders."""
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            sql_lite = sql.replace("%s", "?")
            if many is not None:
                before = conn.total_changes
                conn.executemany(sql_lite, many)
                return conn.total_changes - before
            cur = conn.execute(sql_lite, params)
            return cur.fetchall() if fetch else cur.rowcount
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            if many is not None:
                # psycopg 3 pipelines executemany; rowcount is the total across all rows.
                cur.executemany(sql, many)
                total = cur.rowcount
                conn.commit()
                return max(total, 0)
            cur.execute(sql, params)
            result = cur.fetchall() if fetch else cur.rowcount
            conn.commit()
            return result


def _as_utc(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _store_ts(settings: Settings, dt: datetime):
    # SQLite stores fixed-width UTC ISO text so string ordering matches time ordering.
    dt = _as_utc(dt)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00") if _use_sqlite(settings) else dt


def init_history(settings: Settings) -> None:
    ts_type = "TEXT" if _use_sqlite(settings) else "TIMESTAMPTZ"
    _execute(settings, _PLAYS_DDL.format(ts=ts_type))


def insert_plays(settings: Settings, spotify_user_id: str, plays: list[dict]) -> int:
    """Insert plays, ignoring ones already stored (same user + played_at). Returns rows inserted."""
    if not plays:
        return 0
    rows = [
        (
            spotify_user_id,
            _store_ts(settings, p["played_at"]),
            p.get("track_id"),
            p["track_name"],
            p["artist_name"],
            p.get("album_name"),
            int(p["ms_played"]),
            p["source"],
        )
        for p in plays
    ]
    sql = (
        "INSERT INTO plays (spotify_user_id, played_at, track_id, track_name, artist_name, album_name, ms_played, source)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (spotify_user_id, played_at) DO NOTHING"
    )
    return _execute(settings, sql, many=rows)


def latest_played_at(settings: Settings, spotify_user_id: str, source: str | None = None) -> datetime | None:
    sql = "SELECT MAX(played_at) FROM plays WHERE spotify_user_id = %s"
    params: tuple = (spotify_user_id,)
    if source:
        sql += " AND source = %s"
        params += (source,)
    rows = _execute(settings, sql, params, fetch=True)
    value = rows[0][0] if rows else None
    return _as_utc(value) if value else None


def earliest_played_at(settings: Settings, spotify_user_id: str, source: str | None = None) -> datetime | None:
    sql = "SELECT MIN(played_at) FROM plays WHERE spotify_user_id = %s"
    params: tuple = (spotify_user_id,)
    if source:
        sql += " AND source = %s"
        params += (source,)
    rows = _execute(settings, sql, params, fetch=True)
    value = rows[0][0] if rows else None
    return _as_utc(value) if value else None


def fetch_plays(settings: Settings, spotify_user_id: str, since: datetime | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(_COLUMNS)} FROM plays WHERE spotify_user_id = %s"
    params: tuple = (spotify_user_id,)
    if since is not None:
        sql += " AND played_at >= %s"
        params += (_store_ts(settings, since),)
    sql += " ORDER BY played_at"
    rows = _execute(settings, sql, params, fetch=True)
    plays = []
    for row in rows:
        play = dict(zip(_COLUMNS, row))
        play["played_at"] = _as_utc(play["played_at"])
        plays.append(play)
    return plays


def count_plays(settings: Settings, spotify_user_id: str) -> dict:
    rows = _execute(
        settings,
        "SELECT source, COUNT(*) FROM plays WHERE spotify_user_id = %s GROUP BY source",
        (spotify_user_id,),
        fetch=True,
    )
    return {source: int(count) for source, count in rows}


def list_user_ids(settings: Settings) -> list[str]:
    rows = _execute(settings, "SELECT spotify_user_id FROM spotify_user_tokens", fetch=True)
    return [row[0] for row in rows]


# ── Parsing ────────────────────────────────────────────────────────────────────


def parse_recent_items(items: list[dict]) -> list[dict]:
    """Convert recently-played API items to play rows (minutes estimated from track duration)."""
    plays = []
    for item in items or []:
        track = (item or {}).get("track") or {}
        played_at = (item or {}).get("played_at")
        if not played_at or not track.get("name"):
            continue
        artists = [a.get("name") for a in (track.get("artists") or []) if a.get("name")]
        plays.append(
            {
                "played_at": _as_utc(played_at),
                "track_id": track.get("id"),
                "track_name": track["name"],
                "artist_name": ", ".join(artists) or "Unknown artist",
                "album_name": (track.get("album") or {}).get("name"),
                "ms_played": int(track.get("duration_ms") or 0),
                "source": "recent",
            }
        )
    return plays


def parse_extended_history(entries: list[dict], before: datetime | None = None) -> list[dict]:
    """Convert Spotify Extended Streaming History entries (music only) to play rows.

    Entries under 30 s are skipped as skips. `ts` marks when playback ended, so the start time is
    ts - ms_played. Entries at or after `before` are dropped so imported history does not double
    count plays the collector already saved.
    """
    plays = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        track_name = entry.get("master_metadata_track_name")
        ms_played = entry.get("ms_played")
        ts = entry.get("ts")
        if not track_name or not ts or not isinstance(ms_played, int) or ms_played < MIN_IMPORT_MS:
            continue
        try:
            started = _as_utc(ts) - timedelta(milliseconds=ms_played)
        except ValueError:
            continue
        if before is not None and started >= before:
            continue
        uri = entry.get("spotify_track_uri") or ""
        plays.append(
            {
                "played_at": started,
                "track_id": uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else None,
                "track_name": track_name,
                "artist_name": entry.get("master_metadata_album_artist_name") or "Unknown artist",
                "album_name": entry.get("master_metadata_album_album_name"),
                "ms_played": ms_played,
                "source": "import",
            }
        )
    return plays


# ── Collector ──────────────────────────────────────────────────────────────────


def collect_recent_plays(settings: Settings, spotify_user_id: str) -> int:
    """Save any recently-played tracks newer than the last stored one. Returns plays inserted."""
    sp, _row = get_spotify_client_for_user(settings, spotify_user_id)
    last = latest_played_at(settings, spotify_user_id, source="recent")
    kwargs = {"limit": 50}
    if last is not None:
        kwargs["after"] = int(last.timestamp() * 1000)
    response = sp.current_user_recently_played(**kwargs) or {}
    return insert_plays(settings, spotify_user_id, parse_recent_items(response.get("items") or []))


# ── Stats ──────────────────────────────────────────────────────────────────────

DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAYPARTS = (
    ("Late night", range(0, 5)),
    ("Morning", range(5, 12)),
    ("Afternoon", range(12, 17)),
    ("Evening", range(17, 24)),
)


def resolve_timezone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "America/New_York")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/New_York")


def _minutes(ms: int) -> float:
    return round(ms / 60000, 1)


def compute_listening_stats(plays: list[dict], tz: ZoneInfo, now: datetime, days: int = 30) -> dict:
    """Aggregate stored plays into the Listening Explorer payload.

    `plays` should cover at least the last max(days, 28) days plus the prior week. Windows are
    calendar days in the user's timezone; "this week" is the last 7 days including today.
    """
    now_local = _as_utc(now).astimezone(tz)
    today = now_local.date()
    local = [(p, p["played_at"].astimezone(tz)) for p in plays]

    def total_ms(start: date, end: date) -> int:
        return sum(p["ms_played"] for p, dt in local if start <= dt.date() <= end)

    def count(start: date, end: date) -> int:
        return sum(1 for _, dt in local if start <= dt.date() <= end)

    week_start = today - timedelta(days=6)
    prev_start, prev_end = week_start - timedelta(days=7), week_start - timedelta(days=1)
    month_start = today - timedelta(days=29)

    # Daily series for the requested window.
    daily_ms: dict[date, int] = defaultdict(int)
    daily_plays: dict[date, int] = defaultdict(int)
    for p, dt in local:
        daily_ms[dt.date()] += p["ms_played"]
        daily_plays[dt.date()] += 1
    window_start = today - timedelta(days=days - 1)
    daily = [
        {
            "date": d.isoformat(),
            "label": d.strftime("%a %-d"),
            "minutes": _minutes(daily_ms.get(d, 0)),
            "plays": daily_plays.get(d, 0),
        }
        for d in (window_start + timedelta(days=i) for i in range(days))
    ]

    # Heatmap, top lists and dayparts over the same window.
    in_window = [(p, dt) for p, dt in local if window_start <= dt.date() <= today]
    grid = [[0.0] * 24 for _ in range(7)]
    track_ms: dict[tuple, int] = defaultdict(int)
    track_plays: dict[tuple, int] = defaultdict(int)
    artist_ms: dict[str, int] = defaultdict(int)
    daypart_ms = {name: 0 for name, _ in DAYPARTS}
    for p, dt in in_window:
        grid[dt.weekday()][dt.hour] += p["ms_played"] / 60000
        key = (p["track_name"], p["artist_name"], p.get("track_id"))
        track_ms[key] += p["ms_played"]
        track_plays[key] += 1
        artist_ms[p["artist_name"].split(", ")[0]] += p["ms_played"]
        for name, hours in DAYPARTS:
            if dt.hour in hours:
                daypart_ms[name] += p["ms_played"]
    grid = [[round(v, 1) for v in row] for row in grid]
    window_total = sum(p["ms_played"] for p, _ in in_window) or 0

    top_tracks = [
        {"name": k[0], "artist": k[1], "track_id": k[2], "minutes": _minutes(ms), "plays": track_plays[k]}
        for k, ms in sorted(track_ms.items(), key=lambda kv: kv[1], reverse=True)[:10]
    ]
    top_artists = [
        {"name": name, "minutes": _minutes(ms)}
        for name, ms in sorted(artist_ms.items(), key=lambda kv: kv[1], reverse=True)[:10]
    ]
    dayparts = [
        {"name": name, "minutes": _minutes(ms), "share": round(ms / window_total, 3) if window_total else 0.0}
        for name, ms in daypart_ms.items()
    ]

    # Streak: consecutive days with plays ending today (or yesterday if nothing yet today).
    played_days = set(daily_ms)
    cursor = today if today in played_days else today - timedelta(days=1)
    streak = 0
    while cursor in played_days:
        streak += 1
        cursor -= timedelta(days=1)

    peak_cell = max(((d, h, grid[d][h]) for d in range(7) for h in range(24)), key=lambda c: c[2])
    week_ms, prev_ms = total_ms(week_start, today), total_ms(prev_start, prev_end)
    first = min((p["played_at"] for p in plays), default=None)
    sources = sorted({p["source"] for p in plays})

    return {
        "timezone": str(tz.key),
        "days": days,
        "totals": {
            "today_minutes": _minutes(total_ms(today, today)),
            "week_minutes": _minutes(week_ms),
            "prev_week_minutes": _minutes(prev_ms),
            "week_change": round((week_ms - prev_ms) / prev_ms, 3) if prev_ms else None,
            "month_minutes": _minutes(total_ms(month_start, today)),
            "week_plays": count(week_start, today),
            "window_minutes": _minutes(window_total),
            "window_plays": len(in_window),
            "daily_average_minutes": _minutes(window_total / days),
        },
        "streak_days": streak,
        "daily": daily,
        "heatmap": {"day_labels": DAY_LABELS, "grid": grid, "max_cell": max(max(r) for r in grid)},
        "peak": {"day": DAY_LABELS[peak_cell[0]], "hour": peak_cell[1]} if peak_cell[2] > 0 else None,
        "dayparts": dayparts,
        "top_tracks": top_tracks,
        "top_artists": top_artists,
        "tracking_since": first.isoformat() if first else None,
        "sources": sources,
        "minutes_are_estimates": "recent" in sources,
    }
