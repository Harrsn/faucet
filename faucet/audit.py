"""Security log: who signed in, from where, and what changed about accounts.

One row per event that matters to "was that me?" and "who did that?":
sign-ins (and failed ones, for accounts that exist), sign-outs, password and
two-factor changes, passkeys, sessions ended, and everything an admin does to
users, invites and sign-up settings. Admins read all of it (Settings → Users);
every user sees their own sign-ins on their Account page.

Kept for AUDIT_DAYS (default 180) and capped at AUDIT_MAX_ROWS, so a burst of
failed sign-ins can't grow the database without bound. Recording never raises:
a full disk must not turn into "nobody can sign in".
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

from . import db

log = logging.getLogger("faucet.audit")

# what a user is shown about their own account
OWN_ACTIONS = ("auth.login", "auth.login_failed", "auth.mfa_failed", "auth.password_changed",
               "auth.password_reset", "mfa.enabled", "mfa.disabled", "mfa.reset",
               "passkey.added", "passkey.removed", "session.revoked", "session.revoked_others",
               "session.revoked_all")


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except ValueError:
        return default


def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS audit_log ("
              "  id        INTEGER PRIMARY KEY AUTOINCREMENT,"
              "  ts        TEXT NOT NULL,"
              "  action    TEXT NOT NULL,"
              "  actor_id  INTEGER,"                # who did it (NULL: not signed in)
              "  actor     TEXT,"
              "  target_id INTEGER,"                # the account it was done to
              "  target    TEXT,"
              "  detail    TEXT,"
              "  ip        TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS audit_log_ts ON audit_log(ts)")
    c.execute("CREATE INDEX IF NOT EXISTS audit_log_target ON audit_log(target_id, ts)")


def record(action: str, *, actor: dict | None = None, target: dict | None = None,
           detail: str = "", ip: str = "") -> None:
    """Append an event. `actor` and `target` are user rows (or None); when the
    target is omitted the event is about the actor's own account."""
    try:
        target = target if target is not None else actor
        with db.connect() as c:
            ensure_schema(c)
            c.execute("INSERT INTO audit_log (ts, action, actor_id, actor, target_id, target, detail, ip) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                      (datetime.now().isoformat(timespec="seconds"), action[:60],
                       (actor or {}).get("id"), ((actor or {}).get("username") or "")[:60] or None,
                       (target or {}).get("id"), ((target or {}).get("username") or "")[:60] or None,
                       (detail or "")[:300] or None, (ip or "")[:64] or None))
    except Exception as e:                       # noqa: BLE001 - never break the caller
        log.warning("couldn't write the security log (%s): %s", action, e)


def recent(limit: int = 200, q: str = "", user_id: int | None = None) -> list[dict]:
    """Newest first. `q` matches the action, either username, the detail or
    the address. With user_id: only that account's own events."""
    sql, args = "SELECT * FROM audit_log", []
    where = []
    if user_id is not None:
        where.append("target_id=? AND action IN (%s)" % ",".join("?" * len(OWN_ACTIONS)))
        args += [user_id, *OWN_ACTIONS]
    if q.strip():
        like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append("(action LIKE ? ESCAPE '\\' OR actor LIKE ? ESCAPE '\\' OR target LIKE ? ESCAPE '\\' "
                     "OR detail LIKE ? ESCAPE '\\' OR ip LIKE ? ESCAPE '\\')")
        args += [like] * 5
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    with db.connect() as c:
        ensure_schema(c)
        return [dict(r) for r in c.execute(sql, args)]


def prune() -> int:
    """Drop events past the retention window and beyond the row cap."""
    days, cap = max(1, _int("AUDIT_DAYS", 180)), max(100, _int("AUDIT_MAX_ROWS", 50_000))
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db.connect() as c:
        ensure_schema(c)
        n = c.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,)).rowcount
        n += c.execute("DELETE FROM audit_log WHERE id <= (SELECT id FROM audit_log "
                       "ORDER BY id DESC LIMIT 1 OFFSET ?)", (cap,)).rowcount
    return n
