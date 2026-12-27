"""Subtitles from OpenSubtitles: what is asked for, what is saved, and restraint."""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest


class Resp:
    def __init__(self, status=200, data=None, body=b""):
        self.status_code, self._data = status, data
        self.raw = SimpleNamespace(read=lambda n, decode_content=True: body[:n])

    def json(self):
        if self._data is None:
            raise ValueError
        return self._data


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"
    (root / "movies").mkdir(parents=True)
    (root / "tvshows" / "The Bear" / "Season 01").mkdir(parents=True)
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "movies", "subtitles", "auth", "auth_routes", "app")}
    mods["db"].init()
    S = mods["subtitles"]
    net = SimpleNamespace(calls=[], results={}, remaining=5, quota=False, link="https://www.opensubtitles.com/download/abc/x.srt",
                          srt=b"1\n00:00:01,000 --> 00:00:02,000\nYes, chef.\n")

    def request(method, url, headers=None, timeout=None, params=None, json=None):
        net.calls.append(SimpleNamespace(method=method, path=url.removeprefix(S.API), headers=headers,
                                         params=params, json=json))
        assert url.startswith(S.API)
        if url.endswith("/login"):
            return Resp(200, {"token": "tok-1"}) if json["password"] == "right" else Resp(401, {})
        if url.endswith("/subtitles"):
            key = (params.get("tmdb_id") or params.get("parent_tmdb_id"), params.get("season_number"),
                   params.get("episode_number"), params["languages"])
            data = net.results.get(key, [])
            return Resp(200, {"total_count": len(data), "data": data})
        if url.endswith("/download"):
            if net.quota:
                return Resp(406, {"reset_time_utc": (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")})
            net.remaining -= 1
            return Resp(200, {"link": net.link, "remaining": net.remaining,
                              "reset_time_utc": (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return Resp(404, {})

    def get(url, timeout=None, stream=False, allow_redirects=True, headers=None):
        net.calls.append(SimpleNamespace(method="GET-FILE", path=url, headers=headers, params=None, json=None))
        return Resp(200, body=net.srt)
    monkeypatch.setattr(S.requests, "request", request)
    monkeypatch.setattr(S.requests, "get", get)
    from fastapi.testclient import TestClient
    c = TestClient(mods["app"].app)
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
    return SimpleNamespace(m=mods, db=mods["db"], S=S, net=net, root=root, admin=c, monkeypatch=monkeypatch)


def hit(file_id, downloads=10, hi=False, ai=False):
    return {"attributes": {"download_count": downloads, "hearing_impaired": hi, "ai_translated": ai,
                           "files": [{"file_id": file_id}]}}


def movie(env, tmdb, title, year, mtime=100.0):
    p = env.root / "movies" / f"{title} ({year}).mkv"
    p.write_bytes(b"x")
    with env.db.connect() as c:
        c.execute("INSERT INTO movies (tmdb_id,title,year,status) VALUES (?,?,?,'have')", (tmdb, title, year))
        c.execute("INSERT INTO library_movies (title,year,path,size,mtime) VALUES (?,?,?,1,?)",
                  (title, year, str(p), mtime))
    return p


def episode(env, tmdb, s, e, mtime=100.0):
    p = env.root / "tvshows" / "The Bear" / "Season 01" / f"The Bear - S{s:02d}E{e:02d}.mkv"
    p.write_bytes(b"x")
    with env.db.connect() as c:
        row = c.execute("SELECT id FROM series WHERE tmdb_id=?", (tmdb,)).fetchone()
        sid = row["id"] if row else c.execute("INSERT INTO series (tmdb_id,title) VALUES (?, 'The Bear')", (tmdb,)).lastrowid
        c.execute("INSERT INTO library_episodes (series_id,show_name,season,episode,path,size,mtime) "
                  "VALUES (?,?,?,?,?,1,?)", (sid, "The Bear", s, e, str(p), mtime))
    return p


def on(env, **kw):
    env.S.save(on=True, api_key="key-123", **kw)


# ── settings ────────────────────────────────────────────────────────────────

def test_settings_never_give_secrets_back(env):
    r = env.admin.put("/api/subtitles", json={"on": True, "api_key": "key-123", "username": "harry",
                                              "password": "right", "langs": ["EN", "es", "en"]})
    assert r.status_code == 200
    d = r.json()
    assert (d["on"], d["key_set"], d["password_set"], d["username"], d["langs"]) == (True, True, True, "harry", ["en", "es"])
    assert "key-123" not in r.text and "right" not in r.text
    # blank secrets keep what's stored; a different username drops the old password
    env.admin.put("/api/subtitles", json={"api_key": None, "password": None, "username": "harry"})
    assert env.S.config()["api_key"] == "key-123" and env.S.config()["password"] == "right"
    env.admin.put("/api/subtitles", json={"username": "someone-else"})
    assert env.S.config()["password"] == ""
    for bad in (["english!"], [], ["en", "es", "fr", "de", "it", "pt"]):
        assert env.admin.put("/api/subtitles", json={"langs": bad}).status_code == 400


def test_it_does_nothing_until_switched_on_with_a_key(env):
    movie(env, 603, "The Matrix", 1999)
    env.net.results[(603, None, None, "en")] = [hit(1)]
    assert env.S.run()["fetched"] == [] and env.net.calls == []
    env.S.save(on=True)                                                  # on, but no key
    assert env.S.run()["fetched"] == [] and env.net.calls == []


# ── fetching ────────────────────────────────────────────────────────────────

def test_a_movie_and_an_episode_get_subtitles_beside_them(env):
    on(env)
    m = movie(env, 603, "The Matrix", 1999, mtime=50)
    e = episode(env, 136315, 1, 2, mtime=90)
    env.net.results[(603, None, None, "en")] = [hit(11)]
    env.net.results[(136315, 1, 2, "en")] = [hit(22)]
    out = env.S.run()
    assert out["fetched"] == ["The Bear S01E02 (en)", "The Matrix (en)"] and out["error"] is None   # newest first
    assert (m.parent / "The Matrix (1999).en.srt").read_bytes() == env.net.srt
    assert (e.parent / "The Bear - S01E02.en.srt").exists()
    assert not list(env.root.rglob("*.part"))
    searches = [c for c in env.net.calls if c.path == "/subtitles"]
    assert list(searches[0].params) == sorted(searches[0].params)          # alphabetical, as the API asks
    assert searches[0].params == {"episode_number": 2, "languages": "en", "order_by": "download_count",
                                  "parent_tmdb_id": 136315, "season_number": 1}
    assert searches[1].params == {"languages": "en", "order_by": "download_count", "tmdb_id": 603}
    h = searches[0].headers
    assert h["Api-Key"] == "key-123" and h["User-Agent"].startswith("Faucet v") and "Authorization" not in h
    assert [c.json for c in env.net.calls if c.path == "/download"] == [
        {"file_id": 22, "sub_format": "srt"}, {"file_id": 11, "sub_format": "srt"}]
    # nothing is asked twice
    n = len(env.net.calls)
    assert env.S.run()["fetched"] == [] and len(env.net.calls) == n


def test_the_best_result_is_human_then_not_hearing_impaired_then_popular(env):
    assert env.S._best([hit(1, 999, ai=True), hit(2, 500, hi=True), hit(3, 5), hit(4, 50)]) == 4
    assert env.S._best([hit(1, 999, ai=True), hit(2, 5, hi=True)]) == 2
    assert env.S._best([{"attributes": {"files": []}}]) is None and env.S._best([]) is None


def test_a_file_that_already_has_a_subtitle_is_never_asked_about(env):
    on(env, langs=["en", "es"])
    m = movie(env, 603, "The Matrix", 1999)
    (m.parent / "The Matrix (1999).English.srt").write_text("x")          # release-style name counts
    (m.parent / "The Matrix (1999).es.forced.srt").write_text("x")
    (m.parent / "The Matrix (1999) Extras.en.srt").write_text("x")        # another video's subtitle doesn't
    assert env.S.has_sidecar(m, "en") and env.S.has_sidecar(m, "es") and not env.S.has_sidecar(m, "fr")
    assert env.S.run()["fetched"] == [] and env.net.calls == []


def test_an_account_is_logged_in_once_and_its_token_used(env):
    on(env, username="harry", password="right")
    movie(env, 603, "The Matrix", 1999)
    movie(env, 604, "Reloaded", 2003, mtime=10)
    env.net.results[(603, None, None, "en")] = [hit(11)]
    env.S.run()
    env.S.run()
    assert sum(c.path == "/login" for c in env.net.calls) == 1
    assert all(c.headers["Authorization"] == "Bearer tok-1" for c in env.net.calls if c.path in ("/subtitles", "/download"))
    assert env.admin.post("/api/subtitles/test").json()["ok"] is True
    env.S.save(password="wrong")
    r = env.admin.post("/api/subtitles/test").json()
    assert r["ok"] is False and "refused" in r["msg"]


def test_a_few_per_pass_and_nothing_available_is_retried_sparingly(env):
    on(env)
    env.net.remaining = 100
    for n in range(6):
        movie(env, 700 + n, f"Movie {n}", 2000 + n, mtime=100 - n)
        if n != 0:
            env.net.results[(700 + n, None, None, "en")] = [hit(n)]
    out = env.S.run()
    assert len(out["fetched"]) == 3 and out["none"] == 1                   # Movie 0 has nothing
    assert len(env.S.run()["fetched"]) == 2                                # the rest; Movie 0 not re-asked
    asked = [c.params["tmdb_id"] for c in env.net.calls if c.path == "/subtitles"]
    assert asked.count(700) == 1
    with env.db.connect() as c:                                            # a week later it is, up to 3 times
        c.execute("UPDATE subtitle_tries SET last_ts='2020-01-01T00:00:00' WHERE status='none'")
    env.S.run()
    env.S.run()
    with env.db.connect() as c:
        c.execute("UPDATE subtitle_tries SET last_ts='2020-01-01T00:00:00' WHERE status='none'")
    env.S.run()
    env.S.run()
    asked = [c.params["tmdb_id"] for c in env.net.calls if c.path == "/subtitles"]
    assert asked.count(700) == 3


def test_when_the_quota_is_spent_it_waits_for_the_reset(env):
    on(env)
    for n in range(3):
        movie(env, 800 + n, f"Movie {n}", 2000 + n, mtime=100 - n)
        env.net.results[(800 + n, None, None, "en")] = [hit(n + 1)]
    env.net.quota = True
    out = env.S.run()
    assert out["fetched"] == [] and "used up" in out["error"]
    st = env.admin.get("/api/subtitles").json()
    assert st["quota_until"] and st["quota_until"] > datetime.now().isoformat()
    n = len(env.net.calls)
    env.net.quota = False
    assert env.S.run()["fetched"] == [] and len(env.net.calls) == n         # still waiting: no calls at all
    env.db.set_setting("_subtitles_quota_until", "2020-01-01T00:00:00")
    assert len(env.S.run()["fetched"]) == 3
    assert not list(env.root.rglob("*.part"))


def test_only_opensubtitles_own_download_links_are_followed(env):
    on(env)
    m = movie(env, 603, "The Matrix", 1999)
    env.net.results[(603, None, None, "en")] = [hit(11)]
    for link in ("http://www.opensubtitles.com/x.srt", "https://10.0.0.17/x.srt",
                 "https://opensubtitles.com.evil.io/x.srt", ""):
        env.net.link = link
        with env.db.connect() as c:
            env.S.ensure_schema(c)
            c.execute("DELETE FROM subtitle_tries")
        out = env.S.run()
        assert out["fetched"] == [] and "isn't its own" in out["error"]
    assert not any(c.method == "GET-FILE" for c in env.net.calls)
    assert not (m.parent / "The Matrix (1999).en.srt").exists()
    env.net.link, env.net.srt = "https://dl.opensubtitles.org/x.srt", b"   "
    assert "empty" in env.S.run()["error"]


def test_fetch_now_works_while_switched_off_and_is_admin_only(env):
    env.S.save(on=False, api_key="key-123")
    movie(env, 603, "The Matrix", 1999)
    env.net.results[(603, None, None, "en")] = [hit(11)]
    r = env.admin.post("/api/subtitles/run").json()
    assert r["fetched"] == ["The Matrix (en)"] and r["on"] is False and r["last"]["fetched"] == ["The Matrix (en)"]
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    from fastapi.testclient import TestClient
    bob = TestClient(env.m["app"].app)
    bob.post("/api/auth/login", json={"username": "bob", "password": "bobpass12345"})
    bob.headers.update({"X-CSRF-Token": bob.cookies.get("faucet_csrf")})
    for call in (bob.get("/api/subtitles"), bob.put("/api/subtitles", json={"on": True}),
                 bob.post("/api/subtitles/run"), bob.post("/api/subtitles/test")):
        assert call.status_code == 403
