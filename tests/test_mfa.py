"""Two-factor sign-in: RFC 6238 codes, the two-step login, recovery codes,
replay protection, and admins being made to set it up."""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest


def test_rfc6238_vector():
    from faucet import mfa
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"          # "12345678901234567890"
    assert mfa.code_at(secret, 59) == "287082"            # RFC 6238 SHA1 at T=59 (last 6 digits)
    assert mfa.code_at(secret, 1111111109) == "081804"
    assert mfa._match(secret, "287082", -1, now=59 + 30) == 1          # one step of drift ok
    assert mfa._match(secret, "287082", -1, now=59 + 90) is None       # three steps: no
    assert mfa._match(secret, "287082", 1, now=59) is None             # already used: no replay


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "mfa", "auth", "auth_routes", "app")}
    mods["db"].init()
    from fastapi.testclient import TestClient

    def client():
        c = TestClient(mods["app"].app, follow_redirects=False)
        c.headers["X-Faucet-Auth"] = "2"        # what the sign-in page sends
        return c

    def csrf(c):
        c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
        return c
    return SimpleNamespace(m=mods, client=client, csrf=csrf, mfa=mods["mfa"], monkeypatch=monkeypatch)


def _enable(env, c, password):
    r = c.post("/api/me/2fa/setup", json={"password": password}).json()
    assert r["uri"].startswith("otpauth://totp/") and "<svg" in r["qr_svg"]
    wrong = "000000" if env.mfa.code_at(r["secret"]) != "000000" else "111111"
    assert c.post("/api/me/2fa/enable", json={"code": wrong}).status_code == 400
    used = env.mfa.code_at(r["secret"])
    out = c.post("/api/me/2fa/enable", json={"code": used}).json()
    assert out["enabled"] and len(out["recovery_codes"]) == 10
    return r["secret"], out["recovery_codes"], used


def test_two_step_login_recovery_and_replay(env):
    c = env.client()
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    env.csrf(c)
    assert c.post("/api/me/2fa/setup", json={"password": "wrong"}).status_code == 400
    secret, codes, used = _enable(env, c, "adminpass123")

    d = env.client()
    r = d.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"}).json()
    assert r["status"] == "mfa_required" and "faucet_session" not in d.cookies   # no session yet
    assert d.post("/api/auth/login/mfa", json={"ticket": r["ticket"], "code": "123456"}).status_code == 401
    assert d.post("/api/auth/login/mfa", json={"ticket": "forged", "code": "123456"}).status_code == 401
    # the exact code used to enable can't be replayed (asking code_at() again
    # here would be flaky: the bcrypt-hashed recovery codes take long enough
    # that the clock can tick into the next 30-second step — a fresh code)
    assert d.post("/api/auth/login/mfa", json={"ticket": r["ticket"], "code": used}).status_code == 401
    ok = d.post("/api/auth/login/mfa", json={"ticket": r["ticket"], "code": codes[0]})
    assert ok.status_code == 200 and ok.json()["used"] == "recovery" and ok.json()["recovery_left"] == 9
    assert d.get("/api/auth/me").json()["authenticated"]
    e = env.client()
    t = e.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"}).json()["ticket"]
    assert e.post("/api/auth/login/mfa", json={"ticket": t, "code": codes[0]}).status_code == 401  # used up


@pytest.mark.requires_admin_2fa
def test_admin_without_2fa_can_only_set_it_up(env):
    c = env.client()
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    r = c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"}).json()
    assert r["mfa_setup_required"] is True
    env.csrf(c)
    assert c.get("/api/auth/me").json()["mfa_setup_required"] is True
    blocked = c.get("/api/series")
    assert blocked.status_code == 403 and blocked.json()["code"] == "mfa_setup_required"
    assert c.get("/api/me/2fa").json() == {"enabled": False, "since": None, "recovery_left": 0, "required": True}
    _enable(env, c, "adminpass123")
    assert c.get("/api/series").status_code == 200
    assert c.post("/api/me/2fa/disable", json={"password": "adminpass123"}).status_code == 400  # admins keep it


def test_members_optional_and_admin_reset(env):
    env.monkeypatch.setenv("FAUCET_REQUIRE_ADMIN_2FA", "0")
    a = env.client()
    a.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    a.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    env.csrf(a)
    a.post("/api/admin/users", json={"username": "mamaw", "password": "mamawpass1234", "role": "user", "status": "active"})
    m = env.client()
    assert m.post("/api/auth/login", json={"username": "mamaw", "password": "mamawpass1234"}).json()["status"] == "ok"
    env.csrf(m)
    assert m.get("/api/series").status_code == 200                       # members aren't forced
    _enable(env, m, "mamawpass1234")
    uid = [u for u in a.get("/api/admin/users").json()["users"] if u["username"] == "mamaw"][0]
    assert uid["mfa"] == 1
    assert a.post(f"/api/admin/users/{uid['id']}/2fa/reset").status_code == 200
    again = env.client()
    assert again.post("/api/auth/login", json={"username": "mamaw", "password": "mamawpass1234"}).json()["status"] == "ok"
    assert m.post("/api/me/2fa/disable", json={"password": "mamawpass1234"}).status_code == 200


def test_cli_disable(env, capsys):
    c = env.client()
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    env.csrf(c)
    _enable(env, c, "adminpass123")
    assert env.mfa._cli(["x", "disable", "admin"]) == 0
    assert not env.mfa.enabled(1)
    assert env.mfa._cli(["x", "disable", "nobody"]) == 1


def test_out_of_date_sign_in_page_is_told_to_refresh(env):
    """A page loaded before two-factor existed would take 'enter your code' as
    success and loop back to itself; it gets a message instead."""
    c = env.client()
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    env.csrf(c)
    _enable(env, c, "adminpass123")
    from fastapi.testclient import TestClient
    old = TestClient(env.m["app"].app, follow_redirects=False)            # no X-Faucet-Auth
    r = old.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    assert r.status_code == 409 and "refresh" in r.json()["detail"]
    assert "faucet_session" not in old.cookies


def test_native_form_post_never_signs_in(env):
    from fastapi.testclient import TestClient
    c = TestClient(env.m["app"].app, follow_redirects=False)
    r = c.post("/login", data={"username": "x", "password": "y"})
    assert r.status_code == 303 and r.headers["location"] == "/login?retry=1"
    assert "faucet_session" not in c.cookies


def _admin_with_2fa(env):
    c = env.client()
    c.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    env.csrf(c)
    return _enable(env, c, "adminpass123")


def _ticket(env, c):
    r = c.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"}).json()
    assert r["status"] == "mfa_required"
    return r["ticket"]


def test_a_ticket_is_good_for_five_wrong_codes(env):
    secret, _codes, used = _admin_with_2fa(env)
    env.monkeypatch.setenv("LOGIN_MAX_FAILED", "0")          # isolate the per-ticket limit
    env.monkeypatch.setenv("LOGIN_IP_MAX_FAILED", "0")
    d = env.client()
    t = _ticket(env, d)
    wrong = "000000" if "000000" not in (used, env.mfa.code_at(secret)) else "111111"
    for _ in range(5):
        r = d.post("/api/auth/login/mfa", json={"ticket": t, "code": wrong})
        assert r.status_code == 401 and "didn't work" in r.json()["detail"]
    # the sixth try is refused before the code is even looked at
    r = d.post("/api/auth/login/mfa", json={"ticket": t, "code": wrong})
    assert r.status_code == 401 and "password again" in r.json()["detail"]
    assert "faucet_session" not in d.cookies


def test_wrong_codes_count_toward_the_account_lock(env):
    """A known password must not reset the failure count before each batch
    of code guesses: the account lock is the only limit that doesn't depend
    on the caller's address."""
    secret, _codes, used = _admin_with_2fa(env)
    env.monkeypatch.setenv("LOGIN_MAX_FAILED", "0")
    env.monkeypatch.setenv("LOGIN_IP_MAX_FAILED", "0")
    env.monkeypatch.setattr(env.m["auth"], "MAX_FAILED", 6)
    wrong = "000000" if "000000" not in (used, env.mfa.code_at(secret)) else "111111"
    d = env.client()
    for _ in range(2):                                        # 2 password steps x 3 wrong codes
        t = _ticket(env, d)
        for _ in range(3):
            assert d.post("/api/auth/login/mfa", json={"ticket": t, "code": wrong}).status_code == 401
    assert env.m["auth"].is_locked(env.m["auth"].get_user_by_name("admin"))
    r = d.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    assert r.status_code == 429


def test_a_completed_sign_in_clears_the_failure_count(env):
    secret, _codes, _used = _admin_with_2fa(env)
    env.monkeypatch.setenv("LOGIN_MAX_FAILED", "0")
    env.monkeypatch.setenv("LOGIN_IP_MAX_FAILED", "0")
    auth = env.m["auth"]
    d = env.client()
    d.post("/api/auth/login", json={"username": "admin", "password": "nope-nope"})
    assert auth.get_user_by_name("admin")["failed_logins"] == 1
    t = _ticket(env, d)                                       # right password, code still owed
    assert auth.get_user_by_name("admin")["failed_logins"] == 1
    with env.m["db"].connect() as c:                          # let the current code be used again
        c.execute("UPDATE user_mfa SET last_step=0")
    r = d.post("/api/auth/login/mfa", json={"ticket": t, "code": env.mfa.code_at(secret)})
    assert r.status_code == 200
    assert auth.get_user_by_name("admin")["failed_logins"] == 0
