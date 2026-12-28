"""Problem reports and their one-click fixes."""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "notify", "subtitles", "problems", "requests_flow",
                      "auth", "auth_routes", "app")}
    db = mods["db"]
    db.init()
    monkeypatch.setattr(mods["tmdb"], "enabled", lambda: False)
    from fastapi.testclient import TestClient

    def client(user=None, pw=None):
        c = TestClient(mods["app"].app, follow_redirects=False)
        if user:
            assert c.post("/api/auth/login", json={"username": user, "password": pw}).status_code == 200
            c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
        return c

    client().post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin = client("admin", "adminpass123")
    for name in ("bob", "sue"):
        admin.post("/api/admin/users", json={"username": name, "password": f"{name}pass12345",
                                             "role": "user", "status": "active"})
    # a show with one episode on disk, and a movie on disk
    tv, mv = tmp_path / "media" / "tvshows", tmp_path / "media" / "movies"
    ep = tv / "Bluey" / "Season 01" / "Bluey - S01E02.mkv"
    film = mv / "Dune (2021)" / "Dune (2021).mkv"
    for f in (ep, film):
        f.parent.mkdir(parents=True)
        f.write_bytes(b"video")
    (film.parent / "Dune (2021).en.srt").write_text("old subtitle")
    with db.connect() as c:
        sid = c.execute("INSERT INTO series (tmdb_id,title,monitored,monitor_mode,added_ts) "
                        "VALUES (7,'Bluey',1,'future','2020-01-01T00:00:00')").lastrowid
        c.execute("INSERT INTO series_episodes (series_id,season,episode,title,air_date) "
                  "VALUES (?,1,2,'Hospital','2018-10-01')", (sid,))
        c.execute("INSERT INTO library_episodes (series_id,show_name,season,episode,quality,path,size) "
                  "VALUES (?,?,1,2,'1080p',?,5)", (sid, "Bluey", str(ep)))
        mid = c.execute("INSERT INTO movies (tmdb_id,title,year,status,added_ts) "
                        "VALUES (9,'Dune',2021,'have','2020-01-01T00:00:00')").lastrowid
        c.execute("INSERT INTO library_movies (title,year,quality,path,size) VALUES ('Dune',2021,'1080p',?,5)",
                  (str(film),))
        c.execute("INSERT INTO library_files (path,quality,release) VALUES (?,?,?)",
                  (str(ep), "1080p", "Bluey.S01E02.1080p.WEB.x264-BAD"))
    return SimpleNamespace(m=mods, admin=admin, client=client, db=db, P=mods["problems"],
                           bob=client("bob", "bobpass12345"), sue=client("sue", "suepass12345"),
                           monkeypatch=monkeypatch, sid=sid, mid=mid, ep=ep, film=film, tmp=tmp_path)


def _report(c, env, kind="episode", category="video", note="", **kw):
    body = {"kind": kind, "title_id": env.sid if kind == "episode" else env.mid, "category": category, "note": note}
    if kind == "episode":
        body.update(season=1, episode=2)
    body.update(kw)
    return c.post("/api/problems", json=body)


def test_report_and_who_sees_what(env):
    r = _report(env.bob, env, note="  stutters   badly \n after 5 min ")
    assert r.status_code == 200 and r.json()["status"] == "reported"
    pid = r.json()["id"]
    assert _report(env.bob, env).json() == {"status": "already_reported", "id": pid}   # same thing twice
    assert _report(env.bob, env, category="audio").json()["status"] == "reported"      # a different complaint
    mine = env.bob.get("/api/problems").json()["problems"]
    assert len(mine) == 2 and "user" not in mine[0] and "fixes" not in mine[0] and "file" not in mine[0]
    assert env.sue.get("/api/problems").json()["problems"] == []                        # not other people's
    rows = {p["id"]: p for p in env.admin.get("/api/problems").json()["problems"]}
    a = rows[pid]
    assert (a["user"], a["label"], a["note"]) == ("bob", "Bluey S01E02", "stutters badly after 5 min")
    assert a["file"] == "Bluey - S01E02.mkv" and a["release"] == "Bluey.S01E02.1080p.WEB.x264-BAD"
    assert a["fixes"] == ["regrab"]                                                     # no subtitles key saved
    assert env.admin.get("/api/nav").json()["problems_badge"] == 2
    assert "problems_badge" not in env.bob.get("/api/nav").json()


def test_bad_reports_are_refused(env):
    assert _report(env.bob, env, category="nope").status_code == 400
    assert _report(env.bob, env, kind="album").status_code == 400
    assert _report(env.bob, env, title_id=999).status_code == 404
    assert _report(env.bob, env, episode=9).status_code == 400            # not in the library
    assert env.client().post("/api/problems", json={}).status_code in (401, 403)
    c = env.client("bob", "bobpass12345")
    del c.headers["X-CSRF-Token"]
    assert _report(c, env).status_code == 403
    long = _report(env.bob, env, note="x" * 900).json()["id"]
    assert len([p for p in env.bob.get("/api/problems").json()["problems"] if p["id"] == long][0]["note"]) == 300


def test_members_cannot_report_what_they_cannot_see(env):
    monkey = env.monkeypatch
    access = importlib.import_module("faucet.access")
    monkey.setattr(access, "visible_series_ids", lambda u: None if u.get("role") == "admin" else set())
    r = _report(env.bob, env)
    assert r.status_code == 404 and r.json()["detail"] == "Not found."    # same answer as a missing title


def test_open_reports_are_capped_per_member(env):
    env.monkeypatch.setattr(env.P, "MAX_OPEN_PER_USER", 2)
    assert _report(env.bob, env, category="video").status_code == 200
    assert _report(env.bob, env, category="audio").status_code == 200
    assert _report(env.bob, env, category="other").status_code == 429
    assert _report(env.sue, env, category="other").status_code == 200     # per member


def test_only_admins_close_and_fix(env):
    pid = _report(env.bob, env).json()["id"]
    for path in ("close", "reopen", "fix/regrab", "fix/subtitle"):
        assert env.bob.post(f"/api/problems/{pid}/{path}", json={}).status_code == 403
    assert env.sue.delete(f"/api/problems/{pid}").status_code == 404      # not hers
    told = []
    env.monkeypatch.setattr("faucet.webpush.notify_user", lambda uid, title, body="", **k: told.append((title, body)))
    env.monkeypatch.setattr("faucet.webpush.notify_async", lambda fn, *a, **k: fn(*a, **k))
    out = env.admin.post(f"/api/problems/{pid}/close", json={"status": "dismissed", "resolution": "Plays fine here"})
    assert out.json() == {"status": "dismissed"}
    assert told == [("Your report was looked at", "Bluey S01E02: Plays fine here")]
    row = env.bob.get("/api/problems").json()["problems"][0]
    assert (row["status"], row["resolution"]) == ("dismissed", "Plays fine here")
    assert env.bob.delete(f"/api/problems/{pid}").status_code == 404      # closed: only an admin removes it
    assert env.admin.post(f"/api/problems/{pid}/reopen").json() == {"status": "open"}
    assert env.bob.delete(f"/api/problems/{pid}").json() == {"deleted": True}   # withdraw your own open one
    pid = _report(env.bob, env).json()["id"]
    assert env.admin.post(f"/api/problems/{pid}/close", json={"status": "weird"}).status_code == 400


def test_regrab_parks_the_file_blocklists_it_and_wants_the_episode(env):
    hunted = []
    env.monkeypatch.setattr("faucet.scheduler.hunt_wanted", lambda **k: hunted.append(k) or {})
    pid = _report(env.bob, env).json()["id"]
    out = env.admin.post(f"/api/problems/{pid}/fix/regrab")
    assert out.status_code == 200 and out.json() == {"status": "fixed", "blocklisted": "Bluey.S01E02.1080p.WEB.x264-BAD"}
    assert not env.ep.exists()
    parked = env.tmp / "media" / "_superseded" / "tvshows" / "Bluey" / "Season 01" / "Bluey - S01E02.mkv"
    assert parked.read_bytes() == b"video"                                # moved, not deleted
    assert env.db.already_grabbed("Bluey.S01E02.1080p.WEB.x264-BAD")
    with env.db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM library_episodes").fetchone()[0] == 0
        w = c.execute("SELECT kind, season, episode, status, reason FROM wanted").fetchall()
    # wanted even though the show is "future only"
    assert [tuple(x) for x in w] == [("episode", 1, 2, "wanted", "missing")]
    row = env.admin.get("/api/problems").json()["problems"][0]
    assert (row["status"], row["resolution"], row["closed_by"]) == ("fixed", "Getting a different copy.", "admin")
    assert env.admin.post(f"/api/problems/{pid}/fix/regrab").status_code == 404   # already closed
    assert env.admin.get("/api/nav").json()["problems_badge"] == 0
    import time
    for _ in range(20):
        if hunted:
            break
        time.sleep(0.05)
    assert hunted == [{"series_filter": env.sid, "max_override": 1}]


def test_regrab_a_movie_takes_its_subtitle_along(env):
    pid = _report(env.sue, env, kind="movie", category="wrong").json()["id"]
    assert env.admin.post(f"/api/problems/{pid}/fix/regrab").json()["status"] == "fixed"
    gone = env.tmp / "media" / "_superseded" / "movies" / "Dune (2021)"
    assert sorted(p.name for p in gone.iterdir()) == ["Dune (2021).en.srt", "Dune (2021).mkv"]
    with env.db.connect() as c:
        assert c.execute("SELECT status, monitored FROM movies WHERE id=?", (env.mid,)).fetchone()[:] == ("wanted", 1)
        assert [tuple(x) for x in c.execute("SELECT kind, series_id, status FROM wanted")] == [("movie", env.mid, "wanted")]


def test_regrab_leaves_everything_alone_when_the_file_cannot_be_moved(env):
    pid = _report(env.bob, env).json()["id"]
    env.ep.unlink()
    r = env.admin.post(f"/api/problems/{pid}/fix/regrab")
    assert r.status_code == 502
    with env.db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM library_episodes").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM wanted").fetchone()[0] == 0
    assert env.admin.get("/api/problems").json()["problems"][0]["status"] == "open"


def test_a_different_subtitle_skips_the_one_already_there(env):
    S = env.m["subtitles"]
    S.save(on=False, api_key="k" * 20, langs=["en"])
    env.monkeypatch.setattr(S, "_token", lambda cfg: None)
    env.monkeypatch.setattr(S, "find_all", lambda *a, **k: [11, 22, 33])
    bodies = {11: b"old subtitle", 22: b"second choice", 33: b"third choice"}
    fetched = []
    env.monkeypatch.setattr(S, "download", lambda fid, cfg=None, token=None: fetched.append(fid) or bodies[fid])
    pid = _report(env.bob, env, kind="movie", category="subtitles").json()["id"]
    assert env.admin.get("/api/problems").json()["problems"][0]["fixes"] == ["regrab", "subtitle"]
    out = env.admin.post(f"/api/problems/{pid}/fix/subtitle").json()
    assert out == {"status": "fixed", "langs": ["en"]}
    srt = env.film.parent / "Dune (2021).en.srt"
    assert srt.read_text() == "second choice" and fetched == [11, 22]     # 11 was what's on disk
    assert env.film.exists()
    # again: the third; again: nothing left
    for want, code in (("third choice", 200), ("third choice", 404)):
        pid = _report(env.bob, env, kind="movie", category="subtitles").json()["id"]
        assert env.admin.post(f"/api/problems/{pid}/fix/subtitle").status_code == code
        assert srt.read_text() == want
    assert fetched == [11, 22, 33]                                        # nothing downloaded twice


def test_subtitle_fix_reports_quota_and_keeps_the_report_open(env):
    S = env.m["subtitles"]
    S.save(on=False, api_key="k" * 20, langs=["en"])
    env.monkeypatch.setattr(S, "_token", lambda cfg: None)

    def boom(*a, **k):
        raise S.QuotaReached("used up")
    env.monkeypatch.setattr(S, "find_all", boom)
    pid = _report(env.bob, env, kind="movie", category="subtitles").json()["id"]
    r = env.admin.post(f"/api/problems/{pid}/fix/subtitle")
    assert r.status_code == 429 and "used up" in r.json()["detail"]
    assert env.admin.get("/api/problems").json()["problems"][0]["status"] == "open"
    assert (env.film.parent / "Dune (2021).en.srt").read_text() == "old subtitle"
