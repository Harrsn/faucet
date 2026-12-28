"""Problem reports: a member flags an episode or movie that won't play, has
the wrong audio, bad subtitles, or is the wrong thing altogether. Admins get
a queue with two one-click fixes:

  regrab    park the file in _superseded/ (reversible), keep its release
            blocklisted, and put the title back on the wanted list so the
            hunter fetches a different copy
  subtitle  fetch the next-best subtitle from OpenSubtitles in place of the
            current one

A report is always about something already in the library. Members can only
report what they can see, and only see their own reports.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from . import db

log = logging.getLogger("faucet.problems")

CATEGORIES = {
    "video": "Won't play or looks bad",
    "audio": "No sound or the wrong language",
    "subtitles": "Subtitles missing or wrong",
    "wrong": "It's the wrong episode or movie",
    "other": "Something else",
}
NOTE_MAX = 300
MAX_OPEN_PER_USER = 10


class ProblemError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS problems ("
              "  id         INTEGER PRIMARY KEY AUTOINCREMENT,"
              "  ts         TEXT NOT NULL,"
              "  user_id    INTEGER,"
              "  user       TEXT,"
              "  kind       TEXT NOT NULL,"          # episode | movie
              "  title_id   INTEGER NOT NULL,"       # series.id or movies.id
              "  season     INTEGER,"
              "  episode    INTEGER,"
              "  category   TEXT NOT NULL,"
              "  note       TEXT,"
              "  status     TEXT NOT NULL DEFAULT 'open',"   # open | fixed | dismissed
              "  closed_ts  TEXT,"
              "  closed_by  TEXT,"
              "  resolution TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS problems_status ON problems(status)")


# ── what a report points at ─────────────────────────────────────────────────

def _target(kind: str, title_id: int, season: int | None, episode: int | None) -> dict | None:
    """The library file a report is about: {title, label, poster, path,
    lib_id, tmdb_id} or None when the title or its file doesn't exist."""
    with db.connect() as c:
        if kind == "movie":
            m = c.execute("SELECT * FROM movies WHERE id=?", (title_id,)).fetchone()
            if not m:
                return None
            from . import movies as movies_mod
            m = dict(m)
            owned = movies_mod._owned_row(m)
            row = None
            if owned is not None and owned["path"]:
                row = c.execute("SELECT id, path, size FROM library_movies WHERE path=?",
                                (owned["path"],)).fetchone()
            return {"title": m["title"], "label": m["title"] + (f" ({m['year']})" if m.get("year") else ""),
                    "poster": m.get("poster"), "tmdb_id": m.get("tmdb_id"),
                    "path": row["path"] if row else None, "lib_id": row["id"] if row else None,
                    "size": (row["size"] or 0) if row else 0}
        s = c.execute("SELECT * FROM series WHERE id=?", (title_id,)).fetchone()
        if not s or season is None or episode is None:
            return None
        row = c.execute("SELECT id, path, size FROM library_episodes WHERE series_id=? AND season=? AND episode=? "
                        "AND path IS NOT NULL", (title_id, season, episode)).fetchone()
        return {"title": s["title"], "label": f"{s['title']} S{season:02d}E{episode:02d}",
                "poster": s["poster"], "tmdb_id": s["tmdb_id"],
                "path": row["path"] if row else None, "lib_id": row["id"] if row else None,
                "size": (row["size"] or 0) if row else 0}


def _visible(user: dict, kind: str, title_id: int) -> bool:
    from . import access
    vis = (access.visible_movie_ids if kind == "movie" else access.visible_series_ids)(user)
    return vis is None or title_id in vis


# ── reporting ───────────────────────────────────────────────────────────────

def report(user: dict, kind: str, title_id: int, category: str, note: str = "",
           season: int | None = None, episode: int | None = None) -> dict:
    if kind not in ("episode", "movie"):
        raise ProblemError("Unknown kind.")
    if category not in CATEGORIES:
        raise ProblemError("Pick what's wrong.")
    if kind == "movie":
        season = episode = None
    # same answer for "doesn't exist" and "not yours to see"
    if not _visible(user, kind, int(title_id)):
        raise ProblemError("Not found.", 404)
    t = _target(kind, int(title_id), season, episode)
    if not t:
        raise ProblemError("Not found.", 404)
    if not t["path"]:
        raise ProblemError("That isn't in the library yet, so there's nothing to report.")
    note = " ".join((note or "").split())[:NOTE_MAX]
    with db.connect() as c:
        ensure_schema(c)
        same = c.execute(
            "SELECT id FROM problems WHERE status='open' AND user_id=? AND kind=? AND title_id=? "
            "AND season IS ? AND episode IS ? AND category=?",
            (user["id"], kind, title_id, season, episode, category)).fetchone()
        if same:
            if note:
                c.execute("UPDATE problems SET note=? WHERE id=?", (note, same["id"]))
            return {"status": "already_reported", "id": same["id"]}
        if user.get("role") != "admin":
            n = c.execute("SELECT COUNT(*) FROM problems WHERE status='open' AND user_id=?",
                          (user["id"],)).fetchone()[0]
            if n >= MAX_OPEN_PER_USER:
                raise ProblemError("You have a lot of reports open already. Give the admin a chance "
                                   "to look at those first.", 429)
        pid = c.execute(
            "INSERT INTO problems (ts, user_id, user, kind, title_id, season, episode, category, note) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (_now(), user["id"], user.get("username"), kind, title_id, season, episode, category, note)).lastrowid
    try:
        from . import webpush
        webpush.notify_async(webpush.notify_admins, "Problem reported",
                             f"{user.get('username')}: {t['label']} — {CATEGORIES[category].lower()}",
                             url="/#/problems", tag=f"problem-{pid}", except_user=user["id"])
    except Exception as e:                       # noqa: BLE001 - a push must never fail a report
        log.debug("problem push failed: %s", e)
    return {"status": "reported", "id": pid}


def open_count() -> int:
    with db.connect() as c:
        ensure_schema(c)
        return c.execute("SELECT COUNT(*) FROM problems WHERE status='open'").fetchone()[0]


def _get(pid: int) -> dict | None:
    with db.connect() as c:
        ensure_schema(c)
        r = c.execute("SELECT * FROM problems WHERE id=?", (pid,)).fetchone()
    return dict(r) if r else None


def list_for(user: dict) -> list[dict]:
    """Admins: every report, open ones first. Members: their own."""
    admin = user.get("role") == "admin"
    with db.connect() as c:
        ensure_schema(c)
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM problems " + ("" if admin else "WHERE user_id=? ") +
            "ORDER BY (status='open') DESC, id DESC LIMIT 300", () if admin else (user["id"],))]
    from . import subtitles
    subs_on = bool(subtitles.config().get("api_key"))
    out = []
    for r in rows:
        t = _target(r["kind"], r["title_id"], r["season"], r["episode"]) or {}
        item = {"id": r["id"], "ts": r["ts"], "kind": r["kind"], "title_id": r["title_id"],
                "season": r["season"], "episode": r["episode"], "category": r["category"],
                "category_label": CATEGORIES.get(r["category"], r["category"]), "note": r["note"] or "",
                "status": r["status"], "closed_ts": r["closed_ts"], "resolution": r["resolution"] or "",
                "label": t.get("label") or "(no longer in Faucet)", "poster": t.get("poster")}
        if admin:
            item["user"] = r["user"]
            item["closed_by"] = r["closed_by"]
            if r["status"] == "open":
                have = bool(t.get("path"))
                item["file"] = Path(t["path"]).name if have else None
                item["release"] = _release(t["path"]) if have else None
                item["fixes"] = (["regrab"] if have else []) + (["subtitle"] if have and subs_on else [])
        out.append(item)
    return out


def _release(path: str | None) -> str | None:
    if not path:
        return None
    with db.connect() as c:
        r = c.execute("SELECT release FROM library_files WHERE path=?", (path,)).fetchone()
    return r["release"] if r and r["release"] else None


# ── closing ─────────────────────────────────────────────────────────────────

def close(pid: int, admin: dict, status: str, resolution: str = "") -> dict:
    if status not in ("fixed", "dismissed"):
        raise ProblemError("Unknown status.")
    p = _get(pid)
    if not p:
        raise ProblemError("Report not found.", 404)
    if p["status"] != "open":
        return {"status": p["status"]}
    resolution = " ".join((resolution or "").split())[:NOTE_MAX]
    with db.connect() as c:
        c.execute("UPDATE problems SET status=?, closed_ts=?, closed_by=?, resolution=? WHERE id=?",
                  (status, _now(), admin.get("username"), resolution, pid))
    if p["user_id"] and p["user_id"] != admin.get("id"):
        t = _target(p["kind"], p["title_id"], p["season"], p["episode"]) or {}
        try:
            from . import webpush
            webpush.notify_async(
                webpush.notify_user, p["user_id"],
                "Your report was looked at" if status == "dismissed" else "Fix on the way",
                f"{t.get('label') or 'Your report'}: {resolution or ('closed' if status == 'dismissed' else 'fixed')}",
                url="/#/problems", tag=f"problem-{pid}")
        except Exception as e:                   # noqa: BLE001
            log.debug("problem push failed: %s", e)
    return {"status": status}


def reopen(pid: int) -> dict:
    with db.connect() as c:
        ensure_schema(c)
        n = c.execute("UPDATE problems SET status='open', closed_ts=NULL, closed_by=NULL, resolution=NULL "
                      "WHERE id=? AND status!='open'", (pid,)).rowcount
    if not n:
        raise ProblemError("Report not found, or already open.", 404)
    return {"status": "open"}


def delete(pid: int, user: dict) -> bool:
    """Admins delete any report; a member can withdraw their own open one."""
    with db.connect() as c:
        ensure_schema(c)
        if user.get("role") == "admin":
            return c.execute("DELETE FROM problems WHERE id=?", (pid,)).rowcount > 0
        return c.execute("DELETE FROM problems WHERE id=? AND user_id=? AND status='open'",
                         (pid, user["id"])).rowcount > 0


# ── one-click fixes ─────────────────────────────────────────────────────────

def fix_regrab(pid: int, admin: dict, hunt: bool = True) -> dict:
    """Park the reported file and want the title again, so the hunter picks a
    different release. The file is moved, never deleted."""
    p = _get(pid)
    if not p or p["status"] != "open":
        raise ProblemError("Report not found, or already closed.", 404)
    t = _target(p["kind"], p["title_id"], p["season"], p["episode"])
    if not t or not t["path"]:
        raise ProblemError("The file is already gone. Close the report instead.")
    from . import library
    path = Path(t["path"])
    release = _release(t["path"])
    try:
        anchor = library._anchor(path)
        base = library._parking(anchor)
        if base is None or not path.exists():
            raise OSError("file or parking folder unavailable")
        library._park(path, anchor, base)
    except (OSError, ValueError) as e:
        log.warning("couldn't park %s: %s", path, e)
        raise ProblemError("Couldn't move the file out of the library (is the NAS mounted?).", 502) from None
    if release:
        db.mark_grabbed(release, None)           # never pick this exact release again
    from .series import GRAB_RETRY_HOURS
    from . import wants
    with db.connect() as c:
        if p["kind"] == "movie":
            c.execute("DELETE FROM library_movies WHERE id=?", (t["lib_id"],))
            c.execute("UPDATE movies SET status='wanted', monitored=1 WHERE id=?", (p["title_id"],))
            c.execute("DELETE FROM wanted WHERE kind='movie' AND series_id=?", (p["title_id"],))
        else:
            c.execute("DELETE FROM library_episodes WHERE id=?", (t["lib_id"],))
            c.execute("DELETE FROM wanted WHERE kind='episode' AND series_id=? AND season=? AND episode=?",
                      (p["title_id"], p["season"], p["episode"]))
        c.execute("DELETE FROM library_files WHERE path=?", (t["path"],))
    # wanted directly rather than through reconcile: a show set to "future
    # only" or limited to other seasons must still get this one back
    if p["kind"] == "movie":
        m = _get_row("movies", p["title_id"])
        wants.upsert("movie", p["title_id"], None, None,
                     f"{m['title']} {m['year']}" if m.get("year") else m["title"], "missing", GRAB_RETRY_HOURS)
    else:
        with db.connect() as c:
            ep = c.execute("SELECT title FROM series_episodes WHERE series_id=? AND season=? AND episode=?",
                           (p["title_id"], p["season"], p["episode"])).fetchone()
        wants.upsert("episode", p["title_id"], p["season"], p["episode"],
                     (ep["title"] if ep and ep["title"] else t["label"]), "missing", GRAB_RETRY_HOURS)
    from .hook import record
    record("retired", t["label"], f"reported ({CATEGORIES.get(p['category'], p['category']).lower()}); "
           "file moved to _superseded/, getting another copy", t["size"])
    try:
        from . import plex
        if plex.enabled():
            plex.scan_files([t["path"]])
    except Exception as e:                       # noqa: BLE001
        log.debug("Plex scan after re-grab failed: %s", e)
    if hunt and p["kind"] == "episode":
        def go():
            try:
                from . import scheduler
                scheduler.hunt_wanted(series_filter=p["title_id"], max_override=1)
            except Exception as e:               # noqa: BLE001 - the next scheduled hunt picks it up
                log.debug("hunt after re-grab failed: %s", e)
        threading.Thread(target=go, name="problem-hunt", daemon=True).start()
    close(pid, admin, "fixed", "Getting a different copy.")
    return {"status": "fixed", "blocklisted": release}


def _get_row(table: str, rid: int) -> dict:
    with db.connect() as c:
        r = c.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()    # table is a literal above
    return dict(r) if r else {}


def fix_subtitle(pid: int, admin: dict) -> dict:
    """Swap the subtitle beside the reported file for the next-best one."""
    p = _get(pid)
    if not p or p["status"] != "open":
        raise ProblemError("Report not found, or already closed.", 404)
    t = _target(p["kind"], p["title_id"], p["season"], p["episode"])
    if not t or not t["path"]:
        raise ProblemError("The file is gone. Close the report instead.")
    if not t.get("tmdb_id"):
        raise ProblemError("This title isn't matched to TMDb, so subtitles can't be looked up.")
    from . import subtitles
    try:
        got = subtitles.replace(Path(t["path"]), p["kind"], t["tmdb_id"], p["season"], p["episode"])
    except subtitles.QuotaReached as e:
        from datetime import timedelta
        db.set_setting("_subtitles_quota_until", subtitles._local(e.until) if getattr(e, "until", None)
                       else (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds"))
        raise ProblemError("Today's OpenSubtitles downloads are used up. Try again after the reset.", 429) from None
    except subtitles.SubtitleError as e:
        raise ProblemError(str(e), 502) from None
    except OSError as e:
        raise ProblemError(f"Couldn't save the subtitle: {e.strerror or e}", 502) from None
    if not got:
        raise ProblemError("OpenSubtitles has no other subtitle for this one.", 404)
    close(pid, admin, "fixed", f"Swapped in a different subtitle ({', '.join(got)}).")
    return {"status": "fixed", "langs": got}
