"""Plex watchlist sync."""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    monkeypatch.setenv("PLEX_URL", "http://plex.test:32400")
    monkeypatch.setenv("PLEX_TOKEN", "tok")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "plex", "movies", "series", "watchlist",
                      "auth", "auth_routes", "app")}
    mods["db"].init()
    WL, P = mods["watchlist"], mods["plex"]
    state = SimpleNamespace(items=[], meta={}, calls=[], fail=None)

    def fake_get(path, url=None, token=None, timeout=10):
        state.calls.append((url, path))
        if state.fail:
            raise P.PlexError(state.fail)
        assert url == WL.DISCOVER
        if path.startswith("/library/sections/watchlist/all"):
            start = int(path.split("X-Plex-Container-Start=")[1].split("&")[0])
            size = int(path.split("X-Plex-Container-Size=")[1])
            return {"totalSize": len(state.items), "Metadata": state.items[start:start + size]}
        if path.startswith("/library/metadata/"):
            return {"Metadata": [state.meta.get(path.rsplit("/", 1)[1], {})]}
        return {}
    monkeypatch.setattr(P, "_get", fake_get)
    added = []
    monkeypatch.setattr(mods["tmdb"], "enabled", lambda: True)
    monkeypatch.setattr(mods["tmdb"], "details", lambda tid, kind, fresh=False: {
        "title": f"TMDb {kind} {tid}", "year": 2020, "poster": "/p.jpg"})
    monkeypatch.setattr(mods["tmdb"], "search", lambda q, kind="multi": (
        [{"tmdb_id": 777, "title": "Searched Show", "year": 2019}] if q == "Searched Show" else []))

    def add(kind):
        def _add(tid, title, year, poster, profile_id=None):
            added.append((kind, tid, title))
            with mods["db"].connect() as c:
                c.execute(f"INSERT INTO {'series' if kind == 'tv' else 'movies'} (tmdb_id, title) VALUES (?,?)",
                          (tid, title))
            return 1
        return _add
    monkeypatch.setattr(mods["series"], "add_series", add("tv"))
    monkeypatch.setattr(mods["movies"], "add_movie", add("movie"))
    from fastapi.testclient import TestClient
    c = TestClient(mods["app"].app)
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
    return SimpleNamespace(m=mods, db=mods["db"], WL=WL, s=state, added=added, admin=c, monkeypatch=monkeypatch)


def _item(kind, title, tmdb=None, key=None, year=2020):
    d = {"type": kind, "title": title, "year": year, "ratingKey": key or title}
    if tmdb:
        d["Guid"] = [{"id": "imdb://tt1"}, {"id": f"tmdb://{tmdb}"}]
    return d


def test_new_titles_are_monitored_once(env):
    env.s.items = [_item("movie", "Dune", 10), _item("show", "The Bear", 20),
                   _item("artist", "Not video", 30)]
    out = env.WL.sync()
    assert env.added == [("movie", 10, "TMDb movie 10"), ("tv", 20, "TMDb tv 20")]
    assert (out["seen"], out["added"], out["unmatched"]) == (3, ["TMDb movie 10", "TMDb tv 20"], 0)
    # still on the watchlist next time: nothing happens
    assert env.WL.sync()["added"] == [] and len(env.added) == 2
    # removed from Faucet by hand, still bookmarked in Plex: not added again
    with env.db.connect() as c:
        c.execute("DELETE FROM movies")
    out = env.WL.sync()
    assert out["added"] == [] and out["already"] == 2 and len(env.added) == 2


def test_titles_already_here_are_left_alone(env):
    with env.db.connect() as c:
        c.execute("INSERT INTO movies (tmdb_id, title) VALUES (10, 'Dune')")
    env.s.items = [_item("movie", "Dune", 10)]
    out = env.WL.sync()
    assert env.added == [] and out["already"] == 1
    with env.db.connect() as c:
        assert c.execute("SELECT added FROM plex_watchlist").fetchone()["added"] == 0


def test_ids_come_from_metadata_then_a_title_search(env):
    env.s.items = [_item("movie", "By Metadata", key="k1"), _item("show", "Searched Show", key="k2", year=2019),
                   _item("movie", "Nobody Knows", key="k3")]
    env.s.meta = {"k1": {"Guid": [{"id": "tmdb://55"}]}}
    out = env.WL.sync()
    assert env.added == [("movie", 55, "TMDb movie 55"), ("tv", 777, "TMDb tv 777")]
    assert out["unmatched"] == 1


def test_a_long_watchlist_arrives_a_few_at_a_time(env):
    env.s.items = [_item("movie", f"M{n}", 100 + n) for n in range(130)]      # more than one page
    out = env.WL.sync()
    assert (out["seen"], len(out["added"]), out["waiting"]) == (130, 10, 120)
    env.monkeypatch.setenv("WATCHLIST_MAX_PER_SYNC", "200")
    assert len(env.WL.sync()["added"]) == 120 and len(env.added) == 130


def test_it_is_off_until_switched_on(env):
    env.s.items = [_item("movie", "Dune", 10)]
    assert env.WL.enabled() is False
    env.WL.run()
    assert env.added == [] and env.s.calls == []                              # plex.tv isn't even asked
    r = env.admin.put("/api/plex/watchlist", json={"on": True}).json()
    assert r["on"] is True and env.WL.enabled()
    env.WL.run()
    assert len(env.added) == 1
    st = env.WL.status()
    assert st["last"]["added"] == 1 and st["last"]["error"] is None
    env.admin.put("/api/plex/watchlist", json={"on": False})
    env.s.items.append(_item("movie", "Heat", 11))
    env.WL.run()
    assert len(env.added) == 1


def test_sync_now_works_with_the_switch_off_and_reports_failures(env):
    env.s.items = [_item("show", "The Bear", 20)]
    r = env.admin.post("/api/plex/watchlist/sync").json()
    assert r["added"] == ["TMDb tv 20"] and r["on"] is False
    env.s.fail = "Plex refused the token (401)"
    r = env.admin.post("/api/plex/watchlist/sync")
    assert r.status_code == 502 and "401" in r.json()["detail"]
    env.WL.set_enabled(True)
    env.WL.run()                                                              # the tick must survive it
    assert "401" in env.WL.status()["last"]["error"] and env.WL.status()["last"]["added"] == 1


def test_one_title_failing_does_not_stop_the_rest(env):
    env.s.items = [_item("movie", "Bad", 1), _item("movie", "Good", 2)]
    real = env.m["movies"].add_movie

    def flaky(tid, *a, **k):
        if tid == 1:
            raise RuntimeError("tmdb hiccup")
        return real(tid, *a, **k)
    env.monkeypatch.setattr(env.m["movies"], "add_movie", flaky)
    out = env.WL.sync()
    assert out["added"] == ["TMDb movie 2"]
    env.monkeypatch.setattr(env.m["movies"], "add_movie", real)
    assert env.WL.sync()["added"] == ["TMDb movie 1"]                         # retried, not forgotten


def test_watchlist_endpoints_are_admin_only(env):
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    from fastapi.testclient import TestClient
    bob = TestClient(env.m["app"].app)
    bob.post("/api/auth/login", json={"username": "bob", "password": "bobpass12345"})
    bob.headers.update({"X-CSRF-Token": bob.cookies.get("faucet_csrf")})
    assert bob.put("/api/plex/watchlist", json={"on": True}).status_code == 403
    assert bob.post("/api/plex/watchlist/sync").status_code == 403
