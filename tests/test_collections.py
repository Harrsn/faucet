"""Movie collections: what's here, what isn't, and monitoring the rest."""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

LOTR = {"id": 119, "name": "The Lord of the Rings Collection", "overview": "", "poster_path": "/c.jpg",
        "parts": [{"id": 122, "title": "The Return of the King", "release_date": "2003-12-17", "poster_path": "/3.jpg"},
                  {"id": 120, "title": "The Fellowship of the Ring", "release_date": "2001-12-18", "poster_path": "/1.jpg"},
                  {"id": 121, "title": "The Two Towers", "release_date": "2002-12-18", "poster_path": None},
                  {"id": 999, "title": "The Hunt for Gollum", "release_date": ""},
                  {"id": None, "title": "junk"}]}


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"
    for d in ("movies", "Mamaw/Movies"):
        (root / d).mkdir(parents=True)
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "libraries", "access", "library", "movies",
                      "auth", "auth_routes", "app")}
    mods["db"].init()
    T = mods["tmdb"]
    calls = []

    def fake_get(path, params):
        calls.append(path)
        if path == "/collection/119":
            return LOTR
        if path == "/movie/120":
            return {"id": 120, "title": "The Fellowship of the Ring",
                    "belongs_to_collection": {"id": 119, "name": LOTR["name"]}}
        if path.startswith("/movie/"):
            return {"id": int(path.rsplit("/", 1)[1]), "title": "Standalone"}
        raise T.requests.RequestException("no such thing")
    monkeypatch.setattr(T, "enabled", lambda: True)
    monkeypatch.setattr(T, "_get", fake_get)
    monkeypatch.setattr(mods["movies"], "reconcile", lambda mid: {})
    mm, _ = mods["libraries"].add("Mamaw's Movies", "movie", str(root / "Mamaw" / "Movies"))
    from fastapi.testclient import TestClient

    def client(user, pw):
        c = TestClient(mods["app"].app)
        assert c.post("/api/auth/login", json={"username": user, "password": pw}).status_code == 200
        c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
        return c
    TestClient(mods["app"].app).post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin = client("admin", "adminpass123")
    admin.post("/api/admin/users", json={"username": "mamaw", "password": "mamawpass1234",
                                         "role": "user", "status": "active"})
    with mods["db"].connect() as c:
        fellowship = c.execute("INSERT INTO movies (tmdb_id,title,year,status,monitored) VALUES (120,?,2001,'have',1)",
                               ("The Fellowship of the Ring",)).lastrowid
        towers = c.execute("INSERT INTO movies (tmdb_id,title,year,status,monitored) VALUES (121,?,2002,'wanted',1)",
                           ("The Two Towers",)).lastrowid
        solo = c.execute("INSERT INTO movies (tmdb_id,title,year,status,monitored) VALUES (7,'Standalone',1999,'have',1)"
                         ).lastrowid
    return SimpleNamespace(m=mods, db=mods["db"], admin=admin, client=client, calls=calls, mm=mm,
                           fellowship=fellowship, towers=towers, solo=solo)


def test_a_collection_lists_its_movies_in_release_order_with_their_standing(env):
    col = env.admin.get("/api/movies/collections/119").json()
    assert [(p["title"], p["state"], p["movie_id"]) for p in col["parts"]] == [
        ("The Fellowship of the Ring", "have", env.fellowship),
        ("The Two Towers", "monitored", env.towers),
        ("The Return of the King", "absent", None),
        ("The Hunt for Gollum", "absent", None)]                        # no date yet: last
    assert (col["have"], col["monitored"], col["total"]) == (1, 1, 4)
    assert col["parts"][0]["year"] == 2001 and col["parts"][3]["year"] is None
    env.admin.get("/api/movies/collections/119")
    assert env.calls.count("/collection/119") == 1                     # cached
    assert env.admin.get("/api/movies/collections/5").status_code == 404


def test_the_movie_page_carries_its_collection(env):
    d = env.admin.get(f"/api/movies/{env.fellowship}/detail").json()
    assert d["collection"]["name"] == LOTR["name"] and d["collection"]["have"] == 1
    assert env.admin.get(f"/api/movies/{env.solo}/detail").json()["collection"] is None
    env.admin.get(f"/api/movies/{env.solo}/detail")
    assert env.calls.count("/movie/7") == 1                            # "not in a collection" is cached too


def test_monitoring_the_rest_adds_only_what_is_missing(env):
    r = env.admin.post("/api/movies/collections/119/monitor", json={}).json()
    assert r == {"added": 2, "titles": ["The Return of the King", "The Hunt for Gollum"]}
    col = env.admin.get("/api/movies/collections/119").json()
    assert (col["have"], col["monitored"]) == (1, 3)
    with env.db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM movies").fetchone()[0] == 5
        king = dict(c.execute("SELECT title, year, monitored FROM movies WHERE tmdb_id=122").fetchone())
    assert king == {"title": "The Return of the King", "year": 2003, "monitored": 1}
    assert env.admin.post("/api/movies/collections/119/monitor").json()["added"] == 0
    assert env.admin.post("/api/movies/collections/5/monitor", json={}).status_code == 404


def test_members_only_learn_about_movies_they_can_see(env):
    uid = env.m["auth"].get_user_by_name("mamaw")["id"]
    env.m["access"].set_access(uid, [env.mm], None, None)              # the LOTR films are elsewhere
    mamaw = env.client("mamaw", "mamawpass1234")
    col = mamaw.get("/api/movies/collections/119").json()
    assert {p["state"] for p in col["parts"]} == {"absent"} and all(p["movie_id"] is None for p in col["parts"])
    assert (col["have"], col["monitored"]) == (0, 0)
    assert mamaw.post("/api/movies/collections/119/monitor", json={}).status_code == 403
    assert mamaw.get(f"/api/movies/{env.fellowship}/detail").status_code == 404


def test_a_tmdb_outage_does_not_break_the_movie_page(env, monkeypatch):
    def down(path, params):
        raise env.m["tmdb"].requests.RequestException("tmdb is down")
    monkeypatch.setattr(env.m["tmdb"], "_get", down)
    r = env.admin.get(f"/api/movies/{env.fellowship}/detail")
    assert r.status_code == 200 and r.json()["collection"] is None
