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
