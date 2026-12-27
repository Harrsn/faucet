"""Invite links, and whether strangers may ask for an account at all.

An invite is a link an admin creates and hands to someone:
https://<host>/register?invite=<token>. Whoever opens it picks a username and
password and is in straight away — no approval step — with the library access,
"requests go to" libraries and auto-approval the admin chose for the invite.

  * Only a SHA-256 of the token is stored, so the link is shown once.
  * Each invite has a number of uses (default 1) and an expiry (default 7
    days); an admin can revoke it at any time. Claiming is atomic: a link
    good for one account can't be raced into two.
  * Invites only ever create members. Making someone an admin stays a
    deliberate step on the Users page.

Open sign-up (anyone may *request* an account, which then waits for approval)
is a separate switch, `registration_open`, on by default as it always was.
With it off, an invite is the only way in — the very first account, which
becomes the admin, is always allowed.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta

from . import db

SETTING = "registration_open"
MAX_DAYS = 90
MAX_USES = 50


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def registration_open() -> bool:
    return str(db.get_setting(SETTING, "1")) not in ("0", "false", "False")


def set_registration_open(on: bool) -> None:
    db.set_setting(SETTING, "1" if on else "0")


def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS invites ("
              "  id                    INTEGER PRIMARY KEY AUTOINCREMENT,"
              "  token_hash            TEXT NOT NULL UNIQUE,"
              "  note                  TEXT,"            # who it's for; admins only
              "  created_by            INTEGER,"
              "  created_ts            TEXT,"
              "  expires_ts            TEXT,"
              "  max_uses              INTEGER NOT NULL DEFAULT 1,"
              "  uses                  INTEGER NOT NULL DEFAULT 0,"
              "  library_access        TEXT,"            # JSON list; NULL = every library
              "  request_tv_library    INTEGER,"
              "  request_movie_library INTEGER,"
              "  can_autoapprove       INTEGER NOT NULL DEFAULT 0,"
              "  revoked               INTEGER NOT NULL DEFAULT 0,"
              "  last_used             TEXT)")


def _state(r: dict) -> str:
    if r["revoked"]:
        return "revoked"
    if r["uses"] >= r["max_uses"]:
        return "used"
    if r["expires_ts"] and r["expires_ts"] < _iso(_now()):
        return "expired"
    return "active"


def create(admin: dict, note: str = "", days: int = 7, max_uses: int = 1,
           libraries: list[int] | None = None, request_tv: int | None = None,
           request_movie: int | None = None, autoapprove: bool = False) -> tuple[int, str]:
    """A new invite: (id, token). The token is returned once and never stored."""
    from . import access
    if not 1 <= int(days) <= MAX_DAYS:
        raise ValueError(f"An invite lasts between 1 and {MAX_DAYS} days.")
    if not 1 <= int(max_uses) <= MAX_USES:
        raise ValueError(f"An invite works between 1 and {MAX_USES} times.")
    ids = access.check(libraries, request_tv, request_movie)
    token = secrets.token_urlsafe(24)
    now = _now()
    with db.connect() as c:
        ensure_schema(c)
        iid = c.execute(
            "INSERT INTO invites (token_hash, note, created_by, created_ts, expires_ts, max_uses, "
            "library_access, request_tv_library, request_movie_library, can_autoapprove) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_hash(token), (note or "").strip()[:80] or None, admin.get("id"), _iso(now),
             _iso(now + timedelta(days=int(days))), int(max_uses),
             json.dumps(ids) if ids else None, request_tv, request_movie,
             1 if autoapprove else 0)).lastrowid
    return iid, token


def list_all() -> list[dict]:
    with db.connect() as c:
        ensure_schema(c)
        rows = [dict(r) for r in c.execute(
            "SELECT i.id, i.note, i.created_ts, i.expires_ts, i.max_uses, i.uses, i.library_access, "
            "i.request_tv_library, i.request_movie_library, i.can_autoapprove, i.revoked, "
            "i.last_used, u.username AS created_by FROM invites i "
            "LEFT JOIN users u ON u.id=i.created_by ORDER BY i.id DESC LIMIT 200")]
    for r in rows:
        r["state"] = _state(r)
        try:
            r["library_access"] = json.loads(r["library_access"]) if r["library_access"] else None
        except ValueError:
            r["library_access"] = None
    return rows


def get(invite_id: int) -> dict | None:
    with db.connect() as c:
        ensure_schema(c)
        r = c.execute("SELECT * FROM invites WHERE id=?", (invite_id,)).fetchone()
    return dict(r) if r else None


def revoke(invite_id: int) -> bool:
    with db.connect() as c:
        ensure_schema(c)
        return c.execute("UPDATE invites SET revoked=1 WHERE id=?", (invite_id,)).rowcount > 0


def usable(token: str) -> bool:
    """Would this link still let someone in? (For the sign-up page.)"""
    if not token or len(token) > 200:
        return False
    with db.connect() as c:
        ensure_schema(c)
        r = c.execute("SELECT * FROM invites WHERE token_hash=?", (_hash(token),)).fetchone()
    return bool(r) and _state(dict(r)) == "active"


def claim(token: str) -> dict | None:
    """Take one use of an invite, atomically. The invite row, or None when the
    link is unknown, revoked, expired or used up. `release` gives the use back
    if the account then isn't created (username taken, say)."""
    if not token or len(token) > 200:
        return None
    with db.connect() as c:
        ensure_schema(c)
        c.execute("BEGIN IMMEDIATE")
        r = c.execute("SELECT * FROM invites WHERE token_hash=?", (_hash(token),)).fetchone()
        if not r or _state(dict(r)) != "active":
            return None
        c.execute("UPDATE invites SET uses=uses+1, last_used=? WHERE id=?", (_iso(_now()), r["id"]))
        return dict(r)


def release(invite_id: int) -> None:
    with db.connect() as c:
        c.execute("UPDATE invites SET uses=MAX(uses-1, 0) WHERE id=?", (invite_id,))


def apply(invite: dict, user_id: int) -> None:
    """Give a just-created account what its invite carries. Libraries deleted
    since the invite was made are dropped rather than failing the sign-up; if
    none of a limited invite's libraries are left, the account is disabled
    for an admin to look at instead of quietly seeing everything."""
    from . import access, auth, libraries
    known = {lib["id"]: lib for lib in libraries.all_libraries()}
    try:
        wanted = json.loads(invite["library_access"]) if invite.get("library_access") else []
    except ValueError:
        wanted = []
    ids = [i for i in wanted if i in known]
    if wanted and not ids:
        auth.set_status(user_id, "disabled")
        return

    def keep(value, kind):
        ok = value in known and known[value]["kind"] == kind and (not ids or value in ids)
        return value if ok else None
    access.set_access(user_id, ids or None, keep(invite.get("request_tv_library"), "tv"),
                      keep(invite.get("request_movie_library"), "movie"))
    if invite.get("can_autoapprove"):
        with db.connect() as c:
            c.execute("UPDATE users SET can_autoapprove=1 WHERE id=?", (user_id,))
