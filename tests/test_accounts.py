"""Sign-ups and invite links, "where you're signed in", and the security log."""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "media"
    for d in ("tvshows", "movies", "Mamaw/Shows", "Mamaw/Movies"):
        (root / d).mkdir(parents=True)
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "libraries", "access", "audit", "invites",
                      "auth", "auth_routes", "app")}
    mods["db"].init()
    LB = mods["libraries"]
    ms, _ = LB.add("Mamaw's Shows", "tv", str(root / "Mamaw" / "Shows"))
    mm, _ = LB.add("Mamaw's Movies", "movie", str(root / "Mamaw" / "Movies"))
    from fastapi.testclient import TestClient

    def client(user=None, pw=None, ua=None):
        c = TestClient(mods["app"].app, follow_redirects=False)
        if ua:
            c.headers["User-Agent"] = ua
        if user:
            r = c.post("/api/auth/login", json={"username": user, "password": pw})
            assert r.status_code == 200, r.text
            c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
        return c

    client().post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin = client("admin", "adminpass123")
    return SimpleNamespace(m=mods, admin=admin, client=client, ms=ms, mm=mm, db=mods["db"],
                           monkeypatch=monkeypatch)


def _invite(env, **body):
    r = env.admin.post("/api/admin/invites", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _actions(env, q=""):
    return [e["action"] for e in env.admin.get(f"/api/admin/audit?q={q}").json()["events"]]


# ── sign-ups ────────────────────────────────────────────────────────────────

def test_open_sign_up_can_be_closed(env):
    anon = env.client()
    assert anon.get("/api/auth/me").json()["registration_open"] is True
    assert anon.post("/api/auth/register", json={"username": "walkin", "password": "walkinpass12"}
                     ).json()["pending"] is True
    r = env.admin.put("/api/admin/registration", json={"open": False})
    assert r.json() == {"registration_open": False}
    assert anon.get("/api/auth/me").json()["registration_open"] is False
    r = anon.post("/api/auth/register", json={"username": "stranger", "password": "strangerpass1"})
    assert r.status_code == 403 and "invite" in r.json()["detail"]
    assert not env.m["auth"].get_user_by_name("stranger")
    # members can't flip it
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    bob = env.client("bob", "bobpass12345")
    assert bob.put("/api/admin/registration", json={"open": True}).status_code == 403
    assert bob.get("/api/admin/invites").status_code == 403


def test_the_first_account_is_always_allowed(env, tmp_path, monkeypatch):
    env.m["invites"].set_registration_open(False)
    with env.db.connect() as c:
        c.execute("DELETE FROM users")
    r = env.client().post("/api/auth/register", json={"username": "boss", "password": "bosspass1234"})
    assert r.status_code == 200 and r.json()["admin_created"] is True


# ── invites ─────────────────────────────────────────────────────────────────

def test_an_invite_creates_an_active_limited_member(env):
    env.m["invites"].set_registration_open(False)
    inv = _invite(env, note="Mamaw", libraries=[env.ms, env.mm], request_tv_library=env.ms,
                  autoapprove=True)
    assert inv["path"] == f"/register?invite={inv['token']}"
    listed = env.admin.get("/api/admin/invites").json()["invites"][0]
    assert listed["state"] == "active" and listed["note"] == "Mamaw" and "token" not in listed
    with env.db.connect() as c:                               # only a hash is stored
        assert inv["token"] not in str([tuple(r) for r in c.execute("SELECT * FROM invites")])

    anon = env.client()
    assert anon.post("/api/auth/invite/check", json={"token": inv["token"]}).json() == {"valid": True}
    r = anon.post("/api/auth/register", json={"username": "mamaw", "password": "mamawpass1234",
                                              "invite": inv["token"]})
    assert r.status_code == 200 and r.json()["invited"] is True
    u = env.m["auth"].get_user_by_name("mamaw")
    assert (u["role"], u["status"], u["can_autoapprove"]) == ("user", "active", 1)
    assert env.m["access"].allowed(u) == {env.ms, env.mm} and u["request_tv_library"] == env.ms
    mamaw = env.client("mamaw", "mamawpass1234")              # no approval step
    assert [s["name"] for s in mamaw.get("/api/nav").json()["sections"]] == ["Mamaw's Shows", "Mamaw's Movies"]

    # used up: a second person can't reuse the link
    assert anon.post("/api/auth/invite/check", json={"token": inv["token"]}).json() == {"valid": False}
    r = anon.post("/api/auth/register", json={"username": "cousin", "password": "cousinpass123",
                                              "invite": inv["token"]})
    assert r.status_code == 400 and not env.m["auth"].get_user_by_name("cousin")
    assert env.admin.get("/api/admin/invites").json()["invites"][0]["state"] == "used"
    assert "invite.created" in _actions(env) and "invite.used" in _actions(env)


def test_a_failed_sign_up_gives_the_invite_back(env):
    inv = _invite(env)
    anon = env.client()
    r = anon.post("/api/auth/register", json={"username": "admin", "password": "whatever12345",
                                              "invite": inv["token"]})
    assert r.status_code == 400 and "taken" in r.json()["detail"]
    r = anon.post("/api/auth/register", json={"username": "second", "password": "short",
                                              "invite": inv["token"]})
    assert r.status_code == 400
    assert env.admin.get("/api/admin/invites").json()["invites"][0]["uses"] == 0
    assert anon.post("/api/auth/register", json={"username": "second", "password": "secondpass123",
                                                 "invite": inv["token"]}).status_code == 200


def test_revoked_expired_and_bogus_invites_are_refused(env):
    anon = env.client()
    a, b = _invite(env, note="a"), _invite(env, note="b")
    assert env.admin.delete(f"/api/admin/invites/{a['id']}").status_code == 200
    with env.db.connect() as c:
        c.execute("UPDATE invites SET expires_ts=? WHERE id=?",
                  ((datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds"), b["id"]))
    for n, token in enumerate((a["token"], b["token"], "not-a-token", "")):
        importlib.import_module("faucet.netutil").reset_state()   # sign-up throttle
        r = anon.post("/api/auth/register", json={"username": f"u{n}", "password": "password12345",
                                                  "invite": token})
        # an empty invite is a plain sign-up request (pending), never an active account
        assert (r.status_code == 400) if token else r.json().get("pending") is True
    states = {i["note"]: i["state"] for i in env.admin.get("/api/admin/invites").json()["invites"]}
    assert states == {"a": "revoked", "b": "expired"}
    assert env.admin.delete("/api/admin/invites/999").status_code == 404


def test_invite_validation(env):
    for body in ({"days": 0}, {"days": 400}, {"max_uses": 0}, {"max_uses": 500},
                 {"libraries": [999]}, {"libraries": [env.ms], "request_movie_library": env.mm},
                 {"request_tv_library": env.mm}):
        assert env.admin.post("/api/admin/invites", json=body).status_code == 400, body


def test_a_multi_use_invite_counts_down(env):
    inv = _invite(env, max_uses=2)
    anon = env.client()
    for name in ("one", "two"):
        assert anon.post("/api/auth/register", json={"username": name, "password": "password12345",
                                                     "invite": inv["token"]}).status_code == 200
    assert anon.post("/api/auth/register", json={"username": "three", "password": "password12345",
                                                 "invite": inv["token"]}).status_code == 400


def test_an_invite_whose_libraries_are_gone_does_not_open_everything(env):
    inv = _invite(env, libraries=[env.ms])
    with env.db.connect() as c:
        c.execute("DELETE FROM libraries WHERE id=?", (env.ms,))
    r = env.client().post("/api/auth/register", json={"username": "late", "password": "password12345",
                                                      "invite": inv["token"]})
    assert r.status_code == 200
    assert env.m["auth"].get_user_by_name("late")["status"] == "disabled"


# ── sessions ────────────────────────────────────────────────────────────────

def test_sessions_are_listed_and_can_be_ended(env):
    phone = env.client("admin", "adminpass123", ua="Mozilla/5.0 (iPhone) Safari/605")
    laptop = env.client("admin", "adminpass123", ua="Mozilla/5.0 (Windows NT 10.0) Chrome/130")
    ss = laptop.get("/api/me/sessions").json()["sessions"]
    assert len(ss) == 3 and ss[0]["current"] and "Windows" in ss[0]["user_agent"]
    assert sum(s["current"] for s in ss) == 1
    raw = str(ss)
    with env.db.connect() as c:                               # the real tokens never leave
        assert all(r["id"] not in raw for r in c.execute("SELECT id FROM sessions"))
    target = next(s for s in ss if "iPhone" in s["user_agent"])
    assert laptop.delete(f"/api/me/sessions/{target['id']}").status_code == 200
    assert phone.get("/api/series").status_code == 401
    assert laptop.delete(f"/api/me/sessions/{target['id']}").status_code == 404
    r = laptop.post("/api/me/sessions/revoke-others")
    assert r.json()["revoked"] == 1
    assert env.admin.get("/api/series").status_code == 401     # the fixture's own session
    assert laptop.get("/api/series").status_code == 200
    assert [s["current"] for s in laptop.get("/api/me/sessions").json()["sessions"]] == [True]


def test_a_user_cannot_end_someone_elses_session(env):
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    bob = env.client("bob", "bobpass12345")
    admin_sid = env.admin.get("/api/me/sessions").json()["sessions"][0]["id"]
    assert bob.delete(f"/api/me/sessions/{admin_sid}").status_code == 404
    assert env.admin.get("/api/series").status_code == 200
    assert bob.post("/api/admin/users/1/sessions/revoke").status_code == 403
    # an admin can sign a member out everywhere
    uid = env.m["auth"].get_user_by_name("bob")["id"]
    assert env.admin.post(f"/api/admin/users/{uid}/sessions/revoke").json()["revoked"] == 1
    assert bob.get("/api/series").status_code == 401
    assert env.admin.post("/api/admin/users/999/sessions/revoke").status_code == 404


def test_last_seen_is_written_at_most_every_few_minutes(env):
    auth = env.m["auth"]
    cookie = env.admin.cookies.get("faucet_session")

    def seen():
        with env.db.connect() as c:
            return c.execute("SELECT last_seen FROM sessions").fetchone()["last_seen"]
    env.admin.get("/api/nav")
    first = seen()
    assert first
    with env.db.connect() as c:
        c.execute("UPDATE sessions SET last_seen='2020-01-01T00:00:00'")
    assert auth.session_user(cookie) and seen() != "2020-01-01T00:00:00"
    stamp = (datetime.now() - timedelta(seconds=30)).isoformat(timespec="seconds")
    with env.db.connect() as c:
        c.execute("UPDATE sessions SET last_seen=?", (stamp,))
    assert auth.session_user(cookie) and seen() == stamp         # recent enough: no write


# ── security log ────────────────────────────────────────────────────────────

def test_the_security_log_records_sign_ins_and_admin_actions(env):
    anon = env.client()
    anon.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    anon.post("/api/auth/login", json={"username": "ghost", "password": "wrong-password"})
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    uid = env.m["auth"].get_user_by_name("bob")["id"]
    env.admin.post(f"/api/admin/users/{uid}/role?role=admin")
    env.admin.post(f"/api/admin/users/{uid}/status?status=disabled")
    env.admin.post(f"/api/admin/users/{uid}/reset")
    env.admin.delete(f"/api/admin/users/{uid}")
    events = env.admin.get("/api/admin/audit").json()["events"]
    acts = [e["action"] for e in events]
    for a in ("auth.login", "auth.login_failed", "user.created", "user.role", "user.status",
              "user.reset_link", "user.deleted"):
        assert a in acts, a
    failed = [e for e in events if e["action"] == "auth.login_failed"]
    assert [e["target"] for e in failed] == ["admin"]          # made-up usernames aren't logged
    deleted = next(e for e in events if e["action"] == "user.deleted")
    assert (deleted["actor"], deleted["target"]) == ("admin", "bob")
    for secret in ("wrong-password", "bobpass12345", "adminpass123"):   # what was typed is never kept
        assert secret not in str(events)
    # filter
    assert set(_actions(env, "bob")) >= {"user.created", "user.deleted"}
    assert "auth.login" not in _actions(env, "user.")
    assert _actions(env, "100%_nothing") == []


def test_the_security_log_is_admin_only_and_members_see_their_own(env):
    env.admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                             "role": "user", "status": "active"})
    env.client().post("/api/auth/login", json={"username": "bob", "password": "nope-nope-nope"})
    bob = env.client("bob", "bobpass12345")
    assert bob.get("/api/admin/audit").status_code == 403
    mine = bob.get("/api/me/sessions").json()["activity"]
    assert [e["action"] for e in mine] == ["auth.login", "auth.login_failed"]
    assert set(mine[0]) == {"ts", "action", "detail", "ip"}
    # nothing about anyone else, and nothing an admin did to other accounts
    assert all(e["action"].startswith(("auth.", "mfa.", "passkey.", "session.")) for e in mine)


def test_the_security_log_is_pruned(env, monkeypatch):
    audit = env.m["audit"]
    old = (datetime.now() - timedelta(days=400)).isoformat(timespec="seconds")
    with env.db.connect() as c:
        audit.ensure_schema(c)
        c.execute("DELETE FROM audit_log")
        c.executemany("INSERT INTO audit_log (ts, action) VALUES (?, 'x.old')", [(old,)] * 5)
    for _ in range(130):
        audit.record("x.new")
    monkeypatch.setenv("AUDIT_MAX_ROWS", "100")
    assert audit.prune() == 35
    acts = [e["action"] for e in audit.recent(1000)]
    assert acts == ["x.new"] * 100


def test_admin_create_rejects_unknown_roles(env):
    for body in ({"role": "superadmin"}, {"status": "banned"}):
        r = env.admin.post("/api/admin/users", json={"username": "zed", "password": "zedpass123456",
                                                     "role": "user", "status": "active", **body})
        assert r.status_code == 400
    assert not env.m["auth"].get_user_by_name("zed")
