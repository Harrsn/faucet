"""Authentication core.

Security primitives for Faucet's user system. Built to be the security
perimeter when Faucet is exposed directly (no Cloudflare Access in front), so
nothing here is best-effort: bcrypt password hashing, server-side sessions with
instant revocation, signed session cookies, failed-login lockout, and a
pending-approval gate on self-registration.

Design notes
------------
* Passwords: bcrypt with a per-hash salt (bcrypt embeds the salt). Never store
  or log plaintext. Verification is constant-time via bcrypt.checkpw.
* Sessions: a random opaque token is stored server-side (sessions table); the
  cookie carries that token *signed* with itsdangerous so a tampered cookie is
  rejected before any DB lookup. Deleting the session row revokes access
  immediately (logout, account disable, password change all do this).
* Lockout: failed logins are throttled per IP and per (IP, username) in
  faucet.netutil; after LOGIN_ACCOUNT_MAX_FAILED failures from anywhere the
  account itself is locked for LOCK_MINUTES.
* Roles: 'admin' (manage users, approve requests) and 'user' (make requests).
* Status: 'pending' (self-registered, inert), 'active', 'disabled'.
"""
from __future__ import annotations

import logging
import os
import secrets
from datetime import datetime, timedelta

import bcrypt
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from . import db

log = logging.getLogger("faucet.auth")

SESSION_COOKIE = "faucet_session"
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "30"))
# Account-wide lock: a backstop against guessing spread across many IPs.
# Per-IP / per-(IP, user) throttling lives in faucet.netutil and fires first;
# this is deliberately high so a stranger can't lock the admin out.
MAX_FAILED = int(os.environ.get("LOGIN_ACCOUNT_MAX_FAILED", "50"))
LOCK_MINUTES = int(os.environ.get("LOGIN_LOCK_MINUTES", "15"))
RESET_TOKEN_HOURS = 24
SEEN_EVERY = 300        # seconds between "last active" updates for one session
# One message for every kind of "slow down", so the response never reveals
# whether a username exists.
LOCKED = "Too many attempts. Try again later."


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


# ── cookie signing ──────────────────────────────────────────────────────────

def _secret() -> str:
    """Signing secret for session cookies. Sourced from SESSION_SECRET, or a
    persisted random one in the DB so sessions survive restarts. If neither, a
    new one is generated and stored — but operators should set SESSION_SECRET
    explicitly in production so it's stable and not readable from the DB alone."""
    s = os.environ.get("SESSION_SECRET")
    if s:
        return s
    stored = db.get_setting("session_secret")
    if stored:
        return stored
    gen = secrets.token_urlsafe(48)
    db.set_setting("session_secret", gen)
    return gen


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_secret(), salt="faucet-session")


def sign_token(token: str) -> str:
    return _serializer().dumps(token)


def unsign_token(signed: str) -> str | None:
    try:
        return _serializer().loads(signed, max_age=SESSION_DAYS * 86400)
    except (BadSignature, SignatureExpired):
        return None


# ── password hashing ────────────────────────────────────────────────────────

# bcrypt only ever looks at the first 72 bytes of a password. bcrypt < 5
# dropped the rest silently; bcrypt 5 raises instead, which turned every
# longer password into an HTTP 500 at registration and a failed sign-in for
# anyone whose (truncated) hash already existed.
BCRYPT_MAX_BYTES = 72


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, pw_hash: str) -> bool:
    try:
        # truncate exactly as bcrypt < 5 did, so a long password hashed back
        # then still verifies; new passwords can't be longer (see below)
        return bcrypt.checkpw(plain.encode("utf-8")[:BCRYPT_MAX_BYTES],
                              pw_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


_dummy: str | None = None


def _dummy_hash() -> str:
    """A real bcrypt hash nobody's password matches, verified against when the
    username doesn't exist so that path costs the same as a wrong password.
    (The old placeholder wasn't a valid hash: bcrypt rejected it instantly,
    so unknown usernames answered ~50x faster than real ones.)"""
    global _dummy
    if _dummy is None:
        _dummy = hash_password(secrets.token_urlsafe(24))
    return _dummy


def _validate_password(plain: str) -> str | None:
    if not plain or len(plain) < 8:
        return "Password must be at least 8 characters."
    if len(plain.encode("utf-8")) > BCRYPT_MAX_BYTES:
        return ("Password is too long: 72 bytes at most (accented letters and "
                "emoji count for more than one).")
    return None


# ── user lifecycle ──────────────────────────────────────────────────────────

def user_count() -> int:
    with db.connect() as c:
        return c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]


def get_user(user_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return dict(r) if r else None


def get_user_by_name(username: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE",
                      (username,)).fetchone()
    return dict(r) if r else None


def list_users() -> list[dict]:
    from . import mfa
    with db.connect() as c:
        mfa.ensure_schema(c)
        rows = c.execute(
            "SELECT id, username, email, role, status, created_ts, last_login, "
            "can_autoapprove, library_access, request_tv_library, request_movie_library, request_limit, "
            "EXISTS(SELECT 1 FROM user_mfa m WHERE m.user_id=users.id AND m.enabled=1) AS mfa "
            "FROM users ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def create_user(username: str, password: str, email: str | None = None,
                role: str = "user", status: str = "pending") -> tuple[int | None, str | None]:
    """Create a user. Returns (user_id, error). The very first user created is
    forced to admin+active (bootstrap). Subsequent self-registrations default to
    pending/user."""
    username = (username or "").strip()
    if not username or len(username) > 60:
        return None, "Invalid username."
    if not username.replace("_", "").replace("-", "").replace(".", "").isalnum():
        return None, "Username may only contain letters, numbers, _ . -"
    perr = _validate_password(password)
    if perr:
        return None, perr
    pw_hash = hash_password(password)            # slow; outside the write lock
    with db.connect() as c:
        # BEGIN IMMEDIATE takes the write lock before the checks, so two
        # simultaneous first-run registrations can't both see an empty users
        # table and both become admin, and two same-name signups can't race.
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM users WHERE username=? COLLATE NOCASE",
                     (username,)).fetchone():
            return None, "That username is taken."
        # bootstrap: first account ever is the admin
        if c.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0:
            role, status = "admin", "active"
        cur = c.execute(
            "INSERT INTO users (username, email, pw_hash, role, status, created_ts) "
            "VALUES (?,?,?,?,?,?)",
            (username, (email or "").strip() or None, pw_hash,
             role, status, _iso(_now())))
        return cur.lastrowid, None


def set_password(user_id: int, new_password: str) -> str | None:
    perr = _validate_password(new_password)
    if perr:
        return perr
    with db.connect() as c:
        c.execute("UPDATE users SET pw_hash=?, failed_logins=0, locked_until=NULL WHERE id=?",
                  (hash_password(new_password), user_id))
    # revoke all existing sessions on password change
    revoke_user_sessions(user_id)
    return None


def set_status(user_id: int, status: str) -> None:
    if status not in ("pending", "active", "disabled"):
        return
    with db.connect() as c:
        c.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))
    if status == "disabled":
        revoke_user_sessions(user_id)


def set_role(user_id: int, role: str) -> None:
    if role not in ("admin", "user"):
        return
    with db.connect() as c:
        c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))


def delete_user(user_id: int) -> None:
    with db.connect() as c:
        c.execute("DELETE FROM users WHERE id=?", (user_id,))  # cascades sessions


# ── login + lockout ─────────────────────────────────────────────────────────

def _is_locked(user: dict) -> bool:
    lu = user.get("locked_until")
    if not lu:
        return False
    try:
        return datetime.fromisoformat(lu) > _now()
    except ValueError:
        return False


def authenticate(username: str, password: str) -> tuple[dict | None, str | None]:
    """Verify credentials. Returns (user, error). Increments failed-login count
    and applies a temporary lock after MAX_FAILED. Generic error messages avoid
    leaking whether a username exists."""
    user = get_user_by_name(username)
    if not user:
        # a real bcrypt check, so timing doesn't say whether the user exists
        verify_password(password, _dummy_hash())
        return None, "Invalid username or password."
    if _is_locked(user):
        return None, LOCKED
    if not verify_password(password, user["pw_hash"]):
        note_failure(user["id"])
        return None, "Invalid username or password."
    if user["status"] == "pending":
        return None, "Your account is awaiting admin approval."
    if user["status"] == "disabled":
        return None, "This account has been disabled."
    from . import mfa
    if mfa.enabled(user["id"]):
        # only half a sign-in: the failure count stands until the code checks
        # out (clear_failures), or a known password would reset it before
        # every batch of code guesses and the account lock could never trip
        return user, None
    clear_failures(user["id"])
    return get_user(user["id"]), None


def note_failure(user_id: int) -> None:
    """Count a failed sign-in step (wrong password, wrong two-factor code)
    against the account; MAX_FAILED of them lock it for LOCK_MINUTES."""
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        r = c.execute("SELECT failed_logins FROM users WHERE id=?", (user_id,)).fetchone()
        if not r:
            return
        failed = (r["failed_logins"] or 0) + 1
        locked_until = None
        if failed >= MAX_FAILED:
            locked_until = _iso(_now() + timedelta(minutes=LOCK_MINUTES))
            failed = 0
        c.execute("UPDATE users SET failed_logins=?, locked_until=? WHERE id=?",
                  (failed, locked_until, user_id))


def clear_failures(user_id: int) -> None:
    """A completed sign-in: reset the counters and stamp last_login."""
    with db.connect() as c:
        c.execute("UPDATE users SET failed_logins=0, locked_until=NULL, last_login=? WHERE id=?",
                  (_iso(_now()), user_id))


def is_locked(user: dict) -> bool:
    return _is_locked(user)


# ── sessions ────────────────────────────────────────────────────────────────

def create_session(user_id: int, ip: str = "", ua: str = "") -> str:
    """Create a server-side session and return the SIGNED cookie value."""
    token = secrets.token_urlsafe(32)
    now = _now()
    with db.connect() as c:
        c.execute(
            "INSERT INTO sessions (id, user_id, created_ts, expires_ts, ip, user_agent) "
            "VALUES (?,?,?,?,?,?)",
            (token, user_id, _iso(now), _iso(now + timedelta(days=SESSION_DAYS)),
             ip[:64], (ua or "")[:256]))
    return sign_token(token)


def session_user(signed_cookie: str | None) -> dict | None:
    """Resolve a signed session cookie to a user, or None. Checks signature,
    expiry, session existence, and that the account is still active."""
    if not signed_cookie:
        return None
    token = unsign_token(signed_cookie)
    if not token:
        return None
    with db.connect() as c:
        s = c.execute("SELECT * FROM sessions WHERE id=?", (token,)).fetchone()
        if not s:
            return None
        if s["expires_ts"] and s["expires_ts"] < _iso(_now()):
            c.execute("DELETE FROM sessions WHERE id=?", (token,))
            return None
        u = c.execute("SELECT * FROM users WHERE id=?", (s["user_id"],)).fetchone()
        if u and u["status"] == "active":
            # "last active", to the nearest few minutes: one write per session
            # per SEEN_EVERY, not one per request
            now = _now()
            seen = s["last_seen"] if "last_seen" in s.keys() else None
            if not seen or seen < _iso(now - timedelta(seconds=SEEN_EVERY)):
                c.execute("UPDATE sessions SET last_seen=? WHERE id=?", (_iso(now), token))
    if not u or u["status"] != "active":
        return None
    return dict(u)


def _public_id(token: str) -> str:
    """What the browser is shown for a session: enough to name it in a
    'sign out' call, useless as a credential (the token itself never leaves
    the server unsigned)."""
    import hashlib
    return hashlib.sha256(("session:" + token).encode()).hexdigest()[:20]


def list_sessions(user_id: int, current_cookie: str | None = None) -> list[dict]:
    """A user's live sessions, most recently used first."""
    cur = unsign_token(current_cookie) if current_cookie else None
    now = _iso(_now())
    with db.connect() as c:
        rows = c.execute("SELECT * FROM sessions WHERE user_id=? AND "
                         "(expires_ts IS NULL OR expires_ts >= ?)", (user_id, now)).fetchall()
    out = [{"id": _public_id(r["id"]), "created_ts": r["created_ts"],
            "last_seen": (r["last_seen"] if "last_seen" in r.keys() else None) or r["created_ts"],
            "expires_ts": r["expires_ts"], "ip": r["ip"] or "", "user_agent": r["user_agent"] or "",
            "current": r["id"] == cur} for r in rows]
    # this device first, then most recently used
    return sorted(out, key=lambda s: (s["current"], s["last_seen"] or ""), reverse=True)


def revoke_session(user_id: int, public_id: str) -> bool:
    """End one of a user's sessions, named by its public id."""
    with db.connect() as c:
        for r in c.execute("SELECT id FROM sessions WHERE user_id=?", (user_id,)).fetchall():
            if secrets.compare_digest(_public_id(r["id"]), public_id or ""):
                c.execute("DELETE FROM sessions WHERE id=?", (r["id"],))
                return True
    return False


def revoke_other_sessions(user_id: int, current_cookie: str | None) -> int:
    """End every session of a user's except the one making the call."""
    cur = unsign_token(current_cookie) if current_cookie else None
    with db.connect() as c:
        return c.execute("DELETE FROM sessions WHERE user_id=? AND id != ?",
                         (user_id, cur or "")).rowcount


def destroy_session(signed_cookie: str | None) -> None:
    if not signed_cookie:
        return
    token = unsign_token(signed_cookie)
    if token:
        with db.connect() as c:
            c.execute("DELETE FROM sessions WHERE id=?", (token,))


def revoke_user_sessions(user_id: int) -> int:
    with db.connect() as c:
        return c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,)).rowcount


# ── password reset tokens (admin-generated now, emailable later) ─────────────

def create_reset_token(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = _now()
    with db.connect() as c:
        c.execute(
            "INSERT INTO reset_tokens (token, user_id, created_ts, expires_ts) "
            "VALUES (?,?,?,?)",
            (token, user_id, _iso(now), _iso(now + timedelta(hours=RESET_TOKEN_HOURS))))
    return token


def reset_token_user(token: str) -> int | None:
    with db.connect() as c:
        r = c.execute("SELECT user_id FROM reset_tokens WHERE token=?", (token,)).fetchone()
    return r["user_id"] if r else None


def consume_reset_token(token: str, new_password: str) -> str | None:
    """Validate a reset token and set the new password. Returns error or None."""
    with db.connect() as c:
        r = c.execute("SELECT * FROM reset_tokens WHERE token=?", (token,)).fetchone()
        if not r or r["used"]:
            return "Invalid or already-used reset link."
        if r["expires_ts"] and r["expires_ts"] < _iso(_now()):
            return "This reset link has expired."
        uid = r["user_id"]
    perr = set_password(uid, new_password)
    if perr:
        return perr
    with db.connect() as c:
        c.execute("UPDATE reset_tokens SET used=1 WHERE token=?", (token,))
    return None
