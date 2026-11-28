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
from contextlib import contextmanager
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


class Tx:
    """One open transaction on SQLite or PostgreSQL. SQL uses %s placeholders."""

    def __init__(self, handle, sqlite: bool):
        self._h, self.sqlite = handle, sqlite

    def _sql(self, sql: str) -> str:
        return sql.replace("%s", "?") if self.sqlite else sql

    def execute(self, sql: str, params: tuple = ()) -> int:
        cur = self._h.execute(self._sql(sql), params) if self.sqlite else self._h.execute(sql, params)
        return cur.rowcount

    def executemany(self, sql: str, rows: list[tuple]) -> int:
        if not rows:
            return 0
        if self.sqlite:
            before = self._h.total_changes
            self._h.executemany(self._sql(sql), rows)
            return self._h.total_changes - before
        self._h.executemany(sql, rows)
        return max(self._h.rowcount, 0)

    def fetchall(self, sql: str, params: tuple = ()) -> list:
        if self.sqlite:
            return self._h.execute(self._sql(sql), params).fetchall()
        self._h.execute(sql, params)
        return self._h.fetchall()

    def account_locked(self, spotify_user_id: str) -> bool:
        """True if the user's token row exists, locking it until commit (Postgres FOR SHARE;
        SQLite's BEGIN IMMEDIATE already holds the write lock). DELETE /me/data deletes the
        token row first, so it either waits for this transaction or makes this return False."""
        sql = "SELECT 1 FROM spotify_user_tokens WHERE spotify_user_id = %s" + ("" if self.sqlite else " FOR SHARE")
        return bool(self.fetchall(sql, (spotify_user_id,)))


@contextmanager
def transaction(settings: Settings):
    """Run several statements atomically; commits on success, rolls back on error."""
    if _use_sqlite(settings):
        conn = sqlite3.connect(_sqlite_path(settings), timeout=30, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield Tx(conn, True)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return
    with psycopg.connect(settings.database_url) as conn:  # commits on clean exit, rolls back on error
        with conn.cursor() as cur:
            yield Tx(cur, False)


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


def insert_plays(settings: Settings, spotify_user_id: str, plays: list[dict], require_account: bool = False) -> int:
    """Insert plays, ignoring ones already stored (same user + played_at). Returns rows inserted.

    require_account=True writes only while the user's token row exists, so a collection that
    was already running cannot re-create data right after DELETE /me/data.
    """
    if not plays:
        return 0
    rows = []
    for p in plays:
        values = [spotify_user_id, _store_ts(settings, p["played_at"])]
        values += [p.get(col) for col in _INSERT_COLUMNS[2:]]
        values[_INSERT_COLUMNS.index("ms_played")] = int(p["ms_played"])
        if require_account:
            values.append(spotify_user_id)
        rows.append(tuple(values))
    placeholders = ", ".join(["%s"] * len(_INSERT_COLUMNS))
    if require_account:
        sql = (
            f"INSERT INTO plays ({', '.join(_INSERT_COLUMNS)}) SELECT {placeholders}"
            " WHERE EXISTS (SELECT 1 FROM spotify_user_tokens WHERE spotify_user_id = %s)"
            " ON CONFLICT (spotify_user_id, played_at) DO NOTHING"
        )
    else:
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


def iter_plays(settings: Settings, spotify_user_id: str, batch: int = 5000):
    """Every stored play as a dict, oldest first, streamed so exports never load all rows."""
    sql = f"SELECT {', '.join(_COLUMNS)} FROM plays WHERE spotify_user_id = %s ORDER BY played_at"
    if _use_sqlite(settings):
        # Starlette advances sync generators on worker threads, which can differ per chunk.
        conn = sqlite3.connect(_sqlite_path(settings), check_same_thread=False)
        try:
            for row in conn.execute(sql.replace("%s", "?"), (spotify_user_id,)):
                yield _export_row(row)
        finally:
            conn.close()
        return
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor(name="export_plays") as cur:
            cur.itersize = batch
            cur.execute(sql, (spotify_user_id,))
            for row in cur:
                yield _export_row(row)


def _export_row(row) -> dict:
    play = dict(zip(_COLUMNS, row))
    play["played_at"] = _as_utc(play["played_at"]).isoformat()
    for key in ("skipped", "shuffle", "offline", "incognito"):
        if play.get(key) is not None:
            play[key] = bool(play[key])
    return play


def delete_user_plays(settings: Settings, spotify_user_id: str) -> int:
    return _execute(settings, "DELETE FROM plays WHERE spotify_user_id = %s", (spotify_user_id,))


def drop_imported_matches(settings: Settings, spotify_user_id: str, plays: list[dict]) -> list[dict]:
    """Remove collected plays that an imported play already covers (the inverse of
    remove_recent_duplicates), so re-reading the last 50 plays never double counts a listen
    that an import replaced."""
    if not plays:
        return plays
    moments = [_as_utc(p["played_at"]) for p in plays]
    # Imported starts are ts - ms_played, so look back far enough to cover long tracks.
    lo, hi = min(moments) - timedelta(hours=1) - MATCH_WINDOW, max(moments) + MATCH_WINDOW
    rows = _execute(
        settings,
        "SELECT played_at, ms_played, track_name FROM plays WHERE spotify_user_id = %s AND source = 'import'"
        " AND played_at >= %s AND played_at <= %s",
        (spotify_user_id, _store_ts(settings, lo), _store_ts(settings, hi)),
        fetch=True,
    )
    if not rows:
        return plays
    spans: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for played_at, ms, name in rows:
        start = _as_utc(played_at)
        spans[_norm(name)].append((start - MATCH_WINDOW, start + timedelta(milliseconds=int(ms or 0)) + MATCH_WINDOW))
    return [
        p for p in plays
        if not any(a <= _as_utc(p["played_at"]) <= b for a, b in spans.get(_norm(p["track_name"]), ()))
    ]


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
    """Save the latest 50 plays; ones already stored are ignored. Returns plays inserted.

    No `after` cursor on purpose: offline or late-synced plays arrive with older timestamps
    than plays already stored, and a cursor would skip them forever. Same single call.
    """
    sp, _row = get_spotify_client_for_user(settings, spotify_user_id)
    response = sp.current_user_recently_played(limit=50) or {}
    plays = drop_imported_matches(settings, spotify_user_id, parse_recent_items(response.get("items") or []))
    return insert_plays(settings, spotify_user_id, plays, require_account=True)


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


# ── Play counts and skip rates ─────────────────────────────────────────────────

TABLE_GROUPS = ("track", "artist", "album")
TABLE_SORTS = ("plays", "minutes", "skip_rate", "first_played", "last_played")
# Skip rates on fewer listens than this are noise (1 of 1 = 100%), so they sort after the rest.
MIN_SKIP_SAMPLE = 5

_LEAD = "COALESCE(primary_artist, artist_name)"
_GROUP_KEYS = {
    "track": f"COALESCE(track_id, LOWER(track_name) || '|' || LOWER({_LEAD}))",
    "artist": f"LOWER({_LEAD})",
    "album": f"LOWER(COALESCE(album_name, 'Unknown album')) || '|' || LOWER({_LEAD})",
}
_ORDER = {
    "plays": "plays DESC, ms DESC",
    "minutes": "ms DESC, plays DESC",
    "skip_rate": f"(CASE WHEN skip_base >= {MIN_SKIP_SAMPLE} THEN 1 ELSE 0 END) DESC,"
                 " (CASE WHEN skip_base > 0 THEN skips * 1.0 / skip_base ELSE -1 END) DESC, skip_base DESC",
    "first_played": "first_played ASC",
    "last_played": "last_played DESC",
}


def query_play_table(
    settings: Settings,
    spotify_user_id: str,
    group: str = "track",
    sort: str = "plays",
    since: datetime | None = None,
    q: str | None = None,
    limit: int = 100,
) -> dict:
    """Personal play counts, minutes and skip rates per track, artist or album.

    Aggregated in the database, so memory scales with `limit`, not with the size of the
    history. Skips are known only for imported history (Spotify's export records them):
    collected plays count toward plays and minutes but not skip rates. A skip is an entry
    Spotify marked skipped, or any listen under 30 seconds.
    """
    group = group if group in TABLE_GROUPS else "track"
    sort = sort if sort in TABLE_SORTS else "plays"
    limit = max(1, min(int(limit), 500))
    where = "spotify_user_id = %s"
    params: list = [spotify_user_id]
    if since is not None:
        where += " AND played_at >= %s"
        params.append(_store_ts(settings, since))
    having = ""
    needle = _norm(q) if q else ""
    if needle:
        pattern = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        fields = {"track": ("track_name", _LEAD, "album_name"), "artist": (_LEAD,), "album": ("album_name", _LEAD)}[group]
        having = " HAVING " + " OR ".join(f"LOWER(MAX(COALESCE({f}, ''))) LIKE %s ESCAPE '\\'" for f in fields)
        params.extend([pattern] * len(fields))
    # Grouped in a subquery so ORDER BY can use the aggregates by name (Postgres does not allow
    # output aliases inside ORDER BY expressions; SQLite does).
    sql = f"""
        SELECT name, artist, album, track_id, plays, ms, skip_base, skips, first_played, last_played, total_items
        FROM (
            SELECT MAX(track_name) AS name, MAX({_LEAD}) AS artist, MAX(album_name) AS album, MAX(track_id) AS track_id,
                   SUM(CASE WHEN ms_played >= {MIN_PLAY_MS} THEN 1 ELSE 0 END) AS plays,
                   SUM(ms_played) AS ms,
                   SUM(CASE WHEN source = 'import' THEN 1 ELSE 0 END) AS skip_base,
                   SUM(CASE WHEN source = 'import' AND (skipped = TRUE OR ms_played < {MIN_PLAY_MS}) THEN 1 ELSE 0 END) AS skips,
                   MIN(played_at) AS first_played, MAX(played_at) AS last_played,
                   COUNT(*) OVER () AS total_items
            FROM plays WHERE {where}
            GROUP BY {_GROUP_KEYS[group]}{having}
        ) AS grouped
        ORDER BY {_ORDER[sort]}
        LIMIT {limit}
    """
    rows = _execute(settings, sql, tuple(params), fetch=True)
    out = []
    for name, artist, album, track_id, plays, ms, base, skips, first, last, _total in rows:
        base, skips = int(base or 0), int(skips or 0)
        if group == "artist":
            name, artist, album, track_id = artist, None, None, None
        elif group == "album":
            name, artist, album, track_id = album or "Unknown album", artist, None, None
        out.append(
            {
                "name": name,
                "artist": artist,
                "album": album,
                "track_id": track_id,
                "plays": int(plays or 0),
                "minutes": _minutes(int(ms or 0)),
                "skips": skips if base else None,
                "skip_rate": round(skips / base, 3) if base else None,
                "skip_sample": base,
                "first_played": _as_utc(first).isoformat(),
                "last_played": _as_utc(last).isoformat(),
            }
        )
    return {
        "group": group,
        "sort": sort,
        "total_items": int(rows[0][-1]) if rows else 0,
        "rows": out,
    }
