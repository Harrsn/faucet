"""Request / approval flow (Overseerr-style).

Regular users browse the library and request new titles; admins (or trusted
auto-approve users) turn requests into monitored shows/movies that the hunter
then fills. Requests carry per-user attribution but feed one shared library.

States: pending -> approved -> fulfilled, or pending -> declined.
- pending:   awaiting an admin decision
- approved:  accepted; the title has been added to the monitored library
- declined:  rejected by an admin
- fulfilled: it's in the library — a movie is on disk; a show has at least
             one episode and nothing aired is still missing. Set by
             check_fulfilled() on every scheduler tick; the requester gets a
             badge on Requests until they've looked, and the notification
             targets get "Request ready" when the 'available' event is on.

Limits: REQUEST_LIMIT requests per REQUEST_LIMIT_DAYS for each member
(Settings → General; 0 = no limit, the default). Admins aren't limited.
Requests an admin declined, and titles already here or already requested,
don't count.

Auto-approve: a user with can_autoapprove=1 skips the queue — their request is
approved and added immediately.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta

from . import db

log = logging.getLogger("faucet.requests")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except ValueError:
        return default


def quota(user: dict) -> dict:
    """How many requests this user may still make: {limit, days, used, left,
    next}. limit 0 = unlimited (left is None). `next` is when the oldest
    counted request stops counting, once the limit is reached."""
    limit = max(0, _int("REQUEST_LIMIT", 0))
    days = max(1, _int("REQUEST_LIMIT_DAYS", 7))
    if not limit or (user or {}).get("role") == "admin" or not (user or {}).get("id"):
        return {"limit": 0, "days": days, "used": 0, "left": None, "next": None}
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with db.connect() as c:
        rows = [r["ts"] for r in c.execute(
            "SELECT ts FROM requests WHERE user_id=? AND ts >= ? AND status != 'declined' "
            "ORDER BY ts", (user["id"], since))]
    nxt = None
    if len(rows) >= limit:
        try:        # the request that has to age out before another fits
            nxt = (datetime.fromisoformat(rows[len(rows) - limit]) + timedelta(days=days)
                   ).isoformat(timespec="seconds")
        except ValueError:
            pass
    return {"limit": limit, "days": days, "used": len(rows),
            "left": max(0, limit - len(rows)), "next": nxt}


def _existing_library_match(media_type: str, tmdb_id: int) -> dict | None:
    """Is this title already monitored? Returns {kind, id} or None."""
    with db.connect() as c:
        if media_type == "tv":
            r = c.execute("SELECT id FROM series WHERE tmdb_id=?", (tmdb_id,)).fetchone()
            if r:
                return {"kind": "series", "id": r["id"]}
        else:
            r = c.execute("SELECT id FROM movies WHERE tmdb_id=?", (tmdb_id,)).fetchone()
            if r:
                return {"kind": "movie", "id": r["id"]}
    return None


def create_request(user: dict, media_type: str, tmdb_id: int, title: str,
                   year: int | None = None, poster: str | None = None,
                   profile_id: int | None = None) -> dict:
    """Create a request for a user. Auto-approves if the user is trusted.
    Returns {status, request_id, auto_approved, already_*}."""
    media_type = "tv" if media_type in ("tv", "series") else "movie"
    # Title, year and poster come from TMDb, never from the client. They used
    # to be stored exactly as the browser sent them and shown to admins in
    # the request queue, so any member could put arbitrary text and image
    # URLs in front of an admin, or request one title disguised as another.
    # The passed-in values are only a fallback for installs without TMDb.
    from . import tmdb
    if tmdb.enabled():
        meta = tmdb.details(int(tmdb_id), media_type)
        if not meta or not meta.get("title"):
            return {"status": "unknown_title",
                    "error": "That title couldn't be verified with TMDb."}
        title, year, poster = meta["title"], meta.get("year"), meta.get("poster")
    else:
        title = (title or "").strip()[:200]
        year = year if isinstance(year, int) and 1870 <= year <= 2100 else None
        poster = None

    # already in the library?
    match = _existing_library_match(media_type, tmdb_id)
    if match:
        from . import access
        vis = (access.visible_series_ids if match["kind"] in ("tv", "series", "show")
               else access.visible_movie_ids)(user)
        if vis is not None and match["id"] not in vis:
            # it's here, in a library this member can't see: say so without
            # revealing where
            return {"status": "already_elsewhere",
                    "error": "Faucet already has this, in a library you don't have access to."}
        return {"status": "already_available", "kind": match["kind"], "id": match["id"]}

    # already requested (and not declined)?
    with db.connect() as c:
        dup = c.execute(
            "SELECT id, status FROM requests WHERE tmdb_id=? AND media_type=? "
            "AND status IN ('pending','approved','fulfilled')",
            (tmdb_id, media_type)).fetchone()
        if dup:
            return {"status": "already_requested", "request_id": dup["id"],
                    "request_status": dup["status"]}

    q = quota(user)
    if q["limit"] and q["left"] <= 0:
        per = "day" if q["days"] == 1 else "week" if q["days"] == 7 else f"{q['days']} days"
        return {"status": "limit_reached", "quota": q,
                "error": f"You've used your {q['limit']} request{'' if q['limit'] == 1 else 's'} "
                         f"for this {per}. Try again later."}

    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO requests (ts, user, user_id, media_type, tmdb_id, title, "
            "year, poster, status) VALUES (?,?,?,?,?,?,?,?,'pending')",
            (_now(), user.get("username"), user["id"], media_type, tmdb_id,
             title, year, poster))
        req_id = cur.lastrowid

    # trusted users skip the queue
    if user.get("can_autoapprove"):
        approve_request(req_id, decider=user, profile_id=profile_id)
        return {"status": "auto_approved", "request_id": req_id, "auto_approved": True}

    return {"status": "pending", "request_id": req_id, "auto_approved": False}


def _file_for_requester(requester: dict | None, kind: str, title_id: int) -> None:
    """File an approved request into the requester's "requests go to"
    library — unless the title already has a library chosen."""
    if not requester or not title_id:
        return
    from . import access, libraries
    lib = access.request_library(requester, kind)
    if lib is None:
        return
    table = "series" if kind == "tv" else "movies"
    with db.connect() as c:
        cur = c.execute(f"SELECT library_id FROM {table} WHERE id=?", (title_id,)).fetchone()
    if cur is not None and cur["library_id"] is None:
        libraries.set_title_library(kind, title_id, lib)


def approve_request(req_id: int, decider: dict, profile_id: int | None = None) -> dict:
    """Approve a request: add the title to the monitored library and mark the
    request approved. Idempotent-ish (re-approving an approved request re-adds
    only if missing)."""
    with db.connect() as c:
        r = c.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
        if not r:
            return {"status": "not_found"}
        r = dict(r)
    if r["status"] == "declined":
        return {"status": "declined"}

    link = {}
    requester = {"id": r.get("user_id"), "role": "user"} if r.get("user_id") else None
    try:
        if r["media_type"] == "tv":
            from . import series as series_mod
            sid = series_mod.add_series(r["tmdb_id"], r["title"], r.get("year"),
                                        r.get("poster"), profile_id)
            _file_for_requester(requester, "tv", sid)
            series_mod.reconcile(sid)
            link = {"series_id": sid}
        else:
            from . import movies as movies_mod
            mid = movies_mod.add_movie(r["tmdb_id"], r["title"], r.get("year"),
                                       r.get("poster"), profile_id)
            _file_for_requester(requester, "movie", mid)
            link = {"movie_id": mid}
    except Exception as e:                       # noqa: BLE001
        log.warning("approve add failed for request %s: %s", req_id, e)
        return {"status": "add_failed", "error": str(e)}

    with db.connect() as c:
        c.execute(
            "UPDATE requests SET status='approved', decided_by=?, decided_ts=?, "
            "series_id=?, movie_id=? WHERE id=?",
            (decider["id"], _now(), link.get("series_id"), link.get("movie_id"), req_id))
    return {"status": "approved", **link}


def decline_request(req_id: int, decider: dict) -> dict:
    with db.connect() as c:
        r = c.execute("SELECT status FROM requests WHERE id=?", (req_id,)).fetchone()
        if not r:
            return {"status": "not_found"}
        c.execute(
            "UPDATE requests SET status='declined', decided_by=?, decided_ts=? WHERE id=?",
            (decider["id"], _now(), req_id))
    return {"status": "declined"}


def delete_request(req_id: int) -> None:
    with db.connect() as c:
        c.execute("DELETE FROM requests WHERE id=?", (req_id,))


def list_requests(user: dict, scope: str = "auto") -> list[dict]:
    """List requests. Admins see all; regular users see only their own. scope
    'mine' forces own-only even for admins (for a 'My Requests' view)."""
    own_only = scope == "mine" or user.get("role") != "admin"
    with db.connect() as c:
        if own_only:
            rows = c.execute(
                "SELECT * FROM requests WHERE user_id=? ORDER BY id DESC",
                (user["id"],)).fetchall()
        else:
            rows = c.execute("SELECT * FROM requests ORDER BY "
                             "CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC").fetchall()
    return [dict(r) for r in rows]


def _is_ready(c, r: dict) -> bool:
    """Is an approved request's title in the library now?"""
    if r["media_type"] == "movie":
        if not r.get("movie_id"):
            return False
        m = c.execute("SELECT status FROM movies WHERE id=?", (r["movie_id"],)).fetchone()
        return bool(m) and m["status"] == "have"
    if not r.get("series_id"):
        return False
    have = c.execute("SELECT 1 FROM library_episodes WHERE series_id=? LIMIT 1",
                     (r["series_id"],)).fetchone()
    if not have:
        return False
    # nothing that has aired is still missing (upgrades don't hold it back)
    return not c.execute("SELECT 1 FROM wanted WHERE kind='episode' AND series_id=? "
                         "AND reason='missing' LIMIT 1", (r["series_id"],)).fetchone()


def check_fulfilled() -> list[dict]:
    """Mark approved requests whose title has landed as fulfilled, and tell
    people: the requester sees it on Requests, and the notification targets
    get "Request ready" when the 'available' event is on. Returns the
    requests that just became ready."""
    done = []
    with db.connect() as c:
        for r in [dict(x) for x in c.execute("SELECT * FROM requests WHERE status='approved'")]:
            if _is_ready(c, r):
                c.execute("UPDATE requests SET status='fulfilled', fulfilled_ts=?, ready_seen=0 "
                          "WHERE id=? AND status='approved'", (_now(), r["id"]))
                done.append(r)
    if not done:
        return done
    try:
        from .config import config
        from .notify import notify
        if config.notify_urls and "available" in config.notify_on:
            for r in done:
                body = r["title"] or ""
                if r.get("year"):
                    body += f" ({r['year']})"
                if r.get("user"):
                    body += f" — asked for by {r['user']}"
                notify(config.notify_urls, "Request ready", body, image=r.get("poster"))
    except Exception as e:                       # noqa: BLE001 - never break the tick
        log.warning("request-ready notification failed: %s", e)
    for r in done:
        log.info("request %s fulfilled: %s", r["id"], r["title"])
        try:                                     # the requester's own devices
            from . import webpush
            webpush.notify_user(r.get("user_id"), "Ready to watch", f"{r['title']} is in the library.",
                                "/#/requests", f"request-{r['id']}")
        except Exception as e:                   # noqa: BLE001
            log.warning("push for request %s failed: %s", r["id"], e)
    return done


def ready_count(user: dict) -> int:
    """This user's requests that became available since they last looked."""
    if not (user or {}).get("id"):
        return 0
    with db.connect() as c:
        return c.execute("SELECT COUNT(*) AS n FROM requests WHERE user_id=? AND "
                         "status='fulfilled' AND ready_seen=0", (user["id"],)).fetchone()["n"]


def mark_seen(user: dict) -> int:
    with db.connect() as c:
        return c.execute("UPDATE requests SET ready_seen=1 WHERE user_id=? AND "
                         "status='fulfilled' AND ready_seen=0", (user["id"],)).rowcount


def pending_count() -> int:
    with db.connect() as c:
        return c.execute(
            "SELECT COUNT(*) AS n FROM requests WHERE status='pending'").fetchone()["n"]
