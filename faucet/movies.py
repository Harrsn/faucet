"""Monitored movies (Radarr-side).

Mirrors the series module for movies, but movies are simpler — there's no
episode list, just "do we have this movie or not." Add a movie (from TMDb),
the library scanner records movies on disk, and reconcile() marks each monitored
movie as have/wanted by matching normalized title + year. The hunter searches
for wanted movies and grabs the best release per profile.
"""
from __future__ import annotations

import logging
from datetime import datetime

from . import db
from . import tmdb
from . import library

log = logging.getLogger("faucet.movies")


def add_movie(tmdb_id: int, title: str, year: int | None, poster: str | None,
              profile_id: int | None = None) -> int:
    db.init()
    now = datetime.now().isoformat(timespec="seconds")
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO movies (tmdb_id, title, year, poster, profile_id, monitored, added_ts) "
            "VALUES (?,?,?,?,?,1,?) "
            # don't wipe an existing profile when re-added with none supplied
            "ON CONFLICT(tmdb_id) DO UPDATE SET monitored=1, "
            "profile_id=COALESCE(excluded.profile_id, movies.profile_id)",
            (tmdb_id, title, year, poster, profile_id, now))
        mid = cur.lastrowid
        if not mid:
            mid = c.execute("SELECT id FROM movies WHERE tmdb_id=?", (tmdb_id,)).fetchone()["id"]
    reconcile(mid)
    return mid


def collection_view(collection_id: int, visible: set[int] | None = None) -> dict:
    """A TMDb collection with each movie's standing here: "have" (on disk),
    "monitored" (wanted, not here yet) or "absent". `visible` limits what a
    member is told about to the movies they can see (None = everything): a
    movie in a library hidden from them reads as absent, with no id."""
    col = tmdb.collection(collection_id)
    if not col:
        return {}
    with db.connect() as c:
        mine = {r["tmdb_id"]: dict(r) for r in c.execute(
            "SELECT id, tmdb_id, status, monitored FROM movies WHERE tmdb_id IS NOT NULL")}
    parts = []
    for p in col["parts"]:
        m = mine.get(p["tmdb_id"])
        if m and visible is not None and m["id"] not in visible:
            m = None
        state = "absent" if not m else "have" if m["status"] == "have" else \
            "monitored" if m["monitored"] else "absent"
        parts.append({**p, "movie_id": m["id"] if m and state != "absent" else None, "state": state})
    return {**col, "parts": parts, "have": sum(p["state"] == "have" for p in parts),
            "monitored": sum(p["state"] == "monitored" for p in parts), "total": len(parts)}


def monitor_collection(collection_id: int, profile_id: int | None = None) -> dict:
    """Monitor every movie of a collection that isn't monitored yet (ones not
    released yet included: they're hunted once there is something to find)."""
    col = collection_view(collection_id)
    if not col:
        return {"added": 0, "titles": []}
    added = []
    for p in col["parts"]:
        if p["state"] == "absent":
            add_movie(p["tmdb_id"], p["title"], p["year"], p["poster"], profile_id)
            added.append(p["title"])
    return {"added": len(added), "titles": added}


def get_movie(movie_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM movies WHERE id=?", (movie_id,)).fetchone()
    return dict(r) if r else None


def list_movies() -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM movies ORDER BY title").fetchall()
    return [dict(r) for r in rows]


def delete_movie(movie_id: int) -> None:
    with db.connect() as c:
        c.execute("DELETE FROM movies WHERE id=?", (movie_id,))
        c.execute("DELETE FROM wanted WHERE kind='movie' AND series_id=?", (movie_id,))


def _movie_matches(lib_title: str, lib_year, mon_title: str, mon_year) -> bool:
    """Does a library movie match a monitored movie? Handles the common case
    where the disk folder is a truncated/abbreviated form of TMDb's canonical
    title ('The Chronicles of Narnia' folder vs 'The Chronicles of Narnia: The
    Lion, the Witch and the Wardrobe'). Strategy:
      - if years are both known and differ by >1, it's NOT a match (this is what
        disambiguates three Narnia films all foldered as 'The Chronicles of Narnia')
      - then accept exact normalized equality, OR one title being a token-subset
        of the other (prefix/contains), so truncated folders still match.
    """
    lk = library.normalize_title(lib_title)
    mk = library.normalize_title(mon_title)
    if not lk or not mk:
        return False
    if lk == mk:
        # exact title: allow a 1-year metadata fuzz
        if lib_year and mon_year and abs(int(lib_year) - int(mon_year)) > 1:
            return False
        return True
    # Subset/truncated-title match: the year is doing the disambiguation work
    # (e.g. Mockingjay Part 1 2014 vs Part 2 2015 share a truncated folder name),
    # so require EXACT year agreement here. If either year is missing we can't
    # safely disambiguate a subset match, so refuse.
    if not lib_year or not mon_year or int(lib_year) != int(mon_year):
        return False
    a, b = sorted([lk.split(), mk.split()], key=len)  # a = shorter
    if b[:len(a)] == a:                  # contiguous prefix
        return True
    if set(a).issubset(set(b)) and len(a) >= 2:   # all shorter words present
        return True
    return False


def _owned_row(m: dict):
    """The library_movies row that satisfies monitored movie `m`, or None."""
    with db.connect() as c:
        lib = c.execute("SELECT title, year, quality, source, path "
                        "FROM library_movies").fetchall()
    for r in lib:
        if _movie_matches(r["title"], r["year"], m["title"], m.get("year")):
            return r
    return None


def owned_quality(movie_id: int) -> tuple[bool, str | None, bool]:
    """(owned, quality, is_cam) for a monitored movie — what an upgrade grab
    has to beat."""
    m = get_movie(movie_id)
    r = _owned_row(m) if m else None
    if r is None:
        return False, None, False
    return True, r["quality"], r["source"] == "CAM"


def reconcile(movie_id: int) -> dict:
    """Mark a monitored movie have/wanted by matching the library. Uses
    year-anchored subset matching so truncated disk folders still match TMDb's
    full canonical titles. Populates the wanted table for missing movies."""
    m = get_movie(movie_id)
    if not m:
        return {"have": False}
    owned = _owned_row(m)
    have = owned is not None
    from .series import GRAB_RETRY_HOURS, _profile_min_res
    from .library import RES_RANK
    import os as _os

    # ── quality-upgrade check (the Radarr side of upgrades) ──
    # A movie ON disk can still be wanted at better quality: below the
    # profile's target resolution, or a cam-family rip (always upgrade-
    # eligible). Honors HUNT_UPGRADES=0 like the series side.
    upgrade_needed = False
    if have and _os.environ.get("HUNT_UPGRADES", "1").strip().lower() not in (
            "0", "false", "no", "off"):
        profile_id = m.get("profile_id")
        if not profile_id:
            try:
                pid = db.get_setting("default_profile_id", None)
                profile_id = int(pid) if pid else None
            except Exception:                    # noqa: BLE001
                profile_id = None
        target_rank = RES_RANK.get(_profile_min_res(profile_id), 0)
        owned_q = owned["quality"]
        owned_cam = owned["source"] == "CAM"
        if target_rank and owned_cam:
            upgrade_needed = True                # a cam is never good enough
        elif target_rank and owned_q and RES_RANK.get(owned_q, 0) < target_rank:
            upgrade_needed = True

    with db.connect() as c:
        c.execute("UPDATE movies SET status=? WHERE id=?",
                  ("have" if have else "wanted", movie_id))
        if have and not upgrade_needed:
            # on disk at (or above) target — retire any want, incl. stale 'grabbed'
            c.execute("DELETE FROM wanted WHERE kind='movie' AND series_id=?",
                      (movie_id,))
    if not have or upgrade_needed:
        from . import wants
        title = f"{m['title']} {m['year']}" if m.get("year") else m["title"]
        wants.upsert("movie", movie_id, None, None, title,
                     "upgrade" if have else "missing", GRAB_RETRY_HOURS)
    return {"have": have, "upgrade": upgrade_needed}


def reconcile_all() -> dict:
    total = {"have": 0, "wanted": 0}
    for m in list_movies():
        if not m.get("monitored"):
            continue
        r = reconcile(m["id"])
        total["have" if r["have"] else "wanted"] += 1
    return total


def movie_detail(movie_id: int) -> dict:
    """Detail view for a movie: the monitored entry, the on-disk file (if owned,
    with quality/size/path), and TMDb metadata."""
    m = get_movie(movie_id)
    if not m:
        return {"movie": None}
    # find the owned library file via the same matcher reconcile uses
    with db.connect() as c:
        lib = c.execute("SELECT title, year, quality, source, path, size FROM library_movies").fetchall()
    owned = None
    for r in lib:
        if _movie_matches(r["title"], r["year"], m["title"], m.get("year")):
            owned = dict(r)
            break
    meta = {}
    try:
        meta = tmdb.details(m["tmdb_id"], "movie")
    except Exception:                            # noqa: BLE001
        meta = {}
    return {"movie": m, "file": owned, "meta": meta}
