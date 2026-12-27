"""Push notifications to browsers and installed apps (Web Push).

No push library: the two standards involved are small, and `cryptography`
is already a dependency (passkeys).

  * VAPID (RFC 8292) says who is sending: a P-256 key pair made once and kept
    in the settings table; each request carries a short-lived ES256 JWT.
  * Message encryption (RFC 8291, aes128gcm): the payload is encrypted to
    the browser's own key, so the push service relays bytes it can't read.

A subscription is one browser on one device. Its endpoint is a URL the
*browser* supplies and this server then POSTs to, so only the known push
services are accepted (ALLOWED_HOSTS): otherwise any member could point
Faucet at an address inside the network.

Who is told what:
  * the person who asked: their request was approved, declined, or is ready
  * admins: a request is waiting, an account is waiting for approval
Sends never raise and never block the caller for long (short timeout; route
handlers use notify_async). A subscription the push service says is gone
(404/410) is deleted.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import struct
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import db

log = logging.getLogger("faucet.webpush")

# Chrome/Edge/Android (FCM), Firefox (autopush), Safari/iOS (APNs web), Windows (WNS)
ALLOWED_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com",
                 ".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
MAX_PER_USER = 10
_TIMEOUT = 10
_KEY = "_vapid_private"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _raw_public(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.X962,
                                         serialization.PublicFormat.UncompressedPoint)


def _private_key():
    """The server's VAPID key, created on first use."""
    pem = db.get_setting(_KEY)
    if pem:
        return serialization.load_pem_private_key(pem.encode(), None)
    key = ec.generate_private_key(ec.SECP256R1())
    db.set_setting(_KEY, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()).decode())
    return key


def public_key() -> str:
    """The applicationServerKey browsers subscribe with (base64url)."""
    return _b64(_raw_public(_private_key()))


def endpoint_ok(endpoint: str) -> bool:
    try:
        u = urlparse(endpoint or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.port not in (None, 443) or u.username or len(endpoint) > 1000:
        return False
    return any(host == h or (h.startswith(".") and host.endswith(h)) for h in ALLOWED_HOSTS)


# ── subscriptions ───────────────────────────────────────────────────────────

def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS push_subscriptions ("
              "  id         INTEGER PRIMARY KEY AUTOINCREMENT,"
              "  user_id    INTEGER NOT NULL,"
              "  endpoint   TEXT NOT NULL UNIQUE,"
              "  p256dh     TEXT NOT NULL,"
              "  auth       TEXT NOT NULL,"
              "  user_agent TEXT,"
              "  created_ts TEXT,"
              "  last_ok    TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_user ON push_subscriptions(user_id)")


def subscribe(user_id: int, endpoint: str, p256dh: str, auth: str, user_agent: str = "") -> None:
    """Store (or re-own) a browser's subscription. Raises ValueError when it
    isn't one this server will send to."""
    if not endpoint_ok(endpoint):
        raise ValueError("That browser's push service isn't one Faucet sends to.")
    try:
        if len(_unb64(p256dh)) != 65 or len(_unb64(auth)) != 16:
            raise ValueError
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _unb64(p256dh))
    except Exception as e:                       # noqa: BLE001 - bad base64, bad point
        raise ValueError("That subscription's keys aren't valid.") from e
    with db.connect() as c:
        ensure_schema(c)
        c.execute("INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, user_agent, created_ts) "
                  "VALUES (?,?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, "
                  "p256dh=excluded.p256dh, auth=excluded.auth, user_agent=excluded.user_agent",
                  (user_id, endpoint, p256dh, auth, (user_agent or "")[:300],
                   datetime.now().isoformat(timespec="seconds")))
        # keep the newest few per user
        c.execute("DELETE FROM push_subscriptions WHERE user_id=? AND id NOT IN ("
                  "SELECT id FROM push_subscriptions WHERE user_id=? ORDER BY id DESC LIMIT ?)",
                  (user_id, user_id, MAX_PER_USER))


def unsubscribe(user_id: int, endpoint: str) -> bool:
    with db.connect() as c:
        ensure_schema(c)
        return c.execute("DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?",
                         (user_id, endpoint)).rowcount > 0


def subscriptions(user_id: int) -> list[dict]:
    with db.connect() as c:
        ensure_schema(c)
        return [dict(r) for r in c.execute(
            "SELECT * FROM push_subscriptions WHERE user_id=? ORDER BY id", (user_id,))]


def forget_user(user_id: int) -> None:
    with db.connect() as c:
        ensure_schema(c)
        c.execute("DELETE FROM push_subscriptions WHERE user_id=?", (user_id,))


# ── the two standards ───────────────────────────────────────────────────────

def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: bytes, auth: bytes, *, _salt: bytes | None = None,
            _ephemeral=None) -> bytes:
    """RFC 8291: one aes128gcm record for the subscriber's keys. (_salt and
    _ephemeral exist so the RFC's test vector can be reproduced.)"""
    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    as_private = _ephemeral or ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(as_private)
    salt = _salt or os.urandom(16)
    ecdh = as_private.exchange(ec.ECDH(), ua_public)
    ikm = _hkdf(auth, ecdh, b"WebPush: info\x00" + p256dh + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)     # 0x02: the last (only) record
    return salt + struct.pack("!IB", 4096, len(as_public)) + as_public + body


def vapid_header(endpoint: str, *, now: float | None = None, subject: str | None = None) -> str:
    """RFC 8292: 'vapid t=<ES256 JWT>, k=<public key>' for this endpoint's origin."""
    u = urlparse(endpoint)
    key = _private_key()
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600),
              "sub": (subject or os.environ.get("VAPID_SUBJECT") or db.get_setting("_vapid_subject")
                      or "mailto:faucet@localhost.invalid")}
    signing = (_b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "." +
               _b64(json.dumps(claims, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(key.sign(signing.encode(), ec.ECDSA(hashes.SHA256())))
    token = signing + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={_b64(_raw_public(key))}"


# ── sending ─────────────────────────────────────────────────────────────────

def _send_one(sub: dict, message: dict) -> str:
    """'ok', 'gone' (the push service dropped the subscription) or 'failed'."""
    if not endpoint_ok(sub["endpoint"]):
        return "gone"
    try:
        body = encrypt(json.dumps(message, separators=(",", ":")).encode()[:3000],
                       _unb64(sub["p256dh"]), _unb64(sub["auth"]))
        r = requests.post(sub["endpoint"], data=body, timeout=_TIMEOUT, allow_redirects=False,
                          headers={"Authorization": vapid_header(sub["endpoint"]),
                                   "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                                   "TTL": "86400", "Urgency": "normal"})
    except Exception as e:                       # noqa: BLE001 - network, bad stored key
        log.warning("push to %s failed: %s", urlparse(sub["endpoint"]).hostname, type(e).__name__)
        return "failed"
    if r.status_code in (404, 410):
        return "gone"
    if r.status_code >= 300:
        log.warning("push service %s answered %s", urlparse(sub["endpoint"]).hostname, r.status_code)
        return "failed"
    return "ok"


def notify_user(user_id: int | None, title: str, body: str = "", url: str = "/",
                tag: str | None = None) -> dict:
    """Send to every device a user has turned notifications on for."""
    out = {"sent": 0, "gone": 0, "failed": 0}
    if not user_id:
        return out
    try:
        subs = subscriptions(user_id)
    except Exception as e:                       # noqa: BLE001
        log.warning("couldn't read push subscriptions: %s", e)
        return out
    message = {"title": title[:120], "body": (body or "")[:300], "url": url, "tag": tag}
    for sub in subs:
        res = _send_one(sub, message)
        out["sent" if res == "ok" else res] += 1
        try:
            with db.connect() as c:
                if res == "gone":
                    c.execute("DELETE FROM push_subscriptions WHERE id=?", (sub["id"],))
                elif res == "ok":
                    c.execute("UPDATE push_subscriptions SET last_ok=? WHERE id=?",
                              (datetime.now().isoformat(timespec="seconds"), sub["id"]))
        except Exception:                        # noqa: BLE001
            pass
    return out


def notify_admins(title: str, body: str = "", url: str = "/", tag: str | None = None,
                  except_user: int | None = None) -> None:
    try:
        with db.connect() as c:
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM users WHERE role='admin' AND status='active'")]
    except Exception:                            # noqa: BLE001
        return
    for uid in ids:
        if uid != except_user:
            notify_user(uid, title, body, url, tag)


def notify_async(fn, *args, **kwargs) -> None:
    """Send from a request handler without making the caller wait on a push
    service."""
    def run():
        try:
            fn(*args, **kwargs)
        except Exception as e:                   # noqa: BLE001
            log.warning("push notification failed: %s", e)
    threading.Thread(target=run, name="faucet-push", daemon=True).start()
