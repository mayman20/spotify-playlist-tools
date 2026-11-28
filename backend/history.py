"""Listening history: stored plays, the recently-played collector, and listening stats.

Spotify's recently-played endpoint only returns the last 50 plays, so weekly minutes and
time-of-day patterns require saving plays over time. Plays come from two sources:
  - "recent": the collector (`collect_recent_plays`), run hourly and on dashboard loads.
    Minutes are estimated from track duration (Spotify does not report how long you listened).
  - "import": Spotify's Extended Streaming History export, with exact ms_played plus skip,
    shuffle, platform, country and start/end reasons. Imported plays replace matching
    collected plays, because they are exact.

A "play" (for counts and rankings) is at least 30 seconds of listening, like Spotify Wrapped.
Minutes include every second listened, skips included.
"""

import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg

from .config import Settings
from .db import _sqlite_path, _use_sqlite
from .spotify_auth import get_spotify_client_for_user

MIN_PLAY_MS = 30_000
# How far apart a collected play and an imported play can be and still be the same listen.
MATCH_WINDOW = timedelta(minutes=3)

# (column, sqlite type, postgres type). The first rows form the original table; the rest were
# added later and are created with ALTER TABLE on existing databases.
_BASE_COLUMNS = (
    ("spotify_user_id", "TEXT NOT NULL", "TEXT NOT NULL"),
    ("played_at", "TEXT NOT NULL", "TIMESTAMPTZ NOT NULL"),
    ("track_id", "TEXT", "TEXT"),
    ("track_name", "TEXT NOT NULL", "TEXT NOT NULL"),
    ("artist_name", "TEXT NOT NULL", "TEXT NOT NULL"),
    ("album_name", "TEXT", "TEXT"),
    ("ms_played", "INTEGER NOT NULL", "INTEGER NOT NULL"),
    ("source", "TEXT NOT NULL", "TEXT NOT NULL"),
)
_EXTRA_COLUMNS = (
    ("primary_artist", "TEXT", "TEXT"),
    ("context_type", "TEXT", "TEXT"),
    ("context_uri", "TEXT", "TEXT"),
    ("skipped", "INTEGER", "BOOLEAN"),
    ("shuffle", "INTEGER", "BOOLEAN"),
    ("platform", "TEXT", "TEXT"),
    ("conn_country", "TEXT", "TEXT"),
    ("reason_start", "TEXT", "TEXT"),
    ("reason_end", "TEXT", "TEXT"),
    ("offline", "INTEGER", "BOOLEAN"),
    ("incognito", "INTEGER", "BOOLEAN"),
)
_INSERT_COLUMNS = tuple(c for c, _, _ in _BASE_COLUMNS + _EXTRA_COLUMNS)
# Columns returned by fetch_plays (everything except the user id).
_COLUMNS = _INSERT_COLUMNS[1:]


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
    sqlite = _use_sqlite(settings)
    columns = ", ".join(f"{name} {lite if sqlite else pg}" for name, lite, pg in _BASE_COLUMNS + _EXTRA_COLUMNS)
    _execute(settings, f"CREATE TABLE IF NOT EXISTS plays ({columns}, PRIMARY KEY (spotify_user_id, played_at))")
    if sqlite:
        existing = {row[1] for row in _execute(settings, "PRAGMA table_info(plays)", fetch=True)}
        for name, lite, _pg in _EXTRA_COLUMNS:
            if name not in existing:
                _execute(settings, f"ALTER TABLE plays ADD COLUMN {name} {lite}")
    else:
        for name, _lite, pg in _EXTRA_COLUMNS:
            _execute(settings, f"ALTER TABLE plays ADD COLUMN IF NOT EXISTS {name} {pg}")


def insert_plays(settings: Settings, spotify_user_id: str, plays: list[dict]) -> int:
    """Insert plays, ignoring ones already stored (same user + played_at). Returns rows inserted."""
    if not plays:
        return 0
    rows = []
    for p in plays:
        values = [spotify_user_id, _store_ts(settings, p["played_at"])]
        values += [p.get(col) for col in _INSERT_COLUMNS[2:]]
        values[_INSERT_COLUMNS.index("ms_played")] = int(p["ms_played"])
        rows.append(tuple(values))
    placeholders = ", ".join(["%s"] * len(_INSERT_COLUMNS))
    sql = (
        f"INSERT INTO plays ({', '.join(_INSERT_COLUMNS)}) VALUES ({placeholders})"
        " ON CONFLICT (spotify_user_id, played_at) DO NOTHING"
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


def first_played_at(settings: Settings, spotify_user_id: str) -> datetime | None:
    rows = _execute(settings, "SELECT MIN(played_at) FROM plays WHERE spotify_user_id = %s", (spotify_user_id,), fetch=True)
    value = rows[0][0] if rows else None
    return _as_utc(value) if value else None


def fetch_plays(settings: Settings, spotify_user_id: str, since: datetime | None = None) -> list[dict]:
    """All stored columns as dicts, oldest first. For small ranges; stats use fetch_stat_rows."""
    sql = f"SELECT {', '.join(_COLUMNS)} FROM plays WHERE spotify_user_id = %s"
    params: tuple = (spotify_user_id,)
    if since is not None:
        sql += " AND played_at >= %s"
        params += (_store_ts(settings, since),)
    sql += " ORDER BY played_at"
    plays = []
    for row in _execute(settings, sql, params, fetch=True):
        play = dict(zip(_COLUMNS, row))
        play["played_at"] = _as_utc(play["played_at"])
        plays.append(play)
    return plays


STAT_COLUMNS = ("played_at", "ms_played", "track_id", "track_name", "artist_name", "primary_artist", "source")


def fetch_stat_rows(settings: Settings, spotify_user_id: str, since: datetime | None = None) -> list[tuple]:
    """Lean tuples (see STAT_COLUMNS) so lifetime histories fit in a small server's memory."""
    sql = f"SELECT {', '.join(STAT_COLUMNS)} FROM plays WHERE spotify_user_id = %s"
    params: tuple = (spotify_user_id,)
    if since is not None:
        sql += " AND played_at >= %s"
        params += (_store_ts(settings, since),)
    return _execute(settings, sql, params, fetch=True)


def fetch_play_days(settings: Settings, spotify_user_id: str, since: datetime) -> list:
    """played_at values since a time, for long streaks."""
    rows = _execute(
        settings,
        "SELECT played_at FROM plays WHERE spotify_user_id = %s AND played_at >= %s",
        (spotify_user_id, _store_ts(settings, since)),
        fetch=True,
    )
    return [row[0] for row in rows]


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


def _norm(name: str | None) -> str:
    return " ".join((name or "").casefold().split())


def remove_recent_duplicates(settings: Settings, spotify_user_id: str, plays: list[dict]) -> int:
    """Delete collected ("recent") plays that an imported play covers, so imports win.

    A collected play matches when it has the same track name and its timestamp falls within the
    imported listen (start to end) give or take MATCH_WINDOW. Collected plays with no imported
    match are kept, which fills gaps in an incomplete export.
    """
    if not plays:
        return 0
    spans: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    lo = hi = None
    for p in plays:
        start = _as_utc(p["played_at"])
        end = start + timedelta(milliseconds=int(p["ms_played"]))
        spans[_norm(p["track_name"])].append((start - MATCH_WINDOW, end + MATCH_WINDOW))
        lo = start if lo is None or start < lo else lo
        hi = end if hi is None or end > hi else hi
    rows = _execute(
        settings,
        "SELECT played_at, track_name FROM plays WHERE spotify_user_id = %s AND source = 'recent'"
        " AND played_at >= %s AND played_at <= %s",
        (spotify_user_id, _store_ts(settings, lo - MATCH_WINDOW), _store_ts(settings, hi + MATCH_WINDOW)),
        fetch=True,
    )
    doomed = []
    for played_at, track_name in rows:
        moment = _as_utc(played_at)
        if any(a <= moment <= b for a, b in spans.get(_norm(track_name), ())):
            doomed.append((spotify_user_id, played_at))
    if not doomed:
        return 0
    return _execute(
        settings,
        "DELETE FROM plays WHERE spotify_user_id = %s AND source = 'recent' AND played_at = %s",
        many=doomed,
    )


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
        context = (item or {}).get("context") or {}
        plays.append(
            {
                "played_at": _as_utc(played_at),
                "track_id": track.get("id"),
                "track_name": track["name"],
                "artist_name": ", ".join(artists) or "Unknown artist",
                "primary_artist": artists[0] if artists else "Unknown artist",
                "album_name": (track.get("album") or {}).get("name"),
                "ms_played": int(track.get("duration_ms") or 0),
                "source": "recent",
                "context_type": context.get("type"),
                "context_uri": context.get("uri"),
            }
        )
    return plays


def _optional_bool(value):
    return value if isinstance(value, bool) else None


def parse_extended_history(entries: list[dict]) -> list[dict]:
    """Convert Spotify Extended Streaming History entries (music only) to play rows.

    `ts` marks when playback ended, so the start time is ts - ms_played. Short listens are kept
    (for skip analysis); counts and rankings ignore them. IP address and user agent are never
    stored.
    """
    plays = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        track_name = entry.get("master_metadata_track_name")
        ms_played = entry.get("ms_played")
        ts = entry.get("ts")
        if not track_name or not ts or not isinstance(ms_played, int) or ms_played <= 0:
            continue
        try:
            started = _as_utc(ts) - timedelta(milliseconds=ms_played)
        except ValueError:
            continue
        uri = entry.get("spotify_track_uri") or ""
        artist = entry.get("master_metadata_album_artist_name") or "Unknown artist"
        plays.append(
            {
                "played_at": started,
                "track_id": uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else None,
                "track_name": track_name,
                "artist_name": artist,
                "primary_artist": artist,
                "album_name": entry.get("master_metadata_album_album_name"),
                "ms_played": ms_played,
                "source": "import",
                "skipped": _optional_bool(entry.get("skipped")),
                "shuffle": _optional_bool(entry.get("shuffle")),
                "platform": entry.get("platform"),
                "conn_country": entry.get("conn_country"),
                "reason_start": entry.get("reason_start"),
                "reason_end": entry.get("reason_end"),
                "offline": _optional_bool(entry.get("offline")),
                "incognito": _optional_bool(entry.get("incognito_mode")),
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


def _minutes(ms: float) -> float:
    return round(ms / 60000, 1)


def play_dates(moments, tz: ZoneInfo) -> set[date]:
    """Local calendar dates for a list of stored played_at values."""
    return {_as_utc(m).astimezone(tz).date() for m in moments}


def compute_streak(play_days: set[date], today: date) -> int:
    """Consecutive days with music ending today (or yesterday, if nothing yet today)."""
    cursor = today if today in play_days else today - timedelta(days=1)
    streak = 0
    while cursor in play_days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def _bucket(d: date, granularity: str) -> date:
    if granularity == "week":
        return d - timedelta(days=d.weekday())
    if granularity == "month":
        return d.replace(day=1)
    return d


def _bucket_label(d: date, granularity: str) -> str:
    if granularity == "month":
        return d.strftime("%b %Y")
    if granularity == "week":
        return d.strftime("%b %-d")
    return d.strftime("%a %-d")


def _series(daily_ms: dict, daily_plays: dict, start: date, end: date, granularity: str) -> list[dict]:
    buckets: dict[date, list[int]] = {}
    d = start
    while d <= end:
        key = _bucket(d, granularity)
        bucket = buckets.setdefault(key, [0, 0])
        bucket[0] += daily_ms.get(d, 0)
        bucket[1] += daily_plays.get(d, 0)
        d += timedelta(days=1)
    return [
        {"date": key.isoformat(), "label": _bucket_label(key, granularity), "minutes": _minutes(ms), "plays": plays}
        for key, (ms, plays) in buckets.items()
    ]


def compute_listening_stats(rows, tz: ZoneInfo, now: datetime, days: int = 30) -> dict:
    """Aggregate stored plays into the Listening Explorer payload in one pass.

    rows: tuples in STAT_COLUMNS order (or dicts with those keys). days=0 means all time. For a
    finite window, rows should cover at least the last max(days, 30) + 7 days so the week, prior
    week and 30-day totals are complete.
    """
    now_local = _as_utc(now).astimezone(tz)
    today = now_local.date()
    window_start = None if days == 0 else today - timedelta(days=days - 1)
    week_start = today - timedelta(days=6)
    prev_start, prev_end = week_start - timedelta(days=7), week_start - timedelta(days=1)
    month_start = today - timedelta(days=29)

    daily_ms: dict[date, int] = defaultdict(int)
    daily_plays: dict[date, int] = defaultdict(int)
    grid = [[0.0] * 24 for _ in range(7)]
    track_ms: dict = defaultdict(int)
    track_plays: dict = defaultdict(int)
    track_meta: dict = {}
    artist_ms: dict[str, int] = defaultdict(int)
    window_ms = window_plays = 0
    first: datetime | None = None
    sources: set[str] = set()

    for row in rows:
        if isinstance(row, dict):
            row = tuple(row.get(c) for c in STAT_COLUMNS)
        played_at, ms, track_id, name, artist, primary, source = row
        ms = int(ms or 0)
        moment = _as_utc(played_at)
        local = moment.astimezone(tz)
        day = local.date()
        is_play = ms >= MIN_PLAY_MS
        daily_ms[day] += ms
        daily_plays[day] += is_play
        sources.add(source)
        if first is None or moment < first:
            first = moment
        if window_start is not None and not (window_start <= day <= today):
            continue
        window_ms += ms
        window_plays += is_play
        grid[local.weekday()][local.hour] += ms / 60000
        lead = primary or artist or "Unknown artist"
        key = track_id or (_norm(name), _norm(lead))
        track_ms[key] += ms
        track_plays[key] += is_play
        track_meta.setdefault(key, (name, lead, track_id))
        artist_ms[lead] += ms

    first_day = first.astimezone(tz).date() if first else today
    span_start = window_start if window_start is not None else first_day
    span_days = (today - span_start).days + 1
    granularity = "day" if span_days <= 120 else "week" if span_days <= 730 else "month"
    tracked_days = max(1, (today - max(span_start, first_day)).days + 1)

    def total(start: date, end: date, table: dict) -> int:
        return sum(v for d, v in table.items() if start <= d <= end)

    grid = [[round(v, 1) for v in row] for row in grid]
    daypart_minutes = {name: sum(grid[d][h] for d in range(7) for h in hours) for name, hours in DAYPARTS}
    window_minutes = sum(daypart_minutes.values())
    peak = max(((d, h, grid[d][h]) for d in range(7) for h in range(24)), key=lambda c: c[2])
    week_ms, prev_ms = total(week_start, today, daily_ms), total(prev_start, prev_end, daily_ms)

    top_tracks = [
        {
            "name": track_meta[k][0],
            "artist": track_meta[k][1],
            "track_id": track_meta[k][2],
            "minutes": _minutes(ms),
            "plays": track_plays[k],
        }
        for k, ms in sorted(track_ms.items(), key=lambda kv: kv[1], reverse=True)[:10]
    ]

    return {
        "timezone": str(tz.key),
        "days": days,
        "granularity": granularity,
        "totals": {
            "today_minutes": _minutes(daily_ms.get(today, 0)),
            "week_minutes": _minutes(week_ms),
            "prev_week_minutes": _minutes(prev_ms),
            "week_change": round((week_ms - prev_ms) / prev_ms, 3) if prev_ms else None,
            "month_minutes": _minutes(total(month_start, today, daily_ms)),
            "week_plays": total(week_start, today, daily_plays),
            "month_plays": total(month_start, today, daily_plays),
            "window_minutes": _minutes(window_ms),
            "window_plays": window_plays,
            "tracked_days": tracked_days,
            "daily_average_minutes": _minutes(window_ms / tracked_days),
        },
        "streak_days": compute_streak({d for d, v in daily_ms.items() if v > 0}, today),
        "daily": _series(daily_ms, daily_plays, span_start, today, granularity),
        "heatmap": {"day_labels": DAY_LABELS, "grid": grid, "max_cell": max(max(r) for r in grid)},
        "peak": {"day": DAY_LABELS[peak[0]], "hour": peak[1]} if peak[2] > 0 else None,
        "dayparts": [
            {
                "name": name,
                "minutes": round(minutes, 1),
                "share": round(minutes / window_minutes, 3) if window_minutes else 0.0,
            }
            for name, minutes in daypart_minutes.items()
        ],
        "top_tracks": top_tracks,
        "top_artists": [
            {"name": name, "minutes": _minutes(ms)}
            for name, ms in sorted(artist_ms.items(), key=lambda kv: kv[1], reverse=True)[:10]
        ],
        "tracking_since": first.isoformat() if first else None,
        "sources": sorted(sources),
        "minutes_are_estimates": "recent" in sources,
    }
