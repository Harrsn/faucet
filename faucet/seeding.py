"""Seed before removing.

"Remove torrents once sorted" (REMOVE_ON_COMPLETE) used to mean the moment a
download was filed: nothing was ever seeded. With a goal set, a sorted
torrent is held instead and removed, with its data, once it reaches

    SEED_RATIO   an upload ratio (0 = no ratio goal), or
    SEED_HOURS   this many hours of seeding (0 = no time goal),

whichever comes first. Both 0 (the default) is the old behaviour.

While a goal is set the sorter never *moves* a release into the library,
whatever MEDIASORT_MODE says: it hardlinks where the filesystem allows and
copies otherwise, so the torrent keeps its data to seed from. A copy costs
the release's size again until the goal is met.

Only cleanly sorted downloads are held. Anything quarantined or flagged as
suspicious is removed at once, as before.

The hook holds a torrent (`hold`); the sweep adopts one the hook missed
(`adopt`); the scheduler removes those that are done (`reap`) every tick.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime

from . import db

log = logging.getLogger("faucet.seeding")


def _truthy(key: str) -> bool:
    return os.environ.get(key, "0").strip().lower() in ("1", "true", "yes", "on")


def goal() -> tuple[float, float]:
    """(ratio, hours); 0 = that goal isn't set."""
    def num(key):
        try:
            return max(0.0, float(os.environ.get(key, "0") or 0))
        except ValueError:
            return 0.0
    return num("SEED_RATIO"), num("SEED_HOURS")


def active() -> bool:
    """Are sorted torrents kept to seed before removal?"""
    return _truthy("REMOVE_ON_COMPLETE") and any(goal())


def describe() -> str:
    ratio, hours = goal()
    parts = ([f"a ratio of {ratio:g}"] if ratio else []) + ([f"{hours:g} h"] if hours else [])
    return " or ".join(parts)


def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS seeding ("
              "  client_id TEXT PRIMARY KEY,"       # the download client's id / hash
              "  name      TEXT,"
              "  since_ts  TEXT NOT NULL)")


def hold(client_id: str, name: str) -> None:
    """Start counting a sorted torrent toward the goal (idempotent)."""
    with db.connect() as c:
        ensure_schema(c)
        c.execute("INSERT OR IGNORE INTO seeding (client_id, name, since_ts) VALUES (?,?,?)",
                  (str(client_id), name, datetime.now().isoformat(timespec="seconds")))


def held() -> list[dict]:
    with db.connect() as c:
        ensure_schema(c)
        return [dict(r) for r in c.execute("SELECT * FROM seeding ORDER BY since_ts")]


def names() -> set[str]:
    return {r["name"] for r in held() if r["name"]}


def _client():
    from .clients import make_client
    from .config import config
    return make_client(config.client_kind, config.client_url, config.client_user,
                       config.client_pass, config.request_timeout)


def adopt(name: str, client=None) -> bool:
    """The sweep filed a release the hook never saw: find its finished torrent
    by name and hold it, so it is removed at the goal like any other."""
    if not active():
        return False
    try:
        for t in (client or _client()).list_transfers():
            if t.name == name and t.done:
                hold(t.id, t.name)
                return True
    except Exception as e:                       # noqa: BLE001 - the client may be down
        log.warning("couldn't look up %r in the download client: %s", name, e)
    return False


def reap(client=None) -> list[str]:
    """Remove held torrents that have met the goal; the names removed.

    A torrent the client no longer has is forgotten. If the goal was cleared
    while torrents were held, they are removed now (that is what "remove once
    sorted" with no goal means); if removal itself was switched off, they are
    simply left in the client."""
    rows = held()
    if not rows:
        return []
    from .hook import record
    if not _truthy("REMOVE_ON_COMPLETE"):
        with db.connect() as c:
            c.execute("DELETE FROM seeding")
        return []
    client = client or _client()
    live = {str(t.id): t for t in client.list_transfers()}
    ratio, hours = goal()
    now, removed = datetime.now(), []
    for r in rows:
        t = live.get(r["client_id"])
        why = None
        if t is None:
            why = ""                             # gone from the client already
        elif not (ratio or hours):
            why = "seeding goal cleared"
        elif ratio and (t.ratio or 0) >= ratio:
            why = f"seeded to a ratio of {t.ratio:g}"
        else:
            try:
                age_h = (now - datetime.fromisoformat(r["since_ts"])).total_seconds() / 3600
            except ValueError:
                age_h = 0.0
            if hours and age_h >= hours:
                why = f"seeded for {age_h:.0f} h (ratio {t.ratio or 0:g})"
        if why is None:
            continue
        if t is not None:
            try:
                client.remove(r["client_id"], True)
            except Exception as e:               # noqa: BLE001 - try again next tick
                log.warning("couldn't remove %s after seeding: %s", r["name"], e)
                continue
            record("removed", r["name"] or r["client_id"], f"removed from client ({why})")
            removed.append(r["name"] or r["client_id"])
        with db.connect() as c:
            c.execute("DELETE FROM seeding WHERE client_id=?", (r["client_id"],))
    return removed
