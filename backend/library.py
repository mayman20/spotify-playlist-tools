"""Liked Songs index: a local copy of the user's Liked Songs with history.

Spotify only shows what is liked right now. The index keeps every liked track with its
metadata, notices unlikes, and records each full scan, which powers:
  - the Liked Songs Ledger: a verified backup (CSV) and an unlike history;
  - the Time-Travel Map: library growth, save lag, decade mix, library age, time capsules.

Refresh strategy (run by the hourly collector, within the call budget):
  - every run: read the newest page (1 call), which also returns the current total;
  - full scan (about total/50 calls) when the totals disagree, the index is empty, or the last
    full scan is older than FULL_SCAN_INTERVAL. Full scans detect unlikes and swapped tracks.
"""

import csv
import hashlib
import io
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median

from .config import Settings
from .db import _use_sqlite
from .history import _as_utc, _execute, _store_ts, transaction

PAGE = 50
FULL_SCAN_INTERVAL = timedelta(days=7)
# After an unstable or incomplete scan, wait this long before the hourly job tries again.
PARTIAL_RETRY_AFTER = timedelta(hours=6)
# Hourly head rows are only needed for the latest status; older ones are pruned.
HEAD_ROW_RETENTION = timedelta(days=2)

_COLUMNS = (
    "track_id", "added_at", "api_index", "name", "primary_artist", "artist_names", "artist_ids", "album_name",
    "album_id", "release_date", "release_precision", "duration_ms", "explicit", "isrc", "image_url",
)


def init_library(settings: Settings) -> None:
    sqlite = _use_sqlite(settings)
    ts = "TEXT" if sqlite else "TIMESTAMPTZ"
    flag = "INTEGER" if sqlite else "BOOLEAN"
    _execute(
        settings,
        "CREATE TABLE IF NOT EXISTS lib_liked ("
        " spotify_user_id TEXT NOT NULL, track_id TEXT NOT NULL,"
        f" added_at {ts} NOT NULL, api_index INTEGER, name TEXT NOT NULL, primary_artist TEXT, artist_names TEXT,"
        " artist_ids TEXT, album_name TEXT, album_id TEXT, release_date TEXT, release_precision TEXT,"
        f" duration_ms INTEGER, explicit {flag}, isrc TEXT, image_url TEXT,"
        f" removed_at {ts}, scanned_at {ts} NOT NULL,"
        " PRIMARY KEY (spotify_user_id, track_id))",
    )
    _execute(
        settings,
        "CREATE TABLE IF NOT EXISTS lib_liked_scans ("
        f" spotify_user_id TEXT NOT NULL, scanned_at {ts} NOT NULL, kind TEXT NOT NULL, spotify_total INTEGER NOT NULL,"
        " indexed_total INTEGER NOT NULL, added INTEGER NOT NULL, removed INTEGER NOT NULL, checksum TEXT,"
        " PRIMARY KEY (spotify_user_id, scanned_at))",
    )


# ── Parsing ────────────────────────────────────────────────────────────────────


def parse_saved_item(item: dict, api_index: int) -> dict | None:
    track = (item or {}).get("track") or {}
    track_id, name, added_at = track.get("id"), track.get("name"), (item or {}).get("added_at")
    if not track_id or not name or not added_at:
        return None
    artists = [a for a in (track.get("artists") or []) if a.get("name")]
    album = track.get("album") or {}
    images = album.get("images") or []
    image = (images[-1] if len(images) > 1 else images[0]).get("url") if images else None
    return {
        "track_id": track_id,
        "added_at": _as_utc(added_at),
        "api_index": api_index,
        "name": name,
        "primary_artist": artists[0]["name"] if artists else None,
        "artist_names": ", ".join(a["name"] for a in artists) or None,
        "artist_ids": json.dumps([a.get("id") for a in artists if a.get("id")]),
        "album_name": album.get("name"),
        "album_id": album.get("id"),
        "release_date": album.get("release_date"),
        "release_precision": album.get("release_date_precision"),
        "duration_ms": track.get("duration_ms"),
        "explicit": track.get("explicit"),
        "isrc": ((track.get("external_ids") or {}).get("isrc")),
        "image_url": image,
    }


# ── Storage ────────────────────────────────────────────────────────────────────

_INSERT_COLS = ("spotify_user_id",) + _COLUMNS + ("removed_at", "scanned_at")


def _upsert(tx, settings: Settings, spotify_user_id: str, tracks: list[dict], now: datetime, before: set[str]) -> int:
    """Insert or refresh liked tracks (re-likes become active again). Returns tracks new vs `before`."""
    if not tracks:
        return 0
    rows = []
    for t in tracks:
        values = [spotify_user_id] + [t.get(c) for c in _COLUMNS] + [None, _store_ts(settings, now)]
        values[2] = _store_ts(settings, t["added_at"])
        rows.append(tuple(values))
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in _INSERT_COLS if c not in ("spotify_user_id", "track_id"))
    tx.executemany(
        f"INSERT INTO lib_liked ({', '.join(_INSERT_COLS)}) VALUES ({', '.join(['%s'] * len(_INSERT_COLS))})"
        f" ON CONFLICT (spotify_user_id, track_id) DO UPDATE SET {updates}",
        rows,
    )
    return len({t["track_id"] for t in tracks} - before)


def _active_ids(settings: Settings, spotify_user_id: str) -> set[str]:
    rows = _execute(
        settings,
        "SELECT track_id FROM lib_liked WHERE spotify_user_id = %s AND removed_at IS NULL",
        (spotify_user_id,),
        fetch=True,
    )
    return {r[0] for r in rows}


def _record_scan(tx, settings, spotify_user_id, now, kind, spotify_total, indexed_total, added, removed, checksum) -> None:
    tx.execute(
        "INSERT INTO lib_liked_scans (spotify_user_id, scanned_at, kind, spotify_total, indexed_total, added, removed, checksum)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (spotify_user_id, scanned_at) DO NOTHING",
        (spotify_user_id, _store_ts(settings, now), kind, spotify_total, indexed_total, added, removed, checksum),
    )
    if kind == "head":
        tx.execute(
            "DELETE FROM lib_liked_scans WHERE spotify_user_id = %s AND kind = 'head' AND scanned_at < %s",
            (spotify_user_id, _store_ts(settings, now - HEAD_ROW_RETENTION)),
        )


def _scan_row(row) -> dict:
    scanned_at, kind, spotify_total, indexed_total, added, removed, checksum = row
    return {
        "scanned_at": _as_utc(scanned_at),
        "kind": kind,
        "spotify_total": spotify_total,
        "indexed_total": indexed_total,
        "added": added,
        "removed": removed,
        "checksum": checksum,
    }


def _latest_scan(settings: Settings, spotify_user_id: str, kinds: tuple[str, ...]) -> dict | None:
    placeholders = ", ".join(["%s"] * len(kinds))
    rows = _execute(
        settings,
        "SELECT scanned_at, kind, spotify_total, indexed_total, added, removed, checksum FROM lib_liked_scans"
        f" WHERE spotify_user_id = %s AND kind IN ({placeholders}) ORDER BY scanned_at DESC LIMIT 1",
        (spotify_user_id, *kinds),
        fetch=True,
    )
    return _scan_row(rows[0]) if rows else None


def last_full_scan(settings: Settings, spotify_user_id: str) -> dict | None:
    return _latest_scan(settings, spotify_user_id, ("full",))


def full_scans_since(settings: Settings, spotify_user_id: str, since: datetime) -> int:
    rows = _execute(
        settings,
        "SELECT COUNT(*) FROM lib_liked_scans WHERE spotify_user_id = %s AND kind IN ('full', 'partial') AND scanned_at >= %s",
        (spotify_user_id, _store_ts(settings, since)),
        fetch=True,
    )
    return int(rows[0][0]) if rows else 0


def _checksum(track_ids) -> str:
    return hashlib.sha256("\n".join(sorted(track_ids)).encode()).hexdigest()[:16]


def _page_ids(page: dict) -> list:
    return [((item or {}).get("track") or {}).get("id") for item in (page or {}).get("items") or []]


# ── Refresh ────────────────────────────────────────────────────────────────────


def full_scan(
    settings: Settings,
    sp,
    spotify_user_id: str,
    now: datetime | None = None,
    first_page: dict | None = None,
    before: set[str] | None = None,
    keep_going=lambda: True,
) -> dict:
    """Read every liked song; mark unlikes only when the scan is trustworthy.

    Paging by offset shifts when the library changes mid-scan, and a short page would make
    present songs look unliked. So unlikes are recorded only when the scan is stable (the total
    never changed and page 0 reads the same at the end) and complete (it saw about as many
    songs as Spotify reports). Otherwise the scan is recorded as 'partial': new songs are kept,
    nothing is marked removed, and the hourly job retries later.
    """
    now = now or datetime.now(timezone.utc)
    before = set(before) if before is not None else _active_ids(settings, spotify_user_id)
    page = first_page if first_page is not None else (sp.current_user_saved_tracks(limit=PAGE, offset=0) or {})
    first_ids = _page_ids(page)
    totals, tracks, offset, aborted = [], [], 0, False
    while True:
        totals.append(page.get("total"))
        items = page.get("items") or []
        for i, item in enumerate(items):
            parsed = parse_saved_item(item, offset + i)
            if parsed:
                tracks.append(parsed)
        offset += len(items)
        if not items or not page.get("next"):
            break
        if not keep_going():
            aborted = True
            break
        page = sp.current_user_saved_tracks(limit=PAGE, offset=offset) or {}
    reread = sp.current_user_saved_tracks(limit=PAGE, offset=0) or {}
    totals.append(reread.get("total"))
    total = int(reread.get("total") or totals[0] or 0)
    scanned_ids = {t["track_id"] for t in tracks}

    last = last_full_scan(settings, spotify_user_id)
    known_gap = max(0, last["spotify_total"] - last["indexed_total"]) if last else max(2, total // 100)
    stable = not aborted and len(set(totals)) == 1 and _page_ids(reread) == first_ids
    complete = len(scanned_ids) + known_gap + 2 >= total if last else len(scanned_ids) + known_gap >= total
    trustworthy = stable and complete

    with transaction(settings) as tx:
        if not tx.account_locked(spotify_user_id):
            return {"kind": "skipped", "spotify_total": total, "indexed": 0, "added": 0, "removed": 0}
        added = _upsert(tx, settings, spotify_user_id, tracks, now, before)
        gone = (before - scanned_ids) if trustworthy else set()
        if gone:
            tx.executemany(
                "UPDATE lib_liked SET removed_at = %s WHERE spotify_user_id = %s AND track_id = %s AND removed_at IS NULL",
                [(_store_ts(settings, now), spotify_user_id, track_id) for track_id in gone],
            )
        kind = "full" if trustworthy else "partial"
        _record_scan(tx, settings, spotify_user_id, now, kind, total, len(scanned_ids), added, len(gone), _checksum(scanned_ids))
    return {"kind": kind, "spotify_total": total, "indexed": len(scanned_ids), "added": added, "removed": len(gone)}


def refresh_liked(
    settings: Settings, sp, spotify_user_id: str, budget_ok, now: datetime | None = None, manual: bool = False,
    keep_going=lambda: True,
) -> dict:
    """Cheap hourly refresh (1 call); escalates to a full scan when needed and allowed.

    A full scan is due when the last one is a week old, or when the gap between Spotify's count
    and the index changed since the last full scan. Comparing the gap (not just the total)
    catches a like plus an unlike that leave the total unchanged, and ignores a standing gap
    (tracks Spotify counts but no longer returns). budget_ok(calls) -> bool approves the scan.
    """
    now = now or datetime.now(timezone.utc)
    before = _active_ids(settings, spotify_user_id)
    page = sp.current_user_saved_tracks(limit=PAGE, offset=0) or {}
    total = int(page.get("total") or 0)
    newest = [p for p in (parse_saved_item(item, i) for i, item in enumerate(page.get("items") or [])) if p]
    active_after_head = len(before | {t["track_id"] for t in newest})

    last = last_full_scan(settings, spotify_user_id)
    attempt = _latest_scan(settings, spotify_user_id, ("full", "partial"))
    gap = total - active_after_head
    last_gap = (last["spotify_total"] - last["indexed_total"]) if last else None
    stale = last is None or now - last["scanned_at"] >= FULL_SCAN_INTERVAL
    changed_gap = gap != 0 and (last_gap is None or gap != last_gap or manual)
    recent_partial = (
        attempt is not None and attempt["kind"] == "partial" and now - attempt["scanned_at"] < PARTIAL_RETRY_AFTER
    )
    if (stale or changed_gap) and (manual or not recent_partial) and budget_ok(total // PAGE + 2):
        return full_scan(settings, sp, spotify_user_id, now, first_page=page, before=before, keep_going=keep_going)

    with transaction(settings) as tx:
        if not tx.account_locked(spotify_user_id):
            return {"kind": "skipped", "spotify_total": total, "indexed": 0, "added": 0, "removed": 0}
        added = _upsert(tx, settings, spotify_user_id, newest, now, before)
        _record_scan(tx, settings, spotify_user_id, now, "head", total, active_after_head, added, 0, None)
    return {"kind": "head", "spotify_total": total, "indexed": active_after_head, "added": added, "removed": 0}


def iter_scans(settings: Settings, spotify_user_id: str):
    rows = _execute(
        settings,
        "SELECT scanned_at, kind, spotify_total, indexed_total, added, removed, checksum FROM lib_liked_scans"
        " WHERE spotify_user_id = %s ORDER BY scanned_at",
        (spotify_user_id,),
        fetch=True,
    )
    for row in rows:
        scan = _scan_row(row)
        scan["scanned_at"] = scan["scanned_at"].isoformat()
        yield scan


# ── Reads ──────────────────────────────────────────────────────────────────────


def liked_rows(settings: Settings, spotify_user_id: str, include_removed: bool = False) -> list[dict]:
    cols = _COLUMNS + ("removed_at", "scanned_at")
    sql = f"SELECT {', '.join(cols)} FROM lib_liked WHERE spotify_user_id = %s"
    if not include_removed:
        sql += " AND removed_at IS NULL"
    sql += " ORDER BY added_at DESC, api_index ASC"
    out = []
    for row in _execute(settings, sql, (spotify_user_id,), fetch=True):
        item = dict(zip(cols, row))
        item["added_at"] = _as_utc(item["added_at"])
        item["removed_at"] = _as_utc(item["removed_at"]) if item["removed_at"] else None
        item["scanned_at"] = _as_utc(item["scanned_at"]) if item["scanned_at"] else None
        out.append(item)
    return out


def _release_year(release_date: str | None) -> int | None:
    if not release_date or len(release_date) < 4 or not release_date[:4].isdigit():
        return None
    year = int(release_date[:4])
    return year if 1900 <= year <= 2100 else None


def _release_day(release_date: str | None, precision: str | None) -> date | None:
    """Release date as a date; month/year precision falls in the middle of the period."""
    year = _release_year(release_date)
    if year is None:
        return None
    try:
        if precision == "day" and len(release_date) >= 10:
            return date.fromisoformat(release_date[:10])
        if precision == "month" and len(release_date) >= 7:
            return date(year, int(release_date[5:7]), 15)
    except ValueError:
        return None
    return date(year, 7, 1)


LAG_BUCKETS = (
    ("Release week", 7),
    ("Within a month", 31),
    ("Within a year", 365),
    ("1-5 years later", 365 * 5),
    ("5-20 years later", 365 * 20),
    ("20+ years later", None),
)


def compute_timeline(rows: list[dict], today: date, tz=timezone.utc) -> dict:
    """Time-Travel Map payload from active and removed liked rows."""
    active = [r for r in rows if r["removed_at"] is None]
    removed = sorted((r for r in rows if r["removed_at"] is not None), key=lambda r: r["removed_at"], reverse=True)

    by_month: Counter = Counter()
    for r in active:
        by_month[r["added_at"].astimezone(tz).strftime("%Y-%m")] += 1
    growth, running = [], 0
    if by_month:
        first = min(by_month)
        year, month = int(first[:4]), int(first[5:])
        while (year, month) <= (today.year, today.month):
            key = f"{year:04d}-{month:02d}"
            running += by_month.get(key, 0)
            growth.append({"month": key, "added": by_month.get(key, 0), "total": running})
            month += 1
            if month == 13:
                year, month = year + 1, 1

    years = [y for y in (_release_year(r["release_date"]) for r in active) if y]
    decades = Counter(f"{(y // 10) * 10}s" for y in years)
    median_year = int(median(years)) if years else None

    lags = []
    lag_counts = {name: 0 for name, _ in LAG_BUCKETS}
    for r in active:
        # Only exact release days: a year- or month-only date (placed mid-period) would push early
        # saves below zero and late ones into "Release week".
        if r["release_precision"] != "day":
            continue
        released = _release_day(r["release_date"], r["release_precision"])
        if not released:
            continue
        lag = (r["added_at"].astimezone(tz).date() - released).days
        if lag < -7:  # pre-saves and bad metadata
            continue
        lag = max(lag, 0)
        lags.append(lag)
        for name, limit in LAG_BUCKETS:
            if limit is None or lag <= limit:
                lag_counts[name] += 1
                break

    capsules = []
    for r in active:
        added = r["added_at"].astimezone(tz).date()
        if added.month == today.month and added.day == today.day and added.year < today.year:
            capsules.append({**_public(r), "years_ago": today.year - added.year})
    capsules.sort(key=lambda c: c["years_ago"], reverse=True)

    artist_counts = Counter(r["primary_artist"] for r in active if r["primary_artist"])
    recent_cutoff = today - timedelta(days=30)
    oldest = min(active, key=lambda r: (_release_day(r["release_date"], r["release_precision"]) or date.max), default=None)
    first_liked = min(active, key=lambda r: r["added_at"], default=None)

    return {
        "total": len(active),
        "added_30d": sum(1 for r in active if r["added_at"].astimezone(tz).date() > recent_cutoff),
        "removed_30d": sum(1 for r in removed if r["removed_at"].astimezone(tz).date() > recent_cutoff),
        "median_release_year": median_year,
        "library_age_years": (today.year - median_year) if median_year else None,
        "growth": growth,
        "decades": [{"decade": d, "count": c} for d, c in sorted(decades.items())],
        "save_lag": {
            "buckets": [{"label": name, "count": lag_counts[name]} for name, _ in LAG_BUCKETS],
            "median_days": int(median(lags)) if lags else None,
            "within_month_share": round(sum(1 for x in lags if x <= 31) / len(lags), 3) if lags else None,
            "sample": len(lags),
        },
        "time_capsules": capsules[:12],
        "top_artists": [{"name": n, "count": c} for n, c in artist_counts.most_common(10)],
        "oldest_release": _public(oldest) if oldest and _release_year(oldest["release_date"]) else None,
        "first_liked": _public(first_liked) if first_liked else None,
        "recently_removed": [_public(r) for r in removed[:25]],
    }


def _public(r: dict) -> dict:
    return {
        "track_id": r["track_id"],
        "name": r["name"],
        "artist": r["artist_names"] or r["primary_artist"],
        "album": r["album_name"],
        "release_date": r["release_date"],
        "added_at": r["added_at"].isoformat(),
        "removed_at": r["removed_at"].isoformat() if r.get("removed_at") else None,
        "image_url": r["image_url"],
    }


def _safe_cell(value: str) -> str:
    """Neutralize spreadsheet formulas: a cell starting with = + - @ (or tab/CR) gets a leading
    apostrophe, so a song titled '=HYPERLINK(...)' stays text when the backup is opened."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def export_csv(rows: list[dict]) -> str:
    """Liked Songs backup as CSV, newest first, with Spotify links and ISRCs for re-matching."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["added_at", "track", "artists", "album", "release_date", "isrc", "duration_ms", "spotify_url"])
    for r in rows:
        writer.writerow([
            r["added_at"].isoformat(),
            _safe_cell(r["name"]),
            _safe_cell(r["artist_names"] or r["primary_artist"] or ""),
            _safe_cell(r["album_name"] or ""),
            _safe_cell(r["release_date"] or ""), _safe_cell(r["isrc"] or ""), r["duration_ms"] or "",
            f"https://open.spotify.com/track/{r['track_id']}",
        ])
    return out.getvalue()


def ledger_status(settings: Settings, spotify_user_id: str) -> dict:
    """What the backup covers.

    count_matches compares the index with Spotify's total at the latest refresh. A count match
    can hide a swapped song, so set_verified_at is the last full scan whose song-ID set matched
    Spotify exactly (full scans run at least weekly).
    """
    active = _active_ids(settings, spotify_user_id)
    latest = _execute(
        settings,
        "SELECT scanned_at, spotify_total FROM lib_liked_scans WHERE spotify_user_id = %s ORDER BY scanned_at DESC LIMIT 1",
        (spotify_user_id,),
        fetch=True,
    )
    verified = _execute(
        settings,
        "SELECT MAX(scanned_at) FROM lib_liked_scans WHERE spotify_user_id = %s AND kind = 'full'"
        " AND indexed_total = spotify_total",
        (spotify_user_id,),
        fetch=True,
    )
    spotify_total = latest[0][1] if latest else None
    verified_at = verified[0][0] if verified and verified[0][0] else None
    return {
        "indexed": len(active),
        "spotify_total": spotify_total,
        "count_matches": spotify_total is not None and spotify_total == len(active),
        "last_refresh": _as_utc(latest[0][0]).isoformat() if latest else None,
        "set_verified_at": _as_utc(verified_at).isoformat() if verified_at else None,
    }


def delete_user_library(settings: Settings, spotify_user_id: str) -> int:
    with transaction(settings) as tx:
        removed = tx.execute("DELETE FROM lib_liked WHERE spotify_user_id = %s", (spotify_user_id,))
        tx.execute("DELETE FROM lib_liked_scans WHERE spotify_user_id = %s", (spotify_user_id,))
    return removed
