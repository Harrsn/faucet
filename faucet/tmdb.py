"""TMDb metadata — search movies/TV by title, fetch posters and details.

Turns Faucet from a release-string search box into a media app: users search
"Dune", pick the right title from poster results, and Faucet builds the indexer
query from the canonical title + year. Results are cached in the DB to stay well
under TMDb rate limits and keep the UI snappy.

A TMDb API key (free) is required; set it via the settings editor or TMDB_API_KEY.
Without a key, title search is simply disabled and Faucet falls back to raw
indexer search — so this is purely additive.
"""
from __future__ import annotations

import os
import time
from typing import Optional

import requests

from . import db

_BASE = "https://api.themoviedb.org/3"
_IMG = "https://image.tmdb.org/t/p/w342"
_IMG_WIDE = "https://image.tmdb.org/t/p/w1280"   # backdrops (hero banners)
_CACHE_TTL = 60 * 60 * 24  # 24h


def api_key() -> str:
    # DB setting wins (set via UI), else env.
    return db.get_setting("tmdb_key") or os.environ.get("TMDB_API_KEY", "")


def enabled() -> bool:
    return bool(api_key())


def _get(path: str, params: dict) -> dict:
    params = {**params, "api_key": api_key()}
    r = requests.get(f"{_BASE}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def _cache_get(key: str):
    row = db.get_setting(f"_tmdbcache:{key}")
    if row and isinstance(row, dict) and row.get("exp", 0) > time.time():
        return row.get("data")
    return None


def _cache_put(key: str, data):
    db.set_setting(f"_tmdbcache:{key}", {"exp": time.time() + _CACHE_TTL, "data": data})


def _poster(path: Optional[str]) -> Optional[str]:
    return f"{_IMG}{path}" if path else None


def _backdrop(path: Optional[str]) -> Optional[str]:
    """Backdrops render full-width in the detail hero — w342 looks like mud."""
    return f"{_IMG_WIDE}{path}" if path else None


def search(query: str, kind: str = "multi") -> list[dict]:
    """Search TMDb. kind: multi | movie | tv. Returns normalized records."""
    if not enabled() or not query.strip():
        return []
    ck = f"search:{kind}:{query.lower()}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached

    path = {"movie": "/search/movie", "tv": "/search/tv"}.get(kind, "/search/multi")
    try:
        data = _get(path, {"query": query})
    except requests.RequestException:
        return []

    out = []
    for r in data.get("results", []):
        media = r.get("media_type") or kind
        if media not in ("movie", "tv"):
            continue
        title = r.get("title") or r.get("name") or ""
        date = r.get("release_date") or r.get("first_air_date") or ""
        year = int(date[:4]) if date[:4].isdigit() else None
        out.append({
            "tmdb_id": r.get("id"),
            "media_type": media,
            "title": title,
            "year": year,
            "overview": (r.get("overview") or "")[:280],
            "poster": _poster(r.get("poster_path")),
            "rating": round(r.get("vote_average", 0), 1),
            # the query Faucet will run against indexers for this title
            "search_query": f"{title} {year}".strip() if year else title,
        })
    # popularity-ish: TMDb already returns by relevance; keep order
    _cache_put(ck, out)
    return out


_DISCOVER_TTL = 60 * 60 * 6   # 6h — trending lists move slowly


def discover(kind: str = "tv", list_name: str = "trending") -> list[dict]:
    """Browsable poster walls: trending | popular | top_rated (tv+movie),
    upcoming | now_playing (movie only). Normalized like search(); cached."""
    if not enabled():
        return []
    kind = "movie" if kind == "movie" else "tv"
    paths = {
        "trending": f"/trending/{kind}/week",
        "popular": f"/{kind}/popular",
        "top_rated": f"/{kind}/top_rated",
        "upcoming": "/movie/upcoming",
        "now_playing": "/movie/now_playing",
    }
    path = paths.get(list_name)
    if path is None or (list_name in ("upcoming", "now_playing") and kind != "movie"):
        return []
    ck = f"discover:{kind}:{list_name}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        data = _get(path, {})
    except requests.RequestException:
        return []
    out = []
    for r in data.get("results", []):
        title = r.get("title") or r.get("name") or ""
        date = r.get("release_date") or r.get("first_air_date") or ""
        year = int(date[:4]) if date[:4].isdigit() else None
        out.append({
            "tmdb_id": r.get("id"), "media_type": kind, "title": title,
            "year": year, "overview": (r.get("overview") or "")[:280],
            "poster": _poster(r.get("poster_path")),
            "rating": round(r.get("vote_average", 0), 1),
            "date": date,
        })
    db.set_setting(f"_tmdbcache:{ck}",
                   {"exp": time.time() + _DISCOVER_TTL, "data": out})
    return out


def season_episodes(tmdb_id: int, season_no: int, fresh: bool = False) -> list[dict] | None:
    """One season's canonical episodes, or None when TMDb couldn't be read.

    None and [] are different answers: [] means TMDb has the season with no
    episodes yet, None means we don't know. Callers that prune episodes TMDb
    no longer lists must only do so on a real answer. `fresh` skips the cache
    read (the result is still cached) so a scheduled refresh sees new
    episodes and air dates the same day TMDb does."""
    if not enabled():
        return None
    ck = f"season:{tmdb_id}:{season_no}"
    if not fresh:
        cached = _cache_get(ck)
        # cached before episode stills were kept: refetch once to fill them
        if cached is not None and all("still" in e for e in cached):
            return cached
    try:
        data = _get(f"/tv/{tmdb_id}/season/{season_no}", {})
    except (requests.RequestException, ValueError):
        return None
    season_eps = []
    for ep in data.get("episodes", []):
        if ep.get("episode_number") is None:
            continue
        season_eps.append({
            "season": ep.get("season_number", season_no),
            "episode": ep.get("episode_number"),
            "title": ep.get("name", ""),
            "air_date": ep.get("air_date") or "",
            "still": f"https://image.tmdb.org/t/p/w300{ep['still_path']}"
                     if ep.get("still_path") else None,
        })
    _cache_put(ck, season_eps)
    return season_eps


def episodes(tmdb_id: int, total_seasons: int, fresh: bool = False) -> list[dict]:
    """Fetch the full canonical episode list across all seasons.
    Returns [{season, episode, title, air_date}] — the 'what should exist'
    data reconciliation diffs against the library. Cached per season; seasons
    TMDb couldn't serve are skipped."""
    out = []
    for season_no in range(1, (total_seasons or 0) + 1):
        out.extend(season_episodes(tmdb_id, season_no, fresh=fresh) or [])
    return out


def cached_details(tmdb_id: int, media_type: str) -> dict:
    """Details from the cache only ({} when not cached) — for list pages."""
    return _cache_get(f"details2:{media_type}:{tmdb_id}") or {}


def cached_season(tmdb_id: int, season_no: int) -> list[dict] | None:
    """A season from the cache only (no network): for page renders that
    shouldn't wait on TMDb. None when not cached or cached without stills."""
    cached = _cache_get(f"season:{tmdb_id}:{season_no}")
    if cached is not None and all("still" in e for e in cached):
        return cached
    return None


def external_ids(tmdb_id: int, media_type: str) -> dict:
    """{'imdb_id': 'tt…', 'tvdb_id': 123} for a title, {} when unknown.
    Torznab indexers that support ID search match on these exactly instead
    of on the title. Cached 30 days (they don't change)."""
    if not enabled() or not tmdb_id:
        return {}
    kind = "movie" if media_type == "movie" else "tv"
    ck = f"extids:{kind}:{tmdb_id}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        d = _get(f"/{kind}/{tmdb_id}/external_ids", {})
    except (requests.RequestException, ValueError):
        return {}
    out = {k: d.get(k) for k in ("imdb_id", "tvdb_id") if d.get(k)}
    db.set_setting(f"_tmdbcache:{ck}", {"exp": time.time() + 30 * 86400, "data": out})
    return out


def collection_of(tmdb_id: int) -> dict:
    """The collection a movie belongs to: {"id", "name"}, or {} when it isn't
    part of one (or TMDb is off or unreachable). Cached like everything else,
    including the "no collection" answer."""
    if not enabled():
        return {}
    ck = f"moviecoll:{int(tmdb_id)}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        d = _get(f"/movie/{int(tmdb_id)}", {})
    except requests.RequestException:
        return {}
    b = d.get("belongs_to_collection") or {}
    out = {"id": b["id"], "name": b.get("name") or ""} if b.get("id") else {}
    _cache_put(ck, out)
    return out


def collection(collection_id: int) -> dict:
    """A TMDb collection and its movies in release order (unreleased last):
    {"id", "name", "overview", "poster", "parts": [{tmdb_id, title, year,
    poster, released}]}. {} when unknown."""
    if not enabled():
        return {}
    ck = f"collection:{int(collection_id)}"
    cached = _cache_get(ck)
    if cached is not None:
        return cached
    try:
        d = _get(f"/collection/{int(collection_id)}", {})
    except requests.RequestException:
        return {}
    parts = []
    for p in d.get("parts") or []:
        date = p.get("release_date") or ""
        if not p.get("id") or not (p.get("title") or p.get("name")):
            continue
        parts.append({"tmdb_id": p["id"], "title": p.get("title") or p.get("name"),
                      "year": int(date[:4]) if date[:4].isdigit() else None,
                      "poster": _poster(p.get("poster_path")), "released": date or None})
    parts.sort(key=lambda p: p["released"] or "9999")
    out = {"id": int(collection_id), "name": d.get("name") or "", "overview": d.get("overview") or "",
           "poster": _poster(d.get("poster_path")), "parts": parts}
    _cache_put(ck, out)
    return out


def details(tmdb_id: int, media_type: str, fresh: bool = False) -> dict:
    if not enabled():
        return {}
    # v2 cache key: busts pre-1.3 cached entries whose backdrop was low-res
    ck = f"details2:{media_type}:{tmdb_id}"
    if not fresh:
        cached = _cache_get(ck)
        if cached is not None:
            return cached
    path = f"/{'movie' if media_type=='movie' else 'tv'}/{tmdb_id}"
    try:
        d = _get(path, {})
    except requests.RequestException:
        return {}
    if media_type == "movie":
        # the same response says which collection it's in: save collection_of a call
        b = d.get("belongs_to_collection") or {}
        _cache_put(f"moviecoll:{int(tmdb_id)}",
                   {"id": b["id"], "name": b.get("name") or ""} if b.get("id") else {})
    title = d.get("title") or d.get("name") or ""
    date = d.get("release_date") or d.get("first_air_date") or ""
    out = {
        "tmdb_id": tmdb_id, "media_type": media_type, "title": title,
        "year": int(date[:4]) if date[:4].isdigit() else None,
        "overview": d.get("overview", ""),
        "poster": _poster(d.get("poster_path")),
        "backdrop": _backdrop(d.get("backdrop_path")),
        "rating": round(d.get("vote_average", 0), 1),
        "genres": [g["name"] for g in d.get("genres", [])],
        "seasons": d.get("number_of_seasons"),
        # TV only: 'Returning Series' | 'Ended' | 'Canceled' | ... (drives how
        # often the episode list is re-pulled)
        "status": d.get("status"),
        "runtime": d.get("runtime"),
    }
    _cache_put(ck, out)
    return out
