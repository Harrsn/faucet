"""Plex watchlist → Faucet.

Bookmark a title in any Plex app ("Add to Watchlist") and Faucet monitors
it, exactly as if it had been added here. Off until switched on (Settings →
Integrations → Plex); while on, the list is read every scheduler tick.

  * It is the watchlist of the Plex account the token belongs to. Nobody
    else's is visible.
  * A title is acted on once. If it's later removed from Faucet while still
    on the watchlist, it is not added again (plex_watchlist remembers what
    has been seen).
  * At most WATCHLIST_MAX_PER_SYNC (10) titles are added per pass, so a long
    existing watchlist arrives over a few ticks instead of all at once.
  * Titles are matched by TMDb id: from the list itself when Plex includes
    it, else from the item's own metadata, else by a TMDb search on title
    and year. Anything that can't be matched is counted and left alone.

The watchlist lives on plex.tv (discover.provider.plex.tv), not on the Plex
server, so this needs outbound internet from Faucet.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime

from . import db, plex

log = logging.getLogger("faucet.watchlist")

DISCOVER = "https://discover.provider.plex.tv"
SETTING = "plex_watchlist"
PAGE = 100
MAX_ITEMS = 1000


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except ValueError:
        return default


def enabled() -> bool:
    return plex.enabled() and str(db.get_setting(SETTING, "0")) == "1"


def set_enabled(on: bool) -> None:
    db.set_setting(SETTING, "1" if on else "0")


def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS plex_watchlist ("
              "  kind       TEXT NOT NULL,"             # tv | movie
              "  tmdb_id    INTEGER NOT NULL,"
              "  title      TEXT,"
              "  first_seen TEXT,"
              "  added      INTEGER NOT NULL DEFAULT 0,"   # 1 = Faucet started monitoring it
              "  PRIMARY KEY (kind, tmdb_id))")


def _discover(path: str) -> dict:
    return plex._get(path, url=DISCOVER, timeout=20)


def fetch() -> list[dict]:
    """The watchlist as Plex returns it (raw items), every page."""
    out, start = [], 0
    while len(out) < MAX_ITEMS:
        mc = _discover(f"/library/sections/watchlist/all?includeGuids=1"
                       f"&X-Plex-Container-Start={start}&X-Plex-Container-Size={PAGE}")
        items = mc.get("Metadata") or []
        out += items
        total = int(mc.get("totalSize") or mc.get("size") or len(items))
        start += len(items)
        if not items or start >= total:
            break
    return out


def _resolve(item: dict, kind: str) -> int | None:
    """An item's TMDb id, by the cheapest route that works."""
    tid = plex._tmdb(item)
    if tid:
        return tid
    key = item.get("ratingKey")
    if key:
        try:
            meta = (_discover(f"/library/metadata/{key}").get("Metadata") or [{}])[0]
            tid = plex._tmdb(meta)
            if tid:
                return tid
        except plex.PlexError as e:
            log.debug("no metadata for watchlist item %s: %s", key, e)
    from . import tmdb
    title, year = item.get("title") or "", item.get("year")
    for r in tmdb.search(title, kind) if title else []:
        if (r.get("title") or "").strip().lower() == title.strip().lower() and \
                (not year or not r.get("year") or abs(int(r["year"]) - int(year)) <= 1):
            return r.get("tmdb_id")
    return None


def sync() -> dict:
    """Read the watchlist and start monitoring what's new on it.
    {"seen", "added": [titles], "already", "unmatched", "waiting"}; raises
    PlexError when the list can't be read."""
    from . import movies as movies_mod, series as series_mod, tmdb
    from .hook import record
    items = fetch()
    cap = max(1, _int("WATCHLIST_MAX_PER_SYNC", 10))
    now = datetime.now().isoformat(timespec="seconds")
    out = {"seen": len(items), "added": [], "already": 0, "unmatched": 0, "waiting": 0}
    with db.connect() as c:
        ensure_schema(c)
        known = {(r["kind"], r["tmdb_id"]) for r in c.execute("SELECT kind, tmdb_id FROM plex_watchlist")}
        have_tv = {r["tmdb_id"] for r in c.execute("SELECT tmdb_id FROM series WHERE tmdb_id IS NOT NULL")}
        have_mv = {r["tmdb_id"] for r in c.execute("SELECT tmdb_id FROM movies WHERE tmdb_id IS NOT NULL")}
    for item in items:
        kind = {"show": "tv", "movie": "movie"}.get(item.get("type"))
        if not kind:
            continue
        tid = _resolve(item, kind)
        if not tid:
            out["unmatched"] += 1
            continue
        if (kind, tid) in known:
            out["already"] += 1
            continue
        here = tid in (have_tv if kind == "tv" else have_mv)
        if not here and len(out["added"]) >= cap:
            out["waiting"] += 1                  # next pass
            continue
        title = item.get("title") or ""
        if not here:
            d = tmdb.details(tid, kind) or {}
            title = d.get("title") or title
            try:
                add = series_mod.add_series if kind == "tv" else movies_mod.add_movie
                add(tid, title, d.get("year") or item.get("year"), d.get("poster"), None)
            except Exception as e:               # noqa: BLE001 - one bad title mustn't stop the rest
                log.warning("couldn't add %r from the watchlist: %s", title, e)
                continue
            out["added"].append(title)
            record("watchlist", title, "added from your Plex watchlist")
        else:
            out["already"] += 1
        with db.connect() as c:
            c.execute("INSERT OR IGNORE INTO plex_watchlist (kind, tmdb_id, title, first_seen, added) "
                      "VALUES (?,?,?,?,?)", (kind, tid, title, now, 0 if here else 1))
        known.add((kind, tid))
    db.set_setting("_plex_watchlist_sync", {"ts": now, "seen": out["seen"], "added": len(out["added"]),
                                            "unmatched": out["unmatched"], "waiting": out["waiting"],
                                            "error": None})
    return out


def status() -> dict:
    last = db.get_setting("_plex_watchlist_sync")
    return {"on": str(db.get_setting(SETTING, "0")) == "1", "last": last if isinstance(last, dict) else None}


def run() -> None:
    """The scheduler's entry point: sync if switched on; a failure is kept
    for Settings to show, never raised."""
    if not enabled():
        return
    try:
        out = sync()
        if out["added"]:
            log.info("Watchlist: now monitoring %s", ", ".join(out["added"]))
    except Exception as e:                       # noqa: BLE001
        log.warning("Plex watchlist sync failed: %s", e)
        last = db.get_setting("_plex_watchlist_sync")
        last = last if isinstance(last, dict) else {}
        db.set_setting("_plex_watchlist_sync", {**last, "error": str(e)[:200],
                                                "error_ts": datetime.now().isoformat(timespec="seconds")})
