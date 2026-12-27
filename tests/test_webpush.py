"""Web Push: the two standards, who may be sent to, and who is told what."""
from __future__ import annotations

import base64
import importlib
import json
import os
import threading
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


FCM = "https://fcm.googleapis.com/fcm/send/abc123"


class Browser:
    """The receiving side: a subscription's keys, and RFC 8291 decryption."""

    def __init__(self, endpoint=FCM):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = endpoint
        self.p256dh = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                         serialization.PublicFormat.UncompressedPoint)

    def body(self):
        return {"endpoint": self.endpoint, "p256dh": b64(self.p256dh), "auth": b64(self.auth)}

    def decrypt(self, data: bytes) -> dict:
        salt, rs, idlen = data[:16], int.from_bytes(data[16:20], "big"), data[20]
        as_public = data[21:21 + idlen]
        assert (rs, idlen) == (4096, 65)
        ecdh = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))

        def hk(s, ikm, info, n):
            return HKDF(algorithm=hashes.SHA256(), length=n, salt=s, info=info).derive(ikm)
        ikm = hk(self.auth, ecdh, b"WebPush: info\x00" + self.p256dh + as_public, 32)
        plain = AESGCM(hk(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)).decrypt(
            hk(salt, ikm, b"Content-Encoding: nonce\x00", 12), data[21 + idlen:], None)
        assert plain.endswith(b"\x02")
        return json.loads(plain[:-1])


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("SESSION_SECRET", "t")
    mods = {m: importlib.reload(importlib.import_module("faucet." + m))
            for m in ("config", "db", "tmdb", "webpush", "requests_flow", "auth", "auth_routes", "app")}
    mods["db"].init()
    W = mods["webpush"]
    monkeypatch.setattr(mods["tmdb"], "enabled", lambda: False)
    posts = []

    def fake_post(url, data=None, headers=None, timeout=None, allow_redirects=True, **kw):
        posts.append(SimpleNamespace(url=url, data=data, headers=headers, redirects=allow_redirects))
        return SimpleNamespace(status_code=status.get(url, 201))
    status = {}
    monkeypatch.setattr(W.requests, "post", fake_post)
    # run "background" sends inline so tests can see them
    monkeypatch.setattr(W, "notify_async", lambda fn, *a, **k: fn(*a, **k))
    from fastapi.testclient import TestClient

    def client(user=None, pw=None):
        c = TestClient(mods["app"].app)
        if user:
            assert c.post("/api/auth/login", json={"username": user, "password": pw}).status_code == 200
            c.headers.update({"X-CSRF-Token": c.cookies.get("faucet_csrf")})
        return c
    client().post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin = client("admin", "adminpass123")
    admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass12345",
                                         "role": "user", "status": "active"})
    return SimpleNamespace(m=mods, W=W, db=mods["db"], admin=admin, bob=client("bob", "bobpass12345"),
                           client=client, posts=posts, status=status, monkeypatch=monkeypatch)


# ── the standards ───────────────────────────────────────────────────────────

def test_encryption_matches_the_rfc_8291_example(env):
    """RFC 8291, Appendix A: same keys, salt and plaintext, same bytes out."""
    as_private = ec.derive_private_key(
        int.from_bytes(unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
    out = env.W.encrypt(
        b"When I grow up, I want to be a watermelon",
        unb64("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
        unb64("BTBZMqHH6r4Tts7J_aSIgg"), _salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"), _ephemeral=as_private)
    assert b64(out) == ("DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
                        "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def test_vapid_header_is_a_verifiable_es256_jwt_for_the_endpoints_origin(env):
    hdr = env.W.vapid_header(FCM, now=1_000_000, subject="https://requests.example")
    token, key = hdr.removeprefix("vapid t=").split(", k=")
    assert key == env.W.public_key() == env.W.public_key()              # one key, kept
    head, claims, sig = token.split(".")
    assert json.loads(unb64(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(unb64(claims)) == {"aud": "https://fcm.googleapis.com", "exp": 1_000_000 + 12 * 3600,
                                         "sub": "https://requests.example"}
    raw = unb64(sig)
    assert len(raw) == 64
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(key)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
        f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


# ── who Faucet will send to ─────────────────────────────────────────────────

@pytest.mark.parametrize("endpoint,ok", [
    (FCM, True),
    ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
    ("https://web.push.apple.com/QGx", True),
    ("https://wns2-par02p.notify.windows.com/w/?token=x", True),
    ("http://fcm.googleapis.com/fcm/send/x", False),                    # not https
    ("https://10.0.0.17:9000/api", False),                              # the LAN
    ("https://localhost/x", False),
    ("https://fcm.googleapis.com.attacker.net/x", False),
    ("https://fcm.googleapis.com@10.0.0.1/x", False),
    ("https://fcm.googleapis.com:8443/x", False),
    ("https://notify.windows.com.evil.io/x", False),
    ("", False)])
def test_only_real_push_services_are_accepted(env, endpoint, ok):
    assert env.W.endpoint_ok(endpoint) is ok
    r = env.bob.post("/api/me/push/subscribe", json=Browser(endpoint).body())
    assert r.status_code == (200 if ok else 400)
    assert env.posts == []                                              # subscribing sends nothing


def test_bad_keys_are_refused(env):
    b = Browser().body()
    for bad in ({"p256dh": "AAAA"}, {"auth": "AAAA"}, {"p256dh": b64(b"\x04" + b"\x00" * 64)}, {"p256dh": "!!"}):
        assert env.bob.post("/api/me/push/subscribe", json={**b, **bad}).status_code == 400


# ── subscribing and sending ─────────────────────────────────────────────────

def test_subscribe_test_and_unsubscribe(env):
    br = Browser()
    assert env.bob.post("/api/me/push/test").status_code == 400         # nothing on yet
    assert env.bob.post("/api/me/push/subscribe", json=br.body()).status_code == 200
    assert env.bob.post("/api/me/push/subscribe", json=br.body()).status_code == 200   # idempotent
    info = env.bob.get("/api/me/push").json()
    assert info["endpoints"] == [FCM] and len(unb64(info["public_key"])) == 65
    assert env.admin.get("/api/me/push").json()["endpoints"] == []      # per account
    assert env.bob.post("/api/me/push/test").json() == {"sent": 1, "gone": 0, "failed": 0}
    p = env.posts[-1]
    assert p.url == FCM and p.redirects is False
    assert p.headers["Content-Encoding"] == "aes128gcm" and p.headers["TTL"] == "86400"
    assert p.headers["Authorization"].startswith("vapid t=")
    msg = br.decrypt(p.data)                                            # only the browser can read it
    assert msg["title"] == "Faucet" and msg["url"] == "/#/account"
    assert b"Faucet" not in p.data
    assert env.admin.post("/api/me/push/unsubscribe", json={"endpoint": FCM}).json() == {"removed": False}
    assert env.bob.post("/api/me/push/unsubscribe", json={"endpoint": FCM}).json() == {"removed": True}
    assert env.bob.get("/api/me/push").json()["endpoints"] == []


def test_a_subscription_the_push_service_dropped_is_deleted(env):
    gone, kept = Browser(FCM), Browser("https://web.push.apple.com/abc")
    for b in (gone, kept):
        env.bob.post("/api/me/push/subscribe", json=b.body())
    env.status[FCM] = 410
    uid = env.m["auth"].get_user_by_name("bob")["id"]
    assert env.W.notify_user(uid, "x") == {"sent": 1, "gone": 1, "failed": 0}
    assert [s["endpoint"] for s in env.W.subscriptions(uid)] == [kept.endpoint]
    env.status[kept.endpoint] = 500                                     # an outage isn't "gone"
    assert env.W.notify_user(uid, "x") == {"sent": 0, "gone": 0, "failed": 1}
    assert len(env.W.subscriptions(uid)) == 1


def test_an_endpoint_moves_to_whoever_subscribes_it_last_and_devices_are_capped(env):
    br = Browser()
    env.bob.post("/api/me/push/subscribe", json=br.body())
    env.admin.post("/api/me/push/subscribe", json=br.body())            # same browser, other account
    assert env.bob.get("/api/me/push").json()["endpoints"] == []
    assert env.admin.get("/api/me/push").json()["endpoints"] == [FCM]
    for n in range(env.W.MAX_PER_USER + 3):
        env.bob.post("/api/me/push/subscribe", json=Browser(f"{FCM}-{n}").body())
    assert len(env.bob.get("/api/me/push").json()["endpoints"]) == env.W.MAX_PER_USER


# ── who is told what ────────────────────────────────────────────────────────

def _titles(env, br):
    return [br.decrypt(p.data)["title"] for p in env.posts if p.url == br.endpoint]


def test_requests_notify_the_admin_then_the_requester(env):
    a, b = Browser(FCM + "-admin"), Browser(FCM + "-bob")
    env.admin.post("/api/me/push/subscribe", json=a.body())
    env.bob.post("/api/me/push/subscribe", json=b.body())
    r = env.bob.post("/api/requests", json={"media_type": "movie", "tmdb_id": 1, "title": "Dune"}).json()
    assert r["status"] == "pending" and _titles(env, a) == ["New request"] and _titles(env, b) == []
    assert a.decrypt(env.posts[-1].data)["body"] == "bob asked for Dune"
    rid = env.bob.get("/api/requests").json()["requests"][0]["id"]
    env.admin.post(f"/api/requests/{rid}/decline")
    assert _titles(env, b) == ["Request declined"]
    # the admin's own request: nobody to tell
    n = len(env.posts)
    env.admin.post("/api/requests", json={"media_type": "movie", "tmdb_id": 2, "title": "Heat"})
    assert len(env.posts) == n


def test_the_requester_is_told_when_it_lands(env):
    b = Browser()
    env.bob.post("/api/me/push/subscribe", json=b.body())
    uid = env.m["auth"].get_user_by_name("bob")["id"]
    with env.db.connect() as c:
        mid = c.execute("INSERT INTO movies (tmdb_id,title,status) VALUES (9,'Dune','have')").lastrowid
        c.execute("INSERT INTO requests (ts,user,user_id,media_type,tmdb_id,title,status,movie_id) "
                  "VALUES ('2026-12-27T00:00:00','bob',?,'movie',9,'Dune','approved',?)", (uid, mid))
    assert len(env.m["requests_flow"].check_fulfilled()) == 1
    assert _titles(env, b) == ["Ready to watch"]
    assert b.decrypt(env.posts[-1].data)["url"] == "/#/requests"


def test_a_new_sign_up_reaches_admins_and_a_deleted_user_is_forgotten(env):
    a, b = Browser(FCM + "-admin"), Browser(FCM + "-bob")
    env.admin.post("/api/me/push/subscribe", json=a.body())
    env.bob.post("/api/me/push/subscribe", json=b.body())
    env.client().post("/api/auth/register", json={"username": "newbie", "password": "newbiepass123"})
    assert _titles(env, a) == ["Account waiting for approval"] and _titles(env, b) == []
    uid = env.m["auth"].get_user_by_name("bob")["id"]
    env.admin.delete(f"/api/admin/users/{uid}")
    assert env.W.subscriptions(uid) == []


def test_push_needs_a_session_and_is_left_out_of_backups(env):
    assert env.client().get("/api/me/push").status_code == 401
    assert "push_subscriptions" in importlib.import_module("faucet.maintenance")._STRIP_TABLES


def test_notify_async_never_raises(env):
    W = importlib.reload(importlib.import_module("faucet.webpush"))
    done = threading.Event()

    def boom():
        done.set()
        raise RuntimeError("push service on fire")
    W.notify_async(boom)
    assert done.wait(2)


def test_the_service_worker_shows_and_opens_notifications(env):
    sw = env.client().get("/sw.js").text
    for needle in ('addEventListener("push"', "showNotification", 'addEventListener("notificationclick"',
                   "url.origin !== location.origin"):
        assert needle in sw
