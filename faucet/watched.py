"""Putting Plex's watched state to work.

Faucet already mirrors what has been watched (plex.sync_watched, every 30
minutes, for the Plex account the token belongs to). Two things use it:

  * next_up(): the next few missing episodes of a show somebody is in the
    middle of. The hunt looks for those before the rest of the backlog
    (HUNT_WATCHING_FIRST, on by default), because they are the ones that
    will be noticed tonight.

  * movie_candidates() / retire_movies(): movies watched more than
    WATCHED_CLEANUP_DAYS ago, as a "reclaim space" list in Settings →
    Maintenance. Nothing is removed on its own. Retiring one moves its file
    to _superseded/ beside its library (reversible, as duplicates are) and
    stops monitoring it, so it isn't downloaded again.

"Watched" means watched on that one Plex account. Other people's viewing
isn't visible here, which is why cleanup is a list to act on, never a rule.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from . import db, plex

log = logging.getLogger("faucet.watched")


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except ValueError:
        return default


def next_up(active_days: int | None = None, ahead: int | None = None) -> set[tuple[int, int, int]]:
    """(series_id, season, episode) for the episodes right after the last one
    watched, for every show watched within `active_days`. Specials (season 0)
    are ignored on both sides."""
    active_days = _int("WATCHING_ACTIVE_DAYS", 30) if active_days is None else active_days
    ahead = _int("WATCHING_AHEAD", 3) if ahead is None else ahead
    cutoff = (datetime.now() - timedelta(days=active_days)).isoformat(timespec="seconds")
    out: set[tuple[int, int, int]] = set()
    with db.connect() as c:
        plex.ensure_watched_schema(c)
        shows = c.execute(
            "SELECT s.id AS sid, MAX(w.season * 100000 + w.episode) AS last "
            "FROM plex_watched w JOIN series s ON s.tmdb_id = w.tmdb_id "
            "WHERE w.kind='episode' AND w.season > 0 "
            "GROUP BY s.id HAVING MAX(COALESCE(w.last_viewed, '')) >= ?", (cutoff,)).fetchall()
        for row in shows:
            nxt = c.execute(
                "SELECT season, episode FROM series_episodes WHERE series_id=? AND season > 0 "
                "AND season * 100000 + episode > ? ORDER BY season, episode LIMIT ?",
                (row["sid"], row["last"], max(1, ahead))).fetchall()
            out.update((row["sid"], e["season"], e["episode"]) for e in nxt)
    return out


def movie_candidates(days: int | None = None) -> list[dict]:
    """Movies in the library that were last watched more than `days` ago,
    biggest first."""
    from . import libraries, movies as movies_mod
    days = _int("WATCHED_CLEANUP_DAYS", 30) if days is None else days
    cutoff = (datetime.now() - timedelta(days=max(0, days))).isoformat(timespec="seconds")
    with db.connect() as c:
        plex.ensure_watched_schema(c)
        seen = {r["tmdb_id"]: r for r in c.execute(
            "SELECT tmdb_id, views, last_viewed FROM plex_watched WHERE kind='movie' "
            "AND last_viewed IS NOT NULL AND last_viewed <= ?", (cutoff,))}
        monitored = [dict(r) for r in c.execute("SELECT * FROM movies WHERE tmdb_id IS NOT NULL")]
        files = [dict(r) for r in c.execute("SELECT id, title, year, quality, path, size FROM library_movies")]
    out = []
    for m in monitored:
        w = seen.get(m["tmdb_id"])
        if not w:
            continue
        f = next((x for x in files if movies_mod._movie_matches(x["title"], x["year"], m["title"], m.get("year"))), None)
        if not f or not f.get("path"):
            continue
        lib = libraries.containing(Path(f["path"]))
        out.append({"movie_id": m["id"], "title": m["title"], "year": m.get("year"),
                    "quality": f.get("quality"), "size": f.get("size") or 0, "name": Path(f["path"]).name,
                    "library": (lib or {}).get("name"), "views": w["views"], "last_viewed": w["last_viewed"]})
    return sorted(out, key=lambda x: -x["size"])


def retire_movies(movie_ids: list[int]) -> dict:
    """Move these movies' files to _superseded/ and stop monitoring them.
    Only movies movie_candidates() currently lists are touched, so a stale or
    made-up id does nothing."""
    from . import library
    from .hook import record
    wanted = {int(i) for i in movie_ids}
    todo = [c for c in movie_candidates() if c["movie_id"] in wanted]
    moved = freed = 0
    failed: list[str] = []
    for item in todo:
        with db.connect() as c:
            row = [r for r in c.execute("SELECT id, path, size FROM library_movies")
                   if r["path"] and Path(r["path"]).name == item["name"]]
        if len(row) != 1:
            failed.append(item["title"])
            continue
        path = Path(row[0]["path"])
        try:
            anchor = library._anchor(path)
            base = library._parking(anchor)
            if base is None or not path.exists():
                raise OSError("file or parking folder unavailable")
            library._park(path, anchor, base)
        except (OSError, ValueError) as e:
            log.warning("couldn't retire %s: %s", path, e)
            failed.append(item["title"])
            continue
        with db.connect() as c:
            c.execute("DELETE FROM library_movies WHERE id=?", (row[0]["id"],))
            c.execute("UPDATE movies SET monitored=0, status='wanted' WHERE id=?", (item["movie_id"],))
            c.execute("DELETE FROM wanted WHERE kind='movie' AND series_id=?", (item["movie_id"],))
        moved += 1
        freed += row[0]["size"] or 0
        record("retired", item["title"], "watched; file moved to _superseded/, no longer monitored",
               row[0]["size"] or 0)
    return {"moved": moved, "bytes": freed, "failed": failed}
