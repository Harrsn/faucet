"""Request limits, and requests becoming "available" once their title lands."""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "notify", "requests_flow", "auth", "auth_routes", "app")}
    mods["db"].init()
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
    return SimpleNamespace(m=mods, admin=admin, client=client, db=mods["db"], rf=mods["requests_flow"],
                           bob=client("bob", "bobpass12345"), sue=client("sue", "suepass12345"),
                           monkeypatch=monkeypatch)


def _ask(c, n, kind="movie"):
    return c.post("/api/requests", json={"media_type": kind, "tmdb_id": n, "title": f"Title {n}"})


# ── limits ──────────────────────────────────────────────────────────────────

def test_no_limit_by_default(env):
    for n in range(1, 8):
        assert _ask(env.bob, n).json()["status"] == "pending"
    assert env.bob.get("/api/requests").json()["quota"] == {
        "limit": 0, "days": 7, "used": 0, "left": None, "next": None}


def test_members_are_limited_per_window_and_admins_are_not(env):
    env.monkeypatch.setenv("REQUEST_LIMIT", "2")
    assert _ask(env.bob, 1).status_code == 200
    assert env.bob.get("/api/requests").json()["quota"]["left"] == 1
    assert _ask(env.bob, 1).json()["status"] == "already_requested"     # doesn't use one up
    assert _ask(env.bob, 2).status_code == 200
    r = _ask(env.bob, 3)
    assert r.status_code == 429 and "2 requests for this week" in r.json()["detail"]
    q = env.bob.get("/api/requests").json()["quota"]
    assert (q["limit"], q["used"], q["left"]) == (2, 2, 0) and q["next"] > datetime.now().isoformat()
    assert len(env.bob.get("/api/requests").json()["requests"]) == 2      # nothing was stored
    assert _ask(env.sue, 3).status_code == 200                           # per member
    for n in range(10, 15):                                              # admins aren't limited
        assert _ask(env.admin, n).status_code == 200


def test_declined_and_old_requests_do_not_count(env):
    env.monkeypatch.setenv("REQUEST_LIMIT", "2")
    _ask(env.bob, 1)
    _ask(env.bob, 2)
    assert _ask(env.bob, 3).status_code == 429
    rid = env.bob.get("/api/requests").json()["requests"][0]["id"]
    env.admin.post(f"/api/requests/{rid}/decline")
    assert _ask(env.bob, 3).status_code == 200
    assert _ask(env.bob, 4).status_code == 429
    with env.db.connect() as c:                                          # a week goes by
        c.execute("UPDATE requests SET ts=?", ((datetime.now() - timedelta(days=8)).isoformat(timespec="seconds"),))
    assert _ask(env.bob, 4).status_code == 200


def test_limit_settings_are_validated(env):
    from faucet import tunables
    assert tunables.validate("REQUEST_LIMIT", "5") == "5"
    for bad in (("REQUEST_LIMIT", "-1"), ("REQUEST_LIMIT_DAYS", "0")):
        with pytest.raises(ValueError):
            tunables.validate(*bad)


# ── fulfilment ──────────────────────────────────────────────────────────────

def _approved(env, user, kind):
    """An approved request linked to a monitored title (as approve does)."""
    uid = env.m["auth"].get_user_by_name(user)["id"]
    with env.db.connect() as c:
        if kind == "movie":
            tid = c.execute("INSERT INTO movies (tmdb_id,title,year,status) VALUES (?,?,?,'wanted')",
                            (500 + uid, "Dune", 2021)).lastrowid
            col = "movie_id"
        else:
            tid = c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (?,?,1)",
                            (600 + uid, "The Bear")).lastrowid
            col = "series_id"
        rid = c.execute(f"INSERT INTO requests (ts,user,user_id,media_type,tmdb_id,title,year,status,{col}) "
                        "VALUES (?,?,?,?,?,?,?,'approved',?)",
                        (datetime.now().isoformat(timespec="seconds"), user, uid,
                         "movie" if kind == "movie" else "tv", 500, "Dune" if kind == "movie" else "The Bear",
                         2021 if kind == "movie" else None, tid)).lastrowid
    return rid, tid


def _status(env, rid):
    with env.db.connect() as c:
        return c.execute("SELECT status FROM requests WHERE id=?", (rid,)).fetchone()["status"]


def test_a_movie_request_becomes_available_when_the_file_lands(env):
    rid, mid = _approved(env, "bob", "movie")
    assert env.rf.check_fulfilled() == [] and _status(env, rid) == "approved"
    assert env.bob.get("/api/nav").json()["requests_badge"] == 0
    with env.db.connect() as c:
        c.execute("UPDATE movies SET status='have' WHERE id=?", (mid,))
    assert [r["id"] for r in env.rf.check_fulfilled()] == [rid]
    assert _status(env, rid) == "fulfilled"
    assert env.rf.check_fulfilled() == []                                # once
    # the requester gets a badge until they look; nobody else does
    assert env.bob.get("/api/nav").json()["requests_badge"] == 1
    assert env.sue.get("/api/nav").json()["requests_badge"] == 0
    row = env.bob.get("/api/requests").json()["requests"][0]
    assert (row["status"], row["ready_seen"]) == ("fulfilled", 0) and row["fulfilled_ts"]
    assert env.sue.post("/api/requests/seen").json() == {"seen": 0}
    assert env.bob.post("/api/requests/seen").json() == {"seen": 1}
    assert env.bob.get("/api/nav").json()["requests_badge"] == 0


def test_a_show_is_available_once_nothing_aired_is_missing(env):
    rid, sid = _approved(env, "bob", "tv")
    with env.db.connect() as c:
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,reason,status) "
                  "VALUES ('episode',?,1,2,'missing','wanted')", (sid,))
    env.rf.check_fulfilled()
    assert _status(env, rid) == "approved"                               # nothing on disk yet
    with env.db.connect() as c:
        c.execute("INSERT INTO library_episodes (series_id,show_name,season,episode) VALUES (?,?,1,1)",
                  (sid, "The Bear"))
    env.rf.check_fulfilled()
    assert _status(env, rid) == "approved"                               # E02 still missing
    with env.db.connect() as c:
        c.execute("UPDATE wanted SET reason='upgrade' WHERE series_id=?", (sid,))
    env.rf.check_fulfilled()
    assert _status(env, rid) == "fulfilled"                              # upgrades don't hold it back


def test_admins_badge_counts_requests_waiting_for_a_decision(env):
    _ask(env.bob, 1)
    _ask(env.sue, 2)
    assert env.admin.get("/api/nav").json()["requests_badge"] == 2
    assert env.bob.get("/api/nav").json()["requests_badge"] == 0


def test_request_ready_notification_is_opt_in(env):
    sent = []
    env.monkeypatch.setattr("faucet.notify.notify", lambda urls, title, body, image=None: sent.append((title, body)))
    cfg = importlib.import_module("faucet.config")
    _rid, mid = _approved(env, "bob", "movie")
    with env.db.connect() as c:
        c.execute("UPDATE movies SET status='have' WHERE id=?", (mid,))
    env.monkeypatch.setattr(cfg.config, "notify_urls", ["https://example.com/hook"])
    env.monkeypatch.setattr(cfg.config, "notify_on", ["sorted"])
    env.rf.check_fulfilled()
    assert sent == []                                                    # event not ticked
    _rid2, mid2 = _approved(env, "sue", "movie")
    with env.db.connect() as c:
        c.execute("UPDATE movies SET status='have' WHERE id=?", (mid2,))
    env.monkeypatch.setattr(cfg.config, "notify_on", ["available"])
    env.rf.check_fulfilled()
    assert sent == [("Request ready", "Dune (2021) — asked for by sue")]
    assert "available" in env.admin.get("/api/settings/notifications").json()["events"]


# ── votes ───────────────────────────────────────────────────────────────────

def test_asking_for_something_already_requested_adds_a_vote(env):
    first = _ask(env.bob, 1).json()
    assert first["status"] == "pending"
    r = _ask(env.sue, 1).json()
    assert (r["status"], r["votes"], r["request_id"]) == ("voted", 1, first["request_id"])
    assert _ask(env.sue, 1).json()["status"] == "already_requested"     # one vote each
    assert _ask(env.bob, 1).json()["status"] == "already_requested"     # not for your own
    row = env.admin.get("/api/requests").json()["requests"][0]
    assert (row["votes"], row["voted"]) == (1, False)
    # the voter sees it beside their own requests
    mine = env.sue.get("/api/requests").json()["requests"]
    assert [(m["id"], m["voted"]) for m in mine] == [(first["request_id"], True)]
    assert env.sue.delete(f"/api/requests/{first['request_id']}/vote").json() == {"removed": True}
    assert env.sue.get("/api/requests").json()["requests"] == []


def test_votes_never_use_up_a_limit_and_the_most_wanted_comes_first(env):
    env.monkeypatch.setenv("REQUEST_LIMIT", "1")
    a = _ask(env.bob, 1).json()["request_id"]
    b = _ask(env.sue, 2).json()["request_id"]
    assert _ask(env.bob, 2).json()["status"] == "voted"                 # at his limit, still allowed
    assert env.bob.get("/api/requests").json()["quota"]["used"] == 1
    assert [r["id"] for r in env.admin.get("/api/requests").json()["requests"]] == [b, a]
    assert env.bob.post("/api/requests/999/vote").status_code == 404
    env.admin.post(f"/api/requests/{b}/decline")
    assert env.bob.post(f"/api/requests/{b}/vote").status_code == 404   # closed requests take no votes


def test_voters_are_told_when_it_lands(env):
    told = []
    env.monkeypatch.setattr("faucet.webpush.notify_user", lambda uid, title, *a, **k: told.append((uid, title)))
    rid, mid = _approved(env, "bob", "movie")
    sue = env.m["auth"].get_user_by_name("sue")["id"]
    bob = env.m["auth"].get_user_by_name("bob")["id"]
    assert env.sue.post(f"/api/requests/{rid}/vote").json()["status"] == "voted"
    with env.db.connect() as c:
        c.execute("UPDATE movies SET status='have' WHERE id=?", (mid,))
    env.rf.check_fulfilled()
    assert sorted(told) == sorted([(bob, "Ready to watch"), (sue, "Ready to watch")])


# ── a member's own limit ────────────────────────────────────────────────────

def test_a_members_own_limit_beats_the_general_one(env):
    env.monkeypatch.setenv("REQUEST_LIMIT", "1")
    bob = env.m["auth"].get_user_by_name("bob")["id"]
    sue = env.m["auth"].get_user_by_name("sue")["id"]
    assert env.admin.post(f"/api/admin/users/{bob}/request-limit", json={"limit": 3}).status_code == 200
    assert env.admin.post(f"/api/admin/users/{sue}/request-limit", json={"limit": -1}).status_code == 200
    bob_c, sue_c = env.client("bob", "bobpass12345"), env.client("sue", "suepass12345")
    assert [_ask(bob_c, n).status_code for n in (1, 2, 3, 4)] == [200, 200, 200, 429]
    assert all(_ask(sue_c, n).status_code == 200 for n in range(10, 16))
    assert sue_c.get("/api/requests").json()["quota"]["limit"] == 0
    # zero switches requesting off for them; null goes back to the general limit
    env.admin.post(f"/api/admin/users/{sue}/request-limit", json={"limit": 0})
    sue_c = env.client("sue", "suepass12345")
    r = _ask(sue_c, 50)
    assert r.status_code == 429 and "turned off" in r.json()["detail"]
    assert sue_c.get("/api/requests").json()["quota"]["blocked"] is True
    assert _ask(sue_c, 1).json()["status"] == "voted"                    # can still +1
    env.admin.post(f"/api/admin/users/{sue}/request-limit", json={"limit": None})
    assert "blocked" not in env.client("sue", "suepass12345").get("/api/requests").json()["quota"]
    for bad in (-2, 501):
        assert env.admin.post(f"/api/admin/users/{bob}/request-limit", json={"limit": bad}).status_code == 400
    assert env.bob.post(f"/api/admin/users/{bob}/request-limit", json={"limit": 9}).status_code == 403


# ── season-level requests ───────────────────────────────────────────────────

def _fake_series(env, monkeypatch=None):
    """add_series without TMDb: creates the row and four seasons of two episodes."""
    S = importlib.import_module("faucet.series")

    def add_series(tmdb_id, title, year=None, poster=None, profile_id=None):
        with env.db.connect() as c:
            row = c.execute("SELECT id FROM series WHERE tmdb_id=?", (tmdb_id,)).fetchone()
            if row:
                return row["id"]
            sid = c.execute("INSERT INTO series (tmdb_id,title,monitored,added_ts) VALUES (?,?,1,'2020-01-01T00:00:00')",
                            (tmdb_id, title)).lastrowid
            for s in range(1, 5):
                for e in (1, 2):
                    c.execute("INSERT INTO series_episodes (series_id,season,episode,title,air_date) "
                              "VALUES (?,?,?,?,'2021-01-01')", (sid, s, e, f"S{s}E{e}"))
        return sid
    env.monkeypatch.setattr(S, "add_series", add_series)
    return S


def _wanted_seasons(env, sid):
    with env.db.connect() as c:
        return sorted({r["season"] for r in c.execute("SELECT season FROM wanted WHERE series_id=?", (sid,))})


def _ask_tv(c, n, seasons=None):
    return c.post("/api/requests", json={"media_type": "tv", "tmdb_id": n, "title": f"Show {n}", "seasons": seasons})


def test_a_season_request_monitors_only_those_seasons(env):
    S = _fake_series(env)
    r = _ask_tv(env.bob, 7, [2, 3, 3, 0]).json()
    row = env.admin.get("/api/requests").json()["requests"][0]
    assert row["seasons"] == [2, 3]                                       # cleaned
    out = env.admin.post(f"/api/requests/{r['request_id']}/approve").json()
    sid = out["series_id"]
    assert S.seasons_only(S.get_series(sid)) == {2, 3}
    assert _wanted_seasons(env, sid) == [2, 3]                            # seasons 1 and 4 aren't hunted
    # season 2 lands, season 3 still missing: not ready; then season 3 too
    with env.db.connect() as c:
        for e in (1, 2):
            c.execute("INSERT INTO library_episodes (series_id,show_name,season,episode) VALUES (?,?,2,?)", (sid, "Show 7", e))
    S.reconcile(sid)
    assert env.rf.check_fulfilled() == []
    with env.db.connect() as c:
        for e in (1, 2):
            c.execute("INSERT INTO library_episodes (series_id,show_name,season,episode) VALUES (?,?,3,?)", (sid, "Show 7", e))
    S.reconcile(sid)
    assert [x["id"] for x in env.rf.check_fulfilled()] == [r["request_id"]]


def test_asking_for_more_seasons_of_a_limited_show_is_a_new_request(env):
    S = _fake_series(env)
    first = _ask_tv(env.bob, 7, [1]).json()["request_id"]
    sid = env.admin.post(f"/api/requests/{first}/approve").json()["series_id"]
    assert _ask_tv(env.sue, 7, [1]).json()["status"] == "already_available"   # already being fetched
    more = _ask_tv(env.sue, 7, [1, 4]).json()
    assert more["status"] == "pending" and more["request_id"] != first
    env.admin.post(f"/api/requests/{more['request_id']}/approve")
    assert S.seasons_only(S.get_series(sid)) == {1, 4}                    # widened, never narrowed
    whole = _ask_tv(env.sue, 7).json()                                    # all of it: also a real request
    assert whole["status"] == "pending"
    env.admin.post(f"/api/requests/{whole['request_id']}/approve")
    assert S.seasons_only(S.get_series(sid)) is None
    assert _wanted_seasons(env, sid) == [1, 2, 3, 4]
    assert _ask_tv(env.sue, 7, [2]).json()["status"] == "already_available"


def test_a_whole_show_is_never_narrowed_by_a_season_request(env):
    S = _fake_series(env)
    sid = S.add_series(8, "Show 8")
    S.reconcile(sid)
    assert _wanted_seasons(env, sid) == [1, 2, 3, 4]
    assert _ask_tv(env.bob, 8, [2]).json()["status"] == "already_available"
    assert S.seasons_only(S.get_series(sid)) is None
    # an admin can limit it, and open it up again
    assert env.admin.post(f"/api/series/{sid}/seasons", json={"seasons": [4]}).json() == {"seasons_only": [4]}
    assert _wanted_seasons(env, sid) == [4]
    assert env.admin.post(f"/api/series/{sid}/seasons", json={"seasons": None}).json() == {"seasons_only": None}
    assert _wanted_seasons(env, sid) == [1, 2, 3, 4]
    assert env.bob.post(f"/api/series/{sid}/seasons", json={"seasons": [1]}).status_code == 403
    assert env.admin.post("/api/series/999/seasons", json={"seasons": [1]}).status_code == 404


def test_movie_requests_ignore_seasons(env):
    env.bob.post("/api/requests", json={"media_type": "movie", "tmdb_id": 3, "title": "M", "seasons": [1]})
    assert env.admin.get("/api/requests").json()["requests"][0]["seasons"] is None
