"""Persistence — a single SQLite file under /config.

Faucet was stateless (live reads from the client). Features like TMDb caching,
saved settings, requests, RSS subscriptions, quality profiles, and history all
need durable state, so this module owns a lightweight SQLite database. SQLite
keeps the self-hosted story simple: one file, no extra container, easy backup.

Connections are opened per-call (SQLite handles this fine for our load) with
WAL mode for concurrent reads. Schema is created/migrated idempotently on init.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import config

log = logging.getLogger("faucet.db")

_lock = threading.Lock()
_initialized = False


def _db_path() -> Path:
    # store next to the config/events files
    # Keep the historical db filename so existing deployments don't lose data
    # on the rename. New installs and old installs both use cascade.db.
    return Path(config.events_file).parent / "cascade.db"


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    p = _db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    event     TEXT NOT NULL,          -- added | completed | sorted | removed | failed
    title     TEXT,
    detail    TEXT,
    size      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    user        TEXT,                 -- email/identity from auth header, if any
    media_type  TEXT,                 -- movie | tv
    tmdb_id     INTEGER,
    title       TEXT,
    year        INTEGER,
    poster      TEXT,
    status      TEXT DEFAULT 'pending', -- pending | approved | declined | fulfilled
    note        TEXT
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    title       TEXT NOT NULL,
    media_type  TEXT DEFAULT 'tv',
    query       TEXT,                 -- search query used against indexers
    profile_id  INTEGER,
    enabled     INTEGER DEFAULT 1,
    last_check  TEXT,
    last_grab   TEXT
);

CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    min_seeders INTEGER DEFAULT 1,
    resolutions TEXT,                 -- JSON list, preference order e.g. ["1080p","720p"]
    sources     TEXT,                 -- JSON list e.g. ["WEB-DL","BluRay"]
    max_size_gb REAL DEFAULT 0,       -- 0 = no cap
    min_size_gb REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS grabbed (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    sub_id      INTEGER,
    title       TEXT,                 -- release title we grabbed (dedupe key)
    UNIQUE(title)
);

-- ── Library awareness (Sonarr/Radarr-style) ──

-- ── Authentication: users + sessions ──

-- User accounts. Roles: admin | user. Status: pending | active | disabled.
-- New self-registrations land as 'pending' and can do nothing until an admin
-- approves (activates) them.
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    email         TEXT,
    pw_hash       TEXT NOT NULL,        -- bcrypt
    role          TEXT NOT NULL DEFAULT 'user',     -- admin | user
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending | active | disabled
    created_ts    TEXT,
    last_login    TEXT,
    failed_logins INTEGER DEFAULT 0,
    locked_until  TEXT                  -- ISO ts; set on too many failed logins
);

-- Server-side sessions (so logout / disable / password-reset revoke instantly).
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,        -- random token (the cookie value is signed)
    user_id     INTEGER NOT NULL,
    created_ts  TEXT,
    expires_ts  TEXT,
    ip          TEXT,
    user_agent  TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- One-time password-reset tokens (admin-generated now; email-delivered later).
CREATE TABLE IF NOT EXISTS reset_tokens (
    token       TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    created_ts  TEXT,
    expires_ts  TEXT,
    used        INTEGER DEFAULT 0,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

-- ── Authentication: users + sessions (end) ──

-- Files the scanner couldn't parse into a show/episode or movie (for the report).
CREATE TABLE IF NOT EXISTS scan_unparsed (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    path        TEXT UNIQUE,
    kind        TEXT,                 -- tv | movie
    reason      TEXT
);

-- Monitored movies (Radarr-side): movies Faucet tracks and hunts if missing.
CREATE TABLE IF NOT EXISTS movies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id      INTEGER UNIQUE,
    title        TEXT NOT NULL,
    year         INTEGER,
    poster       TEXT,
    profile_id   INTEGER,
    monitored    INTEGER DEFAULT 1,
    added_ts     TEXT,
    status       TEXT DEFAULT 'wanted'  -- wanted | have
);

-- Monitored series: shows Faucet tracks and hunts missing episodes for.
CREATE TABLE IF NOT EXISTS series (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tmdb_id      INTEGER UNIQUE,
    title        TEXT NOT NULL,
    year         INTEGER,
    poster       TEXT,
    profile_id   INTEGER,
    monitored    INTEGER DEFAULT 1,
    monitor_mode TEXT DEFAULT 'all',   -- all | future | none
    total_seasons INTEGER DEFAULT 0,
    added_ts     TEXT,
    last_refresh TEXT
);

-- Canonical episode list per series (what SHOULD exist), from TMDb.
CREATE TABLE IF NOT EXISTS series_episodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id   INTEGER NOT NULL,
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    title       TEXT,
    air_date    TEXT,
    UNIQUE(series_id, season, episode),
    FOREIGN KEY(series_id) REFERENCES series(id) ON DELETE CASCADE
);

-- What we actually HAVE on disk for tracked shows (from the library scan).
CREATE TABLE IF NOT EXISTS library_episodes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id   INTEGER,
    show_name   TEXT,                 -- parsed name (for unmatched-to-series files)
    season      INTEGER NOT NULL,
    episode     INTEGER NOT NULL,
    quality     TEXT,                 -- detected resolution, e.g. 1080p
    path        TEXT,
    size        INTEGER DEFAULT 0,
    mtime       REAL DEFAULT 0,
    UNIQUE(season, episode, show_name)
);

-- Movies present on disk.
CREATE TABLE IF NOT EXISTS library_movies (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT NOT NULL,
    year        INTEGER,
    quality     TEXT,
    path        TEXT,
    size        INTEGER DEFAULT 0,
    mtime       REAL DEFAULT 0,
    UNIQUE(title, year)
);

-- Quality of files the sorter placed. The sorter renames releases to
-- 'Title (Year).ext' / 'Show - S01E01.ext', which strips the resolution tag,
-- so this is the only record of what an on-disk file actually is. The sorter
-- consults it before replacing an existing file ("replace only if better").
CREATE TABLE IF NOT EXISTS library_files (
    path        TEXT PRIMARY KEY,
    quality     TEXT,                 -- 2160p | 1080p | 720p | 480p | NULL
    is_cam      INTEGER DEFAULT 0,
    release     TEXT,                 -- the release name it was parsed from
    size        INTEGER DEFAULT 0,
    sorted_ts   TEXT
);

-- The computed wants: missing or upgrade-eligible items the hunter targets.
CREATE TABLE IF NOT EXISTS wanted (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,        -- episode | movie
    series_id   INTEGER,
    season      INTEGER,
    episode     INTEGER,
    title       TEXT,
    reason      TEXT,                 -- missing | upgrade
    status      TEXT DEFAULT 'wanted',-- wanted | searching | grabbed | unavailable
    last_search TEXT,
    -- keyed WITHOUT the episode title: TMDb retitles episodes between
    -- refreshes, and a title-keyed constraint duplicated wants when it did
    UNIQUE(kind, series_id, season, episode)
);
"""


def init() -> None:
    global _initialized
    with _lock:
        if _initialized:
            return
        with connect() as c:
            c.executescript(SCHEMA)
            _migrate(c)
            from . import libraries as _libs
            _libs.ensure_schema(c)
            _libs.seed(c)
            # seed a sensible default quality profile if none exist
            n = c.execute("SELECT COUNT(*) AS n FROM profiles").fetchone()["n"]
            if n == 0:
                c.execute(
                    "INSERT INTO profiles (name, min_seeders, resolutions, sources, max_size_gb) "
                    "VALUES (?,?,?,?,?)",
                    ("Default", 3, json.dumps(["1080p", "720p"]),
                     json.dumps(["WEB-DL", "BluRay", "WEBRip"]), 8.0))
        # the settings store holds credentials: keep the file owner-only
        from . import config as _config
        _config.harden_permissions()
        _initialized = True


def _migrate(c) -> None:
    """Idempotently add columns introduced after a DB was first created.
    CREATE TABLE IF NOT EXISTS won't alter existing tables, so add-column
    migrations live here. Safe to run on every init."""
    def cols(table):
        return {r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
    add = [
        ("series", "monitor_mode", "TEXT DEFAULT 'all'"),
        # three-state library status (Sonarr-like): monitored | in_library | ignored
        ("series", "lib_status", "TEXT DEFAULT 'monitored'"),
        ("movies", "lib_status", "TEXT DEFAULT 'monitored'"),
        # where this title's downloads are filed (libraries.id); NULL = the
        # default library of its kind
        ("series", "library_id", "INTEGER"),
        ("movies", "library_id", "INTEGER"),
        # per-profile preferred release language (ISO-639-1, e.g. 'en'); 'any'
        # disables the filter. Falls back to the global default when blank.
        ("profiles", "language", "TEXT DEFAULT 'en'"),
        # preferred-format rules (JSON): codec, hdr, preferred / never groups,
        # never-words — see profiles.formats()
        ("profiles", "formats", "TEXT"),
        # request/approval flow: tie requests to a real user account, track who
        # approved/decided and when; default-approve trusted users.
        ("requests", "user_id", "INTEGER"),
        ("requests", "decided_by", "INTEGER"),
        ("requests", "decided_ts", "TEXT"),
        ("requests", "series_id", "INTEGER"),   # link once it becomes monitored
        ("requests", "movie_id", "INTEGER"),
        # fulfilment: when the title landed, and whether the requester has
        # seen that it did (drives the badge on Requests)
        # season-level requests: a JSON list of season numbers (NULL = the whole show)
        ("requests", "seasons", "TEXT"),
        # a show monitored for some seasons only: JSON list (NULL = every season)
        ("series", "seasons_only", "TEXT"),
        # a member's own request limit: NULL = the general one, -1 = no limit
        ("users", "request_limit", "INTEGER"),
        # "your request is ready" emails: NULL/1 = send, 0 = the member turned them off
        ("users", "email_notify", "INTEGER"),
        ("requests", "fulfilled_ts", "TEXT"),
        ("requests", "ready_seen", "INTEGER DEFAULT 1"),
        ("users", "can_autoapprove", "INTEGER DEFAULT 0"),
        # per-user library access (JSON list of libraries.id; NULL = all) and
        # where that user's approved requests are filed
        ("users", "library_access", "TEXT"),
        ("users", "request_tv_library", "INTEGER"),
        ("users", "request_movie_library", "INTEGER"),
        # movie quality upgrades: remember whether the on-disk file is a
        # cam-family rip (always upgrade-eligible)
        ("library_movies", "source", "TEXT"),
        # hunt backoff: how many fruitless searches a want has had, and the
        # earliest time it may be searched again (NULL = due now)
        # "where you're signed in": when a session was last used
        ("sessions", "last_seen", "TEXT"),
        ("wanted", "search_count", "INTEGER DEFAULT 0"),
        ("wanted", "next_search", "TEXT"),
    ]
    for table, col, decl in add:
        try:
            if col not in cols(table):
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        except Exception:                        # noqa: BLE001 - table may not exist yet
            pass
    _migrate_wanted_key(c)
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_wanted_status ON wanted (status)",
        "CREATE INDEX IF NOT EXISTS ix_library_episodes_se ON library_episodes (season, episode)",
        "CREATE INDEX IF NOT EXISTS ix_library_episodes_path ON library_episodes (path)",
        "CREATE INDEX IF NOT EXISTS ix_library_movies_path ON library_movies (path)",
    ):
        try:
            c.execute(ddl)
        except sqlite3.Error as e:              # pragma: no cover - index is an optimisation
            log.warning("index creation failed (%s): %s", ddl, e)


def _migrate_wanted_key(c) -> None:
    """Enforce one want per (kind, series_id, season, episode).

    Older DBs keyed `wanted` on (..., title), so a TMDb episode retitle
    duplicated the want and it was hunted twice. Even the current UNIQUE
    constraint never covered movies: their season/episode are NULL, and SQLite
    treats NULLs in a UNIQUE constraint as distinct. An expression index with
    IFNULL() closes both holes without rebuilding the table — the old
    title-keyed constraint is a superset key, so it never rejects anything the
    new index allows.

    Duplicates are collapsed first (the index can't be built over them),
    keeping the row most likely to reflect reality: an in-flight grab over a
    plain want, then the most recently searched, then the oldest.
    """
    try:
        c.execute(
            "DELETE FROM wanted WHERE id IN ("
            "  SELECT id FROM ("
            "    SELECT id, ROW_NUMBER() OVER ("
            "      PARTITION BY kind, IFNULL(series_id, -1), IFNULL(season, -1), IFNULL(episode, -1)"
            "      ORDER BY (status = 'grabbed') DESC, IFNULL(last_search, '') DESC, id"
            "    ) AS rn FROM wanted"
            "  ) WHERE rn > 1)")
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_wanted_key ON wanted ("
            "kind, IFNULL(series_id, -1), IFNULL(season, -1), IFNULL(episode, -1))")
    except sqlite3.Error as e:
        # Loud on purpose: without this index concurrent reconciles duplicate
        # wants and the same item is grabbed twice.
        log.error("wanted-table key migration failed (%s); duplicate wants "
                  "are possible until it succeeds", e)


# ---- generic settings KV (the in-app settings editor uses this) ----
def get_setting(key: str, default: Any = None) -> Any:
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except (ValueError, TypeError):
        return row["value"]


def set_setting(key: str, value: Any) -> None:
    with connect() as c:
        c.execute("INSERT INTO settings (key, value) VALUES (?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))


def all_settings() -> dict:
    """User-facing settings only. Internal keys (leading underscore — the TMDb
    response cache, etc.) and secrets are excluded: they were being shipped to
    the Settings UI wholesale, ballooning the payload and leaking the session
    secret to any admin browser."""
    _EXCLUDE = {"session_secret"}
    with connect() as c:
        rows = c.execute("SELECT key, value FROM settings").fetchall()
    out = {}
    for r in rows:
        # '_' = internal caches; 'cfg.' = the settings store (config.py),
        # which holds the client password and API keys
        if r["key"].startswith(("_", "cfg.")) or r["key"] in _EXCLUDE:
            continue
        try:
            out[r["key"]] = json.loads(r["value"])
        except (ValueError, TypeError):
            out[r["key"]] = r["value"]
    return out


# ---- history ----
def add_history(event: str, title: str = "", detail: str = "", size: int = 0) -> None:
    from datetime import datetime
    with connect() as c:
        c.execute("INSERT INTO history (ts, event, title, detail, size) VALUES (?,?,?,?,?)",
                  (datetime.now().isoformat(timespec="seconds"), event, (title or "")[:500],
                   (detail or "")[:500], size))


def recent_history(limit: int = 100) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def history_stats() -> dict:
    """Aggregate counts + total size for the stats dashboard."""
    with connect() as c:
        by_event = {r["event"]: r["n"] for r in c.execute(
            "SELECT event, COUNT(*) AS n FROM history GROUP BY event").fetchall()}
        total = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size),0) AS s FROM history "
                          "WHERE event='completed'").fetchone()
    return {"by_event": by_event, "completed_count": total["n"],
            "completed_bytes": total["s"]}


# ---- subscriptions (scheduled-search auto-grab) ----
def list_subscriptions(enabled_only: bool = False) -> list[dict]:
    q = "SELECT * FROM subscriptions"
    if enabled_only:
        q += " WHERE enabled=1"
    q += " ORDER BY id"
    with connect() as c:
        return [dict(r) for r in c.execute(q).fetchall()]


def get_subscription(sid: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM subscriptions WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None


def create_subscription(title: str, query: str, media_type: str = "tv",
                        profile_id: int | None = None) -> int:
    from datetime import datetime
    with connect() as c:
        cur = c.execute(
            "INSERT INTO subscriptions (ts, title, media_type, query, profile_id, enabled) "
            "VALUES (?,?,?,?,?,1)",
            (datetime.now().isoformat(timespec="seconds"), title, media_type, query, profile_id))
        return cur.lastrowid


def update_subscription(sid: int, **fields) -> None:
    allowed = {"title", "query", "media_type", "profile_id", "enabled",
               "last_check", "last_grab"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    cols = ", ".join(f"{k}=?" for k in sets)
    with connect() as c:
        c.execute(f"UPDATE subscriptions SET {cols} WHERE id=?",
                  (*sets.values(), sid))


def delete_subscription(sid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM subscriptions WHERE id=?", (sid,))


def already_grabbed(title: str) -> bool:
    with connect() as c:
        return c.execute("SELECT 1 FROM grabbed WHERE title=?", (title,)).fetchone() is not None


def mark_grabbed(title: str, sub_id: int | None = None) -> bool:
    """Record a grabbed release. Returns False if it was already there (the
    UNIQUE(title) constraint dedupes), True if newly inserted."""
    from datetime import datetime
    try:
        with connect() as c:
            c.execute("INSERT INTO grabbed (ts, sub_id, title) VALUES (?,?,?)",
                      (datetime.now().isoformat(timespec="seconds"), sub_id, title))
        return True
    except sqlite3.IntegrityError:
        return False
