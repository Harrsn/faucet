"""Plex watched state at work: next-up hunt priority and the watched-movies list."""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


def _ago(days):
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"
    (root / "movies").mkdir(parents=True)
    (root / "tvshows").mkdir()
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "libraries", "plex", "library", "movies", "series", "watched",
                      "scheduler", "auth", "auth_routes", "app")}
    mods["db"].init()
    with mods["db"].connect() as c:
        mods["plex"].ensure_watched_schema(c)
    from fastapi.testclient import TestClient
    c = TestClient(mods["app"].app)
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
    return SimpleNamespace(m=mods, db=mods["db"], W=mods["watched"], root=root, admin=c,
                           monkeypatch=monkeypatch)


def _show(env, tmdb, title, episodes, watched, viewed_days_ago):
    with env.db.connect() as c:
        sid = c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (?,?,1)", (tmdb, title)).lastrowid
        for s, e in episodes:
            c.execute("INSERT INTO series_episodes (series_id,season,episode,air_date) VALUES (?,?,?,?)",
                      (sid, s, e, "2026-01-01"))
        for s, e in watched:
            c.execute("INSERT INTO plex_watched (kind,tmdb_id,season,episode,views,last_viewed) "
                      "VALUES ('episode',?,?,?,1,?)", (tmdb, s, e, _ago(viewed_days_ago)))
    return sid


def test_next_up_is_the_episodes_after_the_last_one_watched(env):
    eps = [(0, 1)] + [(1, n) for n in range(1, 7)] + [(2, 1), (2, 2)]
    a = _show(env, 1, "Watching", eps, [(1, 1), (1, 2), (1, 5), (0, 1)], viewed_days_ago=2)
    _show(env, 2, "Dropped", eps, [(1, 1)], viewed_days_ago=90)          # not watched lately
    _show(env, 3, "Never started", eps, [], viewed_days_ago=0)
    caught_up = _show(env, 4, "Caught up", [(1, 1), (1, 2)], [(1, 2)], viewed_days_ago=1)
    up = env.W.next_up()
    # after S01E05 (the furthest watched, gaps and specials ignored): E06, then into season 2
    assert up == {(a, 1, 6), (a, 2, 1), (a, 2, 2)}
    assert not any(sid == caught_up for sid, _s, _e in up)
    assert env.W.next_up(ahead=1) == {(a, 1, 6)}
    assert env.W.next_up(active_days=365) >= up and len(env.W.next_up(active_days=365)) > len(up)


def test_the_hunt_looks_for_next_up_episodes_first(env):
    a = _show(env, 1, "Watching", [(1, n) for n in range(1, 5)], [(1, 1)], viewed_days_ago=1)
    b = _show(env, 2, "Backlog", [(1, 1), (1, 2)], [], viewed_days_ago=0)
    with env.db.connect() as c:
        for sid, s, e, reason, searches in ((b, 1, 1, "missing", 0), (b, 1, 2, "missing", 0),
                                            (a, 1, 2, "missing", 3), (a, 1, 3, "upgrade", 0),
                                            (a, 1, 1, "missing", 0)):
            c.execute("INSERT INTO wanted (kind,series_id,season,episode,reason,status,search_count) "
                      "VALUES ('episode',?,?,?,?,'wanted',?)", (sid, s, e, reason, searches))
    order = [(w["series_id"], w["season"], w["episode"]) for w in env.m["scheduler"]._hunt_candidates()]
    # S01E02 is next up: first even though it has been searched 3 times already.
    # S01E03 is next up too, but only wanted as an upgrade, so it waits its turn.
    assert order[0] == (a, 1, 2)
    assert order.index((a, 1, 3)) > 0 and set(order[1:4]) >= {(b, 1, 1), (b, 1, 2)}
    env.monkeypatch.setenv("HUNT_WATCHING_FIRST", "0")
    order = [(w["series_id"], w["season"], w["episode"]) for w in env.m["scheduler"]._hunt_candidates()]
    assert order[-1] == (a, 1, 2)                                        # back to backed-off last


def _movie(env, tmdb, title, year, mb, viewed_days_ago=None, views=1):
    path = env.root / "movies" / f"{title} ({year}).mkv"
    path.write_bytes(b"x" * int(mb * 1024))
    (env.root / "movies" / f"{title} ({year}).en.srt").write_text("sub")
    with env.db.connect() as c:
        mid = c.execute("INSERT INTO movies (tmdb_id,title,year,status,monitored) VALUES (?,?,?,'have',1)",
                        (tmdb, title, year)).lastrowid
        c.execute("INSERT INTO library_movies (title,year,quality,path,size) VALUES (?,?,?,?,?)",
                  (title, year, "1080p", str(path), path.stat().st_size))
        if viewed_days_ago is not None:
            c.execute("INSERT INTO plex_watched (kind,tmdb_id,views,last_viewed) VALUES ('movie',?,?,?)",
                      (tmdb, views, _ago(viewed_days_ago)))
    return mid, path


def test_watched_movies_are_listed_after_the_window_biggest_first(env):
    env.monkeypatch.setattr(env.m["plex"], "enabled", lambda: True)
    old_small, _ = _movie(env, 1, "Old Small", 2001, 1, viewed_days_ago=90)
    old_big, _ = _movie(env, 2, "Old Big", 2002, 5, viewed_days_ago=45, views=3)
    _movie(env, 3, "Just Watched", 2003, 9, viewed_days_ago=3)
    _movie(env, 4, "Unwatched", 2004, 9)
    d = env.admin.get("/api/library/watched").json()
    assert d["enabled"] and d["days"] == 30
    assert [i["movie_id"] for i in d["items"]] == [old_big, old_small]
    assert d["items"][0]["views"] == 3 and d["bytes"] == sum(i["size"] for i in d["items"])
    env.monkeypatch.setenv("WATCHED_CLEANUP_DAYS", "0")
    assert env.admin.get("/api/library/watched").json()["count"] == 3
    env.monkeypatch.setattr(env.m["plex"], "enabled", lambda: False)
    assert env.admin.get("/api/library/watched").json() == {
        "enabled": False, "items": [], "count": 0, "bytes": 0, "days": 0}


def test_retiring_parks_the_file_and_stops_monitoring(env):
    env.monkeypatch.setattr(env.m["plex"], "enabled", lambda: True)
    mid, path = _movie(env, 1, "Old One", 2001, 2, viewed_days_ago=90)
    keep, keep_path = _movie(env, 2, "Fresh", 2002, 2, viewed_days_ago=1)
    with env.db.connect() as c:
        c.execute("INSERT INTO wanted (kind,series_id,reason,status) VALUES ('movie',?,'upgrade','wanted')", (mid,))
    # an id that isn't on the list (watched too recently) is ignored, as is a made-up one
    r = env.admin.post("/api/library/watched/retire", json={"movie_ids": [mid, keep, 999]}).json()
    assert (r["moved"], r["failed"]) == (1, []) and r["bytes"] == 2 * 1024
    parked = env.root / "_superseded" / "movies"
    assert not path.exists() and (parked / path.name).exists()
    assert (parked / "Old One (2001).en.srt").exists()                   # subtitles go with it
    assert (env.root / "_superseded" / ".plexignore").exists()
    assert keep_path.exists()
    with env.db.connect() as c:
        m = dict(c.execute("SELECT monitored, status FROM movies WHERE id=?", (mid,)).fetchone())
        assert m == {"monitored": 0, "status": "wanted"}                  # not downloaded again
        assert c.execute("SELECT COUNT(*) FROM wanted WHERE kind='movie' AND series_id=?", (mid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM library_movies").fetchone()[0] == 1
        assert c.execute("SELECT monitored FROM movies WHERE id=?", (keep,)).fetchone()[0] == 1
    assert env.admin.get("/api/library/watched").json()["count"] == 0
    assert env.admin.post("/api/library/watched/retire", json={"movie_ids": []}).status_code == 400


def test_a_missing_file_is_reported_not_forgotten(env):
    env.monkeypatch.setattr(env.m["plex"], "enabled", lambda: True)
    mid, path = _movie(env, 1, "Vanished", 2001, 1, viewed_days_ago=90)
    path.unlink()
    r = env.admin.post("/api/library/watched/retire", json={"movie_ids": [mid]}).json()
    assert (r["moved"], r["failed"]) == (0, ["Vanished"])
    with env.db.connect() as c:
        assert c.execute("SELECT monitored FROM movies WHERE id=?", (mid,)).fetchone()[0] == 1


def test_watched_cleanup_is_admin_only(env):
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    from fastapi.testclient import TestClient
    bob = TestClient(env.m["app"].app)
    bob.post("/api/auth/login", json={"username": "bob", "password": "bobpass12345"})
    bob.headers.update({"X-CSRF-Token": bob.cookies.get("faucet_csrf")})
    assert bob.get("/api/library/watched").status_code == 403
    assert bob.post("/api/library/watched/retire", json={"movie_ids": [1]}).status_code == 403
