"""Outgoing email: settings, sending, and the three places it is used."""
from __future__ import annotations

import importlib
import smtplib
from types import SimpleNamespace

import pytest


class FakeSMTP:
    sent: list = []
    log: list = []
    fail = None

    def __init__(self, host, port, timeout=None, context=None):
        FakeSMTP.log.append(("connect", type(self).__name__, host, port))
        if FakeSMTP.fail == "connect":
            raise OSError("refused")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        FakeSMTP.log.append(("starttls",))

    def login(self, u, p):
        FakeSMTP.log.append(("login", u, p))
        if FakeSMTP.fail == "auth":
            raise smtplib.SMTPAuthenticationError(535, b"nope")

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


class FakeSMTPSSL(FakeSMTP):
    pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "notify", "mailer", "requests_flow", "auth", "auth_routes", "app")}
    mods["db"].init()
    monkeypatch.setattr(mods["tmdb"], "enabled", lambda: False)
    M = mods["mailer"]
    FakeSMTP.sent, FakeSMTP.log, FakeSMTP.fail = [], [], None
    monkeypatch.setattr(M.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(M.smtplib, "SMTP_SSL", FakeSMTPSSL)

    monkeypatch.setattr(M, "_spawn", lambda fn: fn())         # run "async" sends inline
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
                                             "role": "user", "status": "active", "email": f"{name}@example.com"})
    return SimpleNamespace(m=mods, M=M, admin=admin, client=client, db=mods["db"], rf=mods["requests_flow"],
                           bob=client("bob", "bobpass12345"), sue=client("sue", "suepass12345"),
                           monkeypatch=monkeypatch)


GOOD = {"on": True, "host": "smtp.resend.com", "port": 465, "security": "ssl", "username": "resend",
        "password": "re_secret_key", "from_addr": "faucet@korodi.us", "from_name": "Korodi Media",
        "public_url": "https://requests.korodi.us/"}


def _body(msg, kind="plain"):
    return msg.get_body(preferencelist=(kind,)).get_content()


def test_settings_are_admin_only_and_never_return_the_password(env):
    assert env.bob.get("/api/mail").status_code == 403
    assert env.bob.put("/api/mail", json=GOOD).status_code == 403
    assert env.bob.post("/api/mail/test", json={"to": "x@example.com"}).status_code == 403
    d = env.admin.get("/api/mail").json()
    assert d["ready"] is False and d["password_set"] is False and d["suggested_url"].startswith("http")
    d = env.admin.put("/api/mail", json=GOOD).json()
    assert "password" not in d and "re_secret_key" not in str(d)
    assert d["password_set"] and d["ready"] and d["public_url"] == "https://requests.korodi.us"
    # blank password keeps the saved one; a different host drops it
    assert env.admin.put("/api/mail", json={"from_name": "X"}).json()["password_set"] is True
    assert env.M.config()["password"] == "re_secret_key"
    assert env.admin.put("/api/mail", json={"host": "smtp.elsewhere.net"}).json()["password_set"] is False


@pytest.mark.parametrize("patch,msg", [
    ({"host": "smtp.x.com/evil"}, "mail server name"),
    ({"host": "a b"}, "mail server name"),
    ({"port": 0}, "port"),
    ({"security": "tls13"}, "Security"),
    ({"from_addr": "nope"}, "from address"),
    ({"from_addr": "a@b.com\nBcc: x@y.com"}, "from address"),
    ({"public_url": "javascript:alert(1)"}, "must look like"),
    ({"public_url": "https://user:pw@host.com"}, "must look like"),
    ({"security": "none"}, "unencrypted"),
])
def test_bad_settings_are_refused(env, patch, msg):
    env.admin.put("/api/mail", json=GOOD)
    r = env.admin.put("/api/mail", json=patch)
    assert r.status_code == 400 and msg in r.json()["detail"]
    assert env.M.config()["host"] == "smtp.resend.com"            # nothing half-saved


def test_test_message_and_transport_choice(env):
    env.admin.put("/api/mail", json={**GOOD, "on": False})          # test works while switched off
    assert env.admin.post("/api/mail/test", json={"to": "bad"}).status_code == 400
    assert env.admin.post("/api/mail/test", json={"to": "me@example.com"}).json() == {"ok": True, "msg": "Sent to me@example.com"}
    assert FakeSMTP.log == [("connect", "FakeSMTPSSL", "smtp.resend.com", 465), ("login", "resend", "re_secret_key")]
    m = FakeSMTP.sent[0]
    assert m["From"] == "Korodi Media <faucet@korodi.us>" and m["To"] == "me@example.com"
    assert "https://requests.korodi.us" in _body(m)
    FakeSMTP.log.clear()
    env.admin.put("/api/mail", json={"security": "starttls", "port": 587})
    env.admin.post("/api/mail/test", json={"to": "me@example.com"})
    assert FakeSMTP.log == [("connect", "FakeSMTP", "smtp.resend.com", 587), ("starttls",), ("login", "resend", "re_secret_key")]


def test_failures_come_back_as_a_reason_without_the_password(env):
    env.admin.put("/api/mail", json=GOOD)
    FakeSMTP.fail = "auth"
    r = env.admin.post("/api/mail/test", json={"to": "me@example.com"}).json()
    assert r == {"ok": False, "msg": "The mail server rejected the username or password."}
    FakeSMTP.fail = "connect"
    r = env.admin.post("/api/mail/test", json={"to": "me@example.com"}).json()
    assert r["ok"] is False and "smtp.resend.com:465" in r["msg"] and "re_secret_key" not in r["msg"]


def test_invite_can_be_emailed(env):
    r = env.admin.post("/api/admin/invites", json={"note": "Mamaw", "email": "mamaw@example.com"}).json()
    assert r["emailed"] is False and "switched on" in r["email_error"] and r["token"]     # link still made
    env.admin.put("/api/mail", json=GOOD)
    r = env.admin.post("/api/admin/invites", json={"note": "Mamaw", "days": 3, "email": "mamaw@example.com"}).json()
    assert r["emailed"] is True
    m = FakeSMTP.sent[-1]
    assert m["To"] == "mamaw@example.com" and m["Subject"] == "You're invited to Korodi Media"
    link = f"https://requests.korodi.us/register?invite={r['token']}"
    assert link in _body(m) and link in _body(m, "html") and "3 days" in _body(m)
    assert env.admin.post("/api/admin/invites", json={"email": "not-an-address"}).json()["emailed"] is False
    n = len(FakeSMTP.sent)
    assert "emailed" not in env.admin.post("/api/admin/invites", json={"note": "no mail"}).json()
    assert len(FakeSMTP.sent) == n


def test_reset_link_can_be_emailed_to_the_account_address(env):
    bob = env.m["auth"].get_user_by_name("bob")["id"]
    r = env.admin.post(f"/api/admin/users/{bob}/reset").json()
    assert r["can_email"] is False and "emailed" not in r
    env.admin.put("/api/mail", json=GOOD)
    r = env.admin.post(f"/api/admin/users/{bob}/reset?email=true").json()
    assert r["can_email"] and r["emailed"] and r["emailed_to"] == "bob@example.com"
    m = FakeSMTP.sent[-1]
    assert m["To"] == "bob@example.com" and f"https://requests.korodi.us/reset?token={r['token']}" in _body(m)
    admin_id = env.m["auth"].get_user_by_name("admin")["id"]
    r = env.admin.post(f"/api/admin/users/{admin_id}/reset?email=true").json()
    assert r["emailed"] is False and "no email" in r["email_error"]
    assert env.admin.post("/api/admin/users/999/reset").status_code == 404
    assert env.bob.post(f"/api/admin/users/{bob}/reset?email=true").status_code == 403


def test_ready_email_goes_to_requester_and_voters_who_want_it(env):
    env.admin.put("/api/mail", json=GOOD)
    rid = env.bob.post("/api/requests", json={"media_type": "movie", "tmdb_id": 5, "title": "Dune\r\nBcc: x@y.z"}).json()["request_id"]
    assert env.sue.post(f"/api/requests/{rid}/vote").json()["status"] == "voted"
    assert env.sue.put("/api/me/email", json={"notify": False}).json()["notify"] is False
    mid = env.admin.post(f"/api/requests/{rid}/approve").json()["movie_id"]
    with env.db.connect() as c:
        c.execute("UPDATE movies SET status='have' WHERE id=?", (mid,))
    FakeSMTP.sent.clear()
    assert len(env.rf.check_fulfilled()) == 1
    assert [m["To"] for m in FakeSMTP.sent] == ["bob@example.com"]          # sue opted out
    m = FakeSMTP.sent[0]
    assert "\n" not in m["Subject"] and m["Bcc"] is None                    # the title can't add headers
    assert f"https://requests.korodi.us/#/movies/{mid}" in _body(m)


def test_members_manage_their_own_address(env):
    assert env.bob.get("/api/me/email").json() == {"email": "bob@example.com", "notify": True, "mail_on": False}
    assert env.bob.put("/api/me/email", json={"email": "nope"}).status_code == 400
    assert env.bob.put("/api/me/email", json={"email": " bobby@example.org "}).json()["email"] == "bobby@example.org"
    assert env.sue.get("/api/me/email").json()["email"] == "sue@example.com"   # only your own
    assert env.bob.put("/api/me/email", json={"email": ""}).json()["email"] == ""
    c = env.client("bob", "bobpass12345")
    del c.headers["X-CSRF-Token"]
    assert c.put("/api/me/email", json={"email": "a@b.co"}).status_code == 403


def test_nothing_is_sent_while_switched_off(env):
    env.admin.put("/api/mail", json={**GOOD, "on": False})
    assert env.M.notify_ready([1, 2, 3], "X") == 0
    env.M.send_async("a@example.com", "s", "t")
    assert FakeSMTP.sent == []
