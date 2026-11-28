"""Daily snapshots of Spotify's top artists and tracks.

Spotify only ever returns the current top lists for three windows (about 4 weeks, 6 months and a
year) and keeps no history, so every day that is not saved is lost. The hourly collector takes
one snapshot per user per day: 6 calls (artists and tracks x 3 windows, 50 items each).

Storage is normalized: a snapshot row holds only the ranked IDs (about 1.2 KB), and names and
images live once in entity_meta.
"""

import json
from datetime import date, datetime, timedelta, timezone

from .config import Settings
from .db import _use_sqlite
from .history import _execute, transaction

ENTITIES = ("artists", "tracks")
TIME_RANGES = ("short_term", "medium_term", "long_term")
SNAPSHOT_SIZE = 50
CALLS_PER_SNAPSHOT = len(ENTITIES) * len(TIME_RANGES)


def init_snapshots(settings: Settings) -> None:
    ts = "TEXT" if _use_sqlite(settings) else "TIMESTAMPTZ"
    _execute(
        settings,
        "CREATE TABLE IF NOT EXISTS top_snapshots ("
        " spotify_user_id TEXT NOT NULL, snap_date TEXT NOT NULL, entity TEXT NOT NULL, time_range TEXT NOT NULL,"
        f" item_ids TEXT NOT NULL, fetched_at {ts} NOT NULL,"
        " PRIMARY KEY (spotify_user_id, snap_date, entity, time_range))",
    )
    _execute(
        settings,
        "CREATE TABLE IF NOT EXISTS entity_meta ("
        " kind TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL, subtitle TEXT, image_url TEXT,"
        f" updated_at {ts} NOT NULL, PRIMARY KEY (kind, id))",
    )


def snapshot_taken(settings: Settings, spotify_user_id: str, day: date) -> bool:
    rows = _execute(
        settings,
        "SELECT COUNT(*) FROM top_snapshots WHERE spotify_user_id = %s AND snap_date = %s",
        (spotify_user_id, day.isoformat()),
        fetch=True,
    )
    return bool(rows and rows[0][0] >= CALLS_PER_SNAPSHOT)


def _meta_row(kind: str, item: dict, now) -> tuple | None:
    item_id, name = item.get("id"), item.get("name")
    if not item_id or not name:
        return None
    images = item.get("images") or (item.get("album") or {}).get("images") or []
    image = (images[-1] if len(images) > 1 else images[0]).get("url") if images else None
    subtitle = None
    if kind == "tracks":
        subtitle = ", ".join(a.get("name") for a in (item.get("artists") or []) if a.get("name")) or None
    return (kind, item_id, name, subtitle, image, now)


def take_snapshot(settings: Settings, sp, spotify_user_id: str, day: date) -> int:
    """Fetch and store today's six top lists. Returns the number of lists stored."""
    now = datetime.now(timezone.utc)
    stored_at = now.isoformat() if _use_sqlite(settings) else now
    snapshot_rows, meta_rows = [], {}
    for entity in ENTITIES:
        fetch = sp.current_user_top_artists if entity == "artists" else sp.current_user_top_tracks
        for time_range in TIME_RANGES:
            items = (fetch(time_range=time_range, limit=SNAPSHOT_SIZE) or {}).get("items") or []
            ids = []
            for item in items:
                row = _meta_row(entity, item or {}, stored_at)
                if row:
                    ids.append(row[1])
                    meta_rows[(entity, row[1])] = row
            snapshot_rows.append((spotify_user_id, day.isoformat(), entity, time_range, json.dumps(ids), stored_at))
    with transaction(settings) as tx:
        if not tx.account_locked(spotify_user_id):
            return 0  # deleted while the lists were being fetched
        tx.executemany(
            "INSERT INTO entity_meta (kind, id, name, subtitle, image_url, updated_at) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (kind, id) DO UPDATE SET name = EXCLUDED.name, subtitle = EXCLUDED.subtitle,"
            " image_url = EXCLUDED.image_url, updated_at = EXCLUDED.updated_at",
            list(meta_rows.values()),
        )
        tx.executemany(
            "INSERT INTO top_snapshots (spotify_user_id, snap_date, entity, time_range, item_ids, fetched_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (spotify_user_id, snap_date, entity, time_range) DO NOTHING",
            snapshot_rows,
        )
    return len(snapshot_rows)


def top_history(
    settings: Settings, spotify_user_id: str, entity: str, time_range: str, days: int = 90, limit: int = 10
) -> dict:
    """Rank history for the current top `limit` items, plus movement versus about a week ago."""
    since = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    rows = _execute(
        settings,
        "SELECT snap_date, item_ids FROM top_snapshots WHERE spotify_user_id = %s AND entity = %s AND time_range = %s"
        " AND snap_date >= %s ORDER BY snap_date",
        (spotify_user_id, entity, time_range, since),
        fetch=True,
    )
    dates = [str(r[0]) for r in rows]
    ranked = [json.loads(r[1]) for r in rows]
    if not ranked:
        return {"entity": entity, "time_range": time_range, "dates": [], "series": [], "movement": []}

    latest = ranked[-1]
    focus = latest[:limit]
    positions = [{item_id: i + 1 for i, item_id in enumerate(ids)} for ids in ranked]

    # Compare with the snapshot closest to 7 days before the latest one (or the oldest available).
    latest_day = date.fromisoformat(dates[-1])
    target = latest_day - timedelta(days=7)
    compare_idx = 0
    for i, d in enumerate(dates[:-1]):
        if date.fromisoformat(d) <= target:
            compare_idx = i
    previous = positions[compare_idx] if len(dates) > 1 else {}

    meta = _load_meta(settings, entity, latest)
    series = [
        {**meta.get(item_id, {"id": item_id, "name": item_id}), "ranks": [p.get(item_id) for p in positions]}
        for item_id in focus
    ]
    movement = []
    for rank, item_id in enumerate(latest, start=1):
        before = previous.get(item_id)
        movement.append(
            {
                **meta.get(item_id, {"id": item_id, "name": item_id}),
                "rank": rank,
                "previous_rank": before,
                "change": (before - rank) if before else None,
                "is_new": bool(previous) and before is None,
            }
        )
    return {
        "entity": entity,
        "time_range": time_range,
        "dates": dates,
        "compared_to": dates[compare_idx] if len(dates) > 1 else None,
        "series": series,
        "movement": movement,
    }


def _load_meta(settings: Settings, kind: str, ids: list[str]) -> dict:
    if not ids:
        return {}
    placeholders = ", ".join(["%s"] * len(ids))
    rows = _execute(
        settings,
        f"SELECT id, name, subtitle, image_url FROM entity_meta WHERE kind = %s AND id IN ({placeholders})",
        (kind, *ids),
        fetch=True,
    )
    return {r[0]: {"id": r[0], "name": r[1], "subtitle": r[2], "image_url": r[3]} for r in rows}


def iter_user_snapshots(settings: Settings, spotify_user_id: str):
    rows = _execute(
        settings,
        "SELECT snap_date, entity, time_range, item_ids FROM top_snapshots WHERE spotify_user_id = %s ORDER BY snap_date",
        (spotify_user_id,),
        fetch=True,
    )
    for snap_date, entity, time_range, item_ids in rows:
        yield {"snap_date": str(snap_date), "entity": entity, "time_range": time_range, "item_ids": json.loads(item_ids)}


def delete_user_snapshots(settings: Settings, spotify_user_id: str) -> int:
    """Snapshots only; entity_meta is shared catalog metadata (names, images), not user data."""
    return _execute(settings, "DELETE FROM top_snapshots WHERE spotify_user_id = %s", (spotify_user_id,))
