import sqlite3
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256

import psycopg
from cryptography.fernet import Fernet, InvalidToken

from .config import Settings


def _use_sqlite(settings: Settings) -> bool:
    url = settings.database_url
    return not url or url.startswith("sqlite")


def _sqlite_path(settings: Settings) -> str:
    url = settings.database_url
    return url.replace("sqlite:///", "").replace("sqlite://", "") or "local_dev.db"


def _cipher(settings: Settings) -> Fernet:
    # Deterministic Fernet key derived from APP_SECRET_KEY so no extra env var is required.
    key_material = sha256(settings.app_secret_key.encode("utf-8")).digest()
    return Fernet(urlsafe_b64encode(key_material))


def _encrypt_token(settings: Settings, token: str) -> str:
    if not token:
        return token
    if token.startswith("enc::"):
        return token
    enc = _cipher(settings).encrypt(token.encode("utf-8")).decode("utf-8")
    return f"enc::{enc}"


def _decrypt_token(settings: Settings, token: str) -> str:
    if not token:
        return token
    if not token.startswith("enc::"):
        # Plaintext rows are migrated at startup; fail closed if one remains.
        return ""
    payload = token[5:]
    try:
        return _cipher(settings).decrypt(payload.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        # If APP_SECRET_KEY changed, fail closed by returning empty string.
        return ""


def _migrate_legacy_plaintext_tokens(settings: Settings) -> None:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            rows = conn.execute(
                "SELECT spotify_user_id, access_token, refresh_token FROM spotify_user_tokens "
                "WHERE access_token NOT LIKE 'enc::%' OR refresh_token NOT LIKE 'enc::%'"
            ).fetchall()
            for spotify_user_id, access_token, refresh_token in rows:
                conn.execute(
                    "UPDATE spotify_user_tokens SET access_token = ?, refresh_token = ? WHERE spotify_user_id = ?",
                    (_encrypt_token(settings, access_token), _encrypt_token(settings, refresh_token), spotify_user_id),
                )
        return

    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT spotify_user_id, access_token, refresh_token FROM spotify_user_tokens "
                "WHERE access_token NOT LIKE 'enc::%' OR refresh_token NOT LIKE 'enc::%'"
            )
            rows = cur.fetchall()
            for spotify_user_id, access_token, refresh_token in rows:
                cur.execute(
                    "UPDATE spotify_user_tokens SET access_token = %s, refresh_token = %s WHERE spotify_user_id = %s",
                    (_encrypt_token(settings, access_token), _encrypt_token(settings, refresh_token), spotify_user_id),
                )


def init_db(settings: Settings) -> None:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS spotify_user_tokens (
                    spotify_user_id TEXT PRIMARY KEY,
                    display_name TEXT,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    session_key_hash TEXT,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(spotify_user_tokens)")}
            if "session_key_hash" not in columns:
                conn.execute("ALTER TABLE spotify_user_tokens ADD COLUMN session_key_hash TEXT")
            if "authorized_at" not in columns:
                conn.execute("ALTER TABLE spotify_user_tokens ADD COLUMN authorized_at TEXT")
            conn.execute("UPDATE spotify_user_tokens SET authorized_at = updated_at WHERE authorized_at IS NULL")
    else:
        with psycopg.connect(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS spotify_user_tokens (
                        spotify_user_id TEXT PRIMARY KEY,
                        display_name TEXT,
                        access_token TEXT NOT NULL,
                        refresh_token TEXT NOT NULL,
                        expires_at TIMESTAMPTZ NOT NULL,
                        session_key_hash TEXT,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute(
                    "ALTER TABLE spotify_user_tokens ADD COLUMN IF NOT EXISTS session_key_hash TEXT"
                )
                # Spotify refresh tokens expire 6 months after the original sign-in (July 2026 policy).
                cur.execute("ALTER TABLE spotify_user_tokens ADD COLUMN IF NOT EXISTS authorized_at TIMESTAMPTZ")
                cur.execute("UPDATE spotify_user_tokens SET authorized_at = updated_at WHERE authorized_at IS NULL")
                conn.commit()

    _migrate_legacy_plaintext_tokens(settings)


def upsert_tokens(
    settings: Settings,
    spotify_user_id: str,
    display_name: str,
    access_token: str,
    refresh_token: str,
    expires_at: datetime,
    session_key_hash: str | None = None,
) -> None:
    access_token_enc = _encrypt_token(settings, access_token)
    refresh_token_enc = _encrypt_token(settings, refresh_token)

    if _use_sqlite(settings):
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            conn.execute(
                """
                INSERT INTO spotify_user_tokens
                    (spotify_user_id, display_name, access_token, refresh_token, expires_at, session_key_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(spotify_user_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    expires_at = excluded.expires_at,
                    session_key_hash = COALESCE(excluded.session_key_hash, spotify_user_tokens.session_key_hash),
                    updated_at = excluded.updated_at
                """,
                (spotify_user_id, display_name, access_token_enc, refresh_token_enc, expires_at.isoformat(), session_key_hash, now),
            )
    else:
        with psycopg.connect(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO spotify_user_tokens
                    (spotify_user_id, display_name, access_token, refresh_token, expires_at, session_key_hash, updated_at)
                    VALUES
                    (%s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (spotify_user_id) DO UPDATE SET
                        display_name = EXCLUDED.display_name,
                        access_token = EXCLUDED.access_token,
                        refresh_token = EXCLUDED.refresh_token,
                        expires_at = EXCLUDED.expires_at,
                    session_key_hash = COALESCE(EXCLUDED.session_key_hash, spotify_user_tokens.session_key_hash),
                        updated_at = NOW()
                    """,
                    (spotify_user_id, display_name, access_token_enc, refresh_token_enc, expires_at, session_key_hash),
                )
                conn.commit()


def update_refreshed_tokens(
    settings: Settings, spotify_user_id: str, access_token: str, refresh_token: str, expires_at: datetime
) -> int:
    """Store refreshed tokens only if the user still exists. Returns rows updated (0 or 1).

    Unlike upsert_tokens this never inserts, so a refresh racing DELETE /me/data cannot bring a
    deleted account back.
    """
    access_enc = _encrypt_token(settings, access_token)
    refresh_enc = _encrypt_token(settings, refresh_token)
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            cur = conn.execute(
                "UPDATE spotify_user_tokens SET access_token = ?, refresh_token = ?, expires_at = ?, updated_at = ?"
                " WHERE spotify_user_id = ?",
                (access_enc, refresh_enc, expires_at.isoformat(), datetime.now(timezone.utc).isoformat(), spotify_user_id),
            )
            return cur.rowcount
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE spotify_user_tokens SET access_token = %s, refresh_token = %s, expires_at = %s, updated_at = NOW()"
                " WHERE spotify_user_id = %s",
                (access_enc, refresh_enc, expires_at, spotify_user_id),
            )
            conn.commit()
            return cur.rowcount


def account_exists(settings: Settings, spotify_user_id: str) -> bool:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            row = conn.execute("SELECT 1 FROM spotify_user_tokens WHERE spotify_user_id = ?", (spotify_user_id,)).fetchone()
        return row is not None
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM spotify_user_tokens WHERE spotify_user_id = %s", (spotify_user_id,))
            return cur.fetchone() is not None


def get_tokens(settings: Settings, spotify_user_id: str) -> dict | None:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT spotify_user_id, display_name, access_token, refresh_token, expires_at, session_key_hash"
                " FROM spotify_user_tokens WHERE spotify_user_id = ?",
                (spotify_user_id,),
            ).fetchone()
            if not row:
                return None
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            return {
                "spotify_user_id": row["spotify_user_id"],
                "display_name": row["display_name"] or "",
                "access_token": _decrypt_token(settings, row["access_token"]),
                "refresh_token": _decrypt_token(settings, row["refresh_token"]),
                "expires_at": expires_at,
                "session_key_hash": row["session_key_hash"],
            }
    else:
        with psycopg.connect(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT spotify_user_id, display_name, access_token, refresh_token, expires_at, session_key_hash"
                    " FROM spotify_user_tokens WHERE spotify_user_id = %s",
                    (spotify_user_id,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                return {
                    "spotify_user_id": row[0],
                    "display_name": row[1] or "",
                    "access_token": _decrypt_token(settings, row[2]),
                    "refresh_token": _decrypt_token(settings, row[3]),
                    "expires_at": row[4],
                    "session_key_hash": row[5],
                }


def delete_tokens(settings: Settings, spotify_user_id: str) -> None:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            conn.execute(
                "DELETE FROM spotify_user_tokens WHERE spotify_user_id = ?",
                (spotify_user_id,),
            )
    else:
        with psycopg.connect(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM spotify_user_tokens WHERE spotify_user_id = %s",
                    (spotify_user_id,),
                )
                conn.commit()


def is_expired(expires_at: datetime, skew_seconds: int = 300) -> bool:
    """True when the access token expires within skew_seconds, so long jobs do not 401 mid-run."""
    return expires_at <= datetime.now(timezone.utc) + timedelta(seconds=skew_seconds)


def mark_authorized(settings: Settings, spotify_user_id: str) -> None:
    """Record a fresh Spotify sign-in; refresh tokens expire 6 months after this."""
    now = datetime.now(timezone.utc)
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            conn.execute(
                "UPDATE spotify_user_tokens SET authorized_at = ? WHERE spotify_user_id = ?",
                (now.isoformat(), spotify_user_id),
            )
        return
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE spotify_user_tokens SET authorized_at = %s WHERE spotify_user_id = %s",
                (now, spotify_user_id),
            )
            conn.commit()


def get_authorized_at(settings: Settings, spotify_user_id: str) -> datetime | None:
    if _use_sqlite(settings):
        with sqlite3.connect(_sqlite_path(settings)) as conn:
            row = conn.execute(
                "SELECT authorized_at FROM spotify_user_tokens WHERE spotify_user_id = ?", (spotify_user_id,)
            ).fetchone()
        value = row[0] if row else None
        if not value:
            return None
        dt = datetime.fromisoformat(str(value).replace(" ", "T"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    with psycopg.connect(settings.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT authorized_at FROM spotify_user_tokens WHERE spotify_user_id = %s", (spotify_user_id,))
            row = cur.fetchone()
    return row[0] if row else None
