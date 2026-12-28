"""Subtitles from OpenSubtitles.

For library files that have no subtitle beside them in a wanted language,
fetch one and save it as '<video name>.<lang>.srt', which Plex and every
other player pick up as an external subtitle.

Deliberately gentle, because OpenSubtitles meters downloads per day (a
handful without an account, more with one):
  * a few files per scheduler tick (SUBTITLE_MAX_PER_RUN, default 3),
    newest files first;
  * when the service says the day's quota is spent, nothing more is tried
    until the reset time it gives;
  * a file with nothing available is retried a week later, three times at
    most; a file that already has a subtitle beside it is never asked about.

Faucet can't see subtitle tracks *inside* a video file (that would need
ffprobe), so a file with embedded subtitles still gets an external one.

Settings live in the settings table (not the environment): the API key and
the optional account password are write-only through the API.

API: https://api.opensubtitles.com/api/v1 — Api-Key and a descriptive
User-Agent on every call; GET /subtitles to search, POST /download for a
short-lived link to the file.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import __version__, db

log = logging.getLogger("faucet.subtitles")

API = "https://api.opensubtitles.com/api/v1"
SETTING = "_subtitles"
SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"}
MAX_BYTES = 2 * 1024 * 1024
RETRY_DAYS, MAX_TRIES = 7, 3
_TIMEOUT = 20
# names release groups use in place of a code (Subs/2_English.srt -> '.English')
_NAMES = {"en": ("english", "eng"), "es": ("spanish", "spa", "espanol"), "fr": ("french", "fre", "fra"),
          "de": ("german", "ger", "deu"), "it": ("italian", "ita"), "pt": ("portuguese", "por"),
          "nl": ("dutch", "nld", "dut"), "ja": ("japanese", "jpn"), "ko": ("korean", "kor")}


class SubtitleError(Exception):
    pass


class QuotaReached(SubtitleError):
    def __init__(self, until: str | None):
        super().__init__("download quota reached")
        self.until = until


def _int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, str(default)))
    except ValueError:
        return default


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── settings ────────────────────────────────────────────────────────────────

def config() -> dict:
    c = db.get_setting(SETTING)
    c = c if isinstance(c, dict) else {}
    langs = [x for x in (c.get("langs") or ["en"]) if isinstance(x, str)] or ["en"]
    return {"on": bool(c.get("on")), "api_key": c.get("api_key") or "", "username": c.get("username") or "",
            "password": c.get("password") or "", "langs": langs}


def save(on: bool | None = None, api_key: str | None = None, username: str | None = None,
         password: str | None = None, langs: list[str] | None = None) -> None:
    """Update what was given; None leaves a value as it is."""
    c = config()
    if on is not None:
        c["on"] = bool(on)
    if api_key:
        c["api_key"] = api_key.strip()
    if username is not None:
        if username.strip() != c["username"]:
            c["password"] = ""                   # a new account needs its own password
        c["username"] = username.strip()
    if password:
        c["password"] = password
    if langs is not None:
        clean = []
        for x in langs:
            x = (x or "").strip().lower()
            if not (2 <= len(x) <= 5 and x.replace("-", "").isalpha()):
                raise ValueError(f"'{x}' isn't a language code (use codes like en, es, pt-br).")
            if x not in clean:
                clean.append(x)
        if not 1 <= len(clean) <= 5:
            raise ValueError("Choose between 1 and 5 languages.")
        c["langs"] = clean
    db.set_setting(SETTING, c)
    db.set_setting("_subtitles_token", None)     # credentials may have changed


def enabled() -> bool:
    c = config()
    return c["on"] and bool(c["api_key"])


def status() -> dict:
    c = config()
    last = db.get_setting("_subtitles_last")
    return {"on": c["on"], "key_set": bool(c["api_key"]), "username": c["username"],
            "password_set": bool(c["password"]), "langs": c["langs"],
            "quota_until": _quota_until(), "last": last if isinstance(last, dict) else None}


def _quota_until() -> str | None:
    until = db.get_setting("_subtitles_quota_until")
    return until if isinstance(until, str) and until > _now() else None


# ── OpenSubtitles ───────────────────────────────────────────────────────────

def _headers(cfg: dict, token: str | None = None) -> dict:
    h = {"Api-Key": cfg["api_key"], "User-Agent": f"Faucet v{__version__}", "Accept": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _call(method: str, path: str, cfg: dict, token: str | None = None, **kw):
    try:
        r = requests.request(method, API + path, headers=_headers(cfg, token), timeout=_TIMEOUT, **kw)
    except requests.RequestException as e:
        raise SubtitleError(f"can't reach OpenSubtitles: {type(e).__name__}") from None
    if r.status_code in (401, 403):
        raise SubtitleError("OpenSubtitles refused the API key or the account details")
    if r.status_code == 406:                     # the day's downloads are used up
        try:
            until = r.json().get("reset_time_utc")
        except ValueError:
            until = None
        raise QuotaReached(until)
    if r.status_code == 429:
        raise SubtitleError("OpenSubtitles is rate-limiting; trying again later")
    if r.status_code >= 400:
        raise SubtitleError(f"OpenSubtitles answered {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise SubtitleError("OpenSubtitles sent something that isn't JSON") from None


def _token(cfg: dict) -> str | None:
    """A login token when an account is configured (a bigger daily quota);
    None for key-only use. Cached for 12 hours."""
    if not (cfg["username"] and cfg["password"]):
        return None
    cached = db.get_setting("_subtitles_token")
    if isinstance(cached, dict) and cached.get("exp", 0) > time.time():
        return cached.get("token")
    d = _call("POST", "/login", cfg, json={"username": cfg["username"], "password": cfg["password"]})
    token = d.get("token")
    if token:
        db.set_setting("_subtitles_token", {"token": token, "exp": time.time() + 12 * 3600})
    return token


def test(cfg: dict | None = None) -> dict:
    """Check the key (and the account, if one is set) with one cheap search."""
    cfg = cfg or config()
    if not cfg["api_key"]:
        return {"ok": False, "msg": "No API key yet."}
    try:
        token = _token(cfg)
        d = _call("GET", "/subtitles", cfg, token, params={"languages": "en", "tmdb_id": 603})
    except SubtitleError as e:
        return {"ok": False, "msg": str(e)}
    return {"ok": True, "msg": f"Connected{' as ' + cfg['username'] if token else ' (no account: the smaller daily quota)'}"
                               f" · {d.get('total_count', 0)} results for a test search"}


def _ranked(results: list[dict]) -> list[int]:
    """File ids, most trustworthy first: human-made before machine, not
    hearing-impaired before hearing-impaired, then most downloaded."""
    scored = []
    for r in results:
        a = r.get("attributes") or {}
        files = a.get("files") or []
        if not files or not files[0].get("file_id"):
            continue
        scored.append(((bool(a.get("ai_translated")) or bool(a.get("machine_translated")),
                        bool(a.get("hearing_impaired")), -int(a.get("download_count") or 0)),
                       files[0]["file_id"]))
    return [fid for _, fid in sorted(scored)]


def _best(results: list[dict]) -> int | None:
    ranked = _ranked(results)
    return ranked[0] if ranked else None


def find(kind: str, tmdb_id: int, lang: str, season: int | None = None, episode: int | None = None,
         cfg: dict | None = None, token: str | None = None) -> int | None:
    ranked = find_all(kind, tmdb_id, lang, season, episode, cfg, token)
    return ranked[0] if ranked else None


def find_all(kind: str, tmdb_id: int, lang: str, season: int | None = None, episode: int | None = None,
             cfg: dict | None = None, token: str | None = None) -> list[int]:
    cfg = cfg or config()
    if kind == "movie":
        params = {"languages": lang, "order_by": "download_count", "tmdb_id": tmdb_id}
    else:
        params = {"episode_number": episode, "languages": lang, "order_by": "download_count",
                  "parent_tmdb_id": tmdb_id, "season_number": season}
    # the API wants parameters in alphabetical order (it redirects otherwise)
    d = _call("GET", "/subtitles", cfg, token, params=dict(sorted(params.items())))
    return _ranked(d.get("data") or [])


def download(file_id: int, cfg: dict | None = None, token: str | None = None) -> bytes:
    cfg = cfg or config()
    d = _call("POST", "/download", cfg, token, json={"file_id": int(file_id), "sub_format": "srt"})
    if d.get("remaining") == 0 and d.get("reset_time_utc"):
        db.set_setting("_subtitles_quota_until", _local(d["reset_time_utc"]))
    link = d.get("link") or ""
    u = urlparse(link)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not (host == "opensubtitles.com" or host.endswith(".opensubtitles.com")
                                   or host.endswith(".opensubtitles.org")):
        raise SubtitleError("OpenSubtitles returned a download link that isn't its own")
    try:
        r = requests.get(link, timeout=_TIMEOUT, stream=True, allow_redirects=False,
                         headers={"User-Agent": f"Faucet v{__version__}"})
        if r.status_code != 200:
            raise SubtitleError(f"the subtitle download answered {r.status_code}")
        body = r.raw.read(MAX_BYTES + 1, decode_content=True)
    except requests.RequestException as e:
        raise SubtitleError(f"subtitle download failed: {type(e).__name__}") from None
    if not body.strip() or len(body) > MAX_BYTES:
        raise SubtitleError("the subtitle file was empty or implausibly large")
    return body


def _local(utc_iso: str) -> str:
    """OpenSubtitles' reset time (UTC) as a local ISO timestamp."""
    try:
        dt = datetime.fromisoformat(utc_iso.replace("Z", "+00:00"))
        return dt.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
    except ValueError:
        return (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds")


# ── the library side ────────────────────────────────────────────────────────

def ensure_schema(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS subtitle_tries ("
              "  path    TEXT NOT NULL,"
              "  lang    TEXT NOT NULL,"
              "  status  TEXT NOT NULL,"             # found | present | none | error
              "  tries   INTEGER NOT NULL DEFAULT 0,"
              "  last_ts TEXT,"
              "  PRIMARY KEY (path, lang))")
    # which OpenSubtitles files have been used for a video, so "a different
    # subtitle" never hands back one that was already tried
    c.execute("CREATE TABLE IF NOT EXISTS subtitle_used ("
              "  path    TEXT NOT NULL,"
              "  lang    TEXT NOT NULL,"
              "  file_id INTEGER NOT NULL,"
              "  ts      TEXT,"
              "  PRIMARY KEY (path, lang, file_id))")


def _used(path: str, lang: str) -> set[int]:
    with db.connect() as c:
        ensure_schema(c)
        return {r["file_id"] for r in c.execute("SELECT file_id FROM subtitle_used WHERE path=? AND lang=?",
                                                (path, lang))}


def _mark_used(path: str, lang: str, file_id: int) -> None:
    with db.connect() as c:
        ensure_schema(c)
        c.execute("INSERT OR IGNORE INTO subtitle_used (path, lang, file_id, ts) VALUES (?,?,?,?)",
                  (path, lang, int(file_id), _now()))


def replace(video: Path, kind: str, tmdb_id: int, season: int | None = None,
            episode: int | None = None) -> list[str]:
    """Swap this video's Faucet-named subtitle for the next-best one, in the
    first configured language that has another. Returns the languages
    replaced ([] when there is no alternative). Raises SubtitleError,
    QuotaReached or OSError."""
    cfg = config()
    if not cfg["api_key"]:
        raise SubtitleError("No OpenSubtitles API key is saved yet.")
    token = _token(cfg)
    for lang in cfg["langs"]:
        used = _used(str(video), lang)
        current = video.with_name(f"{video.stem}.{lang}.srt")
        try:
            have = current.read_bytes() if current.exists() else None
        except OSError:
            have = None
        for file_id in find_all(kind, tmdb_id, lang, season, episode, cfg, token):
            if file_id in used:
                continue
            body = download(file_id, cfg, token)
            _mark_used(str(video), lang, file_id)
            if have is not None and body.strip() == have.strip():
                continue                         # the one already there, fetched before ids were kept
            dest = _write(video, lang, body)
            with db.connect() as c:
                c.execute("INSERT INTO subtitle_tries (path, lang, status, tries, last_ts) VALUES (?,?,'found',1,?) "
                          "ON CONFLICT(path, lang) DO UPDATE SET status='found', last_ts=excluded.last_ts",
                          (str(video), lang, _now()))
            try:
                from . import plex
                if plex.enabled():
                    plex.scan_files([str(dest)])
            except Exception as e:               # noqa: BLE001
                log.debug("Plex scan after subtitle swap failed: %s", e)
            return [lang]
    return []


def has_sidecar(video: Path, lang: str) -> bool:
    """Is there already a subtitle beside this video in this language?
    'Movie.en.srt', 'Movie.en.forced.srt', 'Movie.English.srt'."""
    want = {lang.lower(), lang.lower().split("-")[0], *_NAMES.get(lang.lower().split("-")[0], ())}
    try:
        siblings = list(video.parent.iterdir())
    except OSError:
        return False
    for p in siblings:
        if p.suffix.lower() in SUB_EXTS and p.name.startswith(video.stem + "."):
            tags = p.name[len(video.stem) + 1:].lower().split(".")[:-1]
            if want & set(tags):
                return True
    return False


def _library() -> list[dict]:
    """Every library video that can be looked up: {path, mtime, kind, tmdb_id,
    season, episode, label}, newest first."""
    from . import movies as movies_mod
    out = []
    with db.connect() as c:
        for r in c.execute("SELECT e.path, e.mtime, e.season, e.episode, s.tmdb_id, s.title "
                           "FROM library_episodes e JOIN series s ON s.id = e.series_id "
                           "WHERE s.tmdb_id IS NOT NULL AND e.path IS NOT NULL AND e.season > 0"):
            out.append({"path": r["path"], "mtime": r["mtime"] or 0, "kind": "episode", "tmdb_id": r["tmdb_id"],
                        "season": r["season"], "episode": r["episode"],
                        "label": f"{r['title']} S{r['season']:02d}E{r['episode']:02d}"})
        monitored = [dict(r) for r in c.execute("SELECT tmdb_id, title, year FROM movies WHERE tmdb_id IS NOT NULL")]
        for r in c.execute("SELECT title, year, path, mtime FROM library_movies WHERE path IS NOT NULL"):
            m = next((m for m in monitored
                      if movies_mod._movie_matches(r["title"], r["year"], m["title"], m.get("year"))), None)
            if m:
                out.append({"path": r["path"], "mtime": r["mtime"] or 0, "kind": "movie", "tmdb_id": m["tmdb_id"],
                            "season": None, "episode": None, "label": m["title"]})
    return sorted(out, key=lambda x: -x["mtime"])


def _write(video: Path, lang: str, body: bytes) -> Path:
    dest = video.with_name(f"{video.stem}.{lang}.srt")
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(body)
    os.replace(tmp, dest)
    return dest


def run(limit: int | None = None, force: bool = False) -> dict:
    """One pass: fetch up to `limit` missing subtitles. Never raises.
    {"fetched": [labels], "none": n, "checked": n, "error": str|None}."""
    out = {"fetched": [], "none": 0, "checked": 0, "error": None, "ts": _now()}
    if not (force or enabled()):
        return out
    cfg = config()
    if not cfg["api_key"]:
        out["error"] = "No API key yet."
        return out
    if _quota_until():
        out["error"] = "Today's OpenSubtitles downloads are used up."
        return out
    limit = max(1, _int("SUBTITLE_MAX_PER_RUN", 3)) if limit is None else limit
    look = max(limit, _int("SUBTITLE_MAX_CHECKS", 40))
    retry_before = (datetime.now() - timedelta(days=RETRY_DAYS)).isoformat(timespec="seconds")
    with db.connect() as c:
        ensure_schema(c)
        tried = {(r["path"], r["lang"]): dict(r) for r in c.execute("SELECT * FROM subtitle_tries")}

    def note(path, lang, state):
        with db.connect() as c:
            c.execute("INSERT INTO subtitle_tries (path, lang, status, tries, last_ts) VALUES (?,?,?,1,?) "
                      "ON CONFLICT(path, lang) DO UPDATE SET status=excluded.status, tries=tries+1, "
                      "last_ts=excluded.last_ts", (path, lang, state, _now()))

    written: list[str] = []
    try:
        token = _token(cfg)
        for item in _library():
            if len(out["fetched"]) >= limit or out["checked"] >= look:
                break
            video = Path(item["path"])
            for lang in cfg["langs"]:
                prev = tried.get((item["path"], lang))
                if prev and (prev["status"] in ("found", "present")
                             or (prev["status"] == "none" and (prev["tries"] >= MAX_TRIES
                                                               or (prev["last_ts"] or "") > retry_before))):
                    continue
                out["checked"] += 1
                if not video.exists():
                    break
                if has_sidecar(video, lang):
                    note(item["path"], lang, "present")
                    continue
                file_id = find(item["kind"], item["tmdb_id"], lang, item["season"], item["episode"], cfg, token)
                if not file_id:
                    note(item["path"], lang, "none")
                    out["none"] += 1
                    continue
                dest = _write(video, lang, download(file_id, cfg, token))
                _mark_used(item["path"], lang, file_id)
                note(item["path"], lang, "found")
                written.append(str(dest))
                out["fetched"].append(f"{item['label']} ({lang})")
                if len(out["fetched"]) >= limit:
                    break
    except QuotaReached as e:
        db.set_setting("_subtitles_quota_until", _local(e.until) if e.until
                       else (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds"))
        out["error"] = "Today's OpenSubtitles downloads are used up."
    except SubtitleError as e:
        out["error"] = str(e)
    except OSError as e:
        out["error"] = f"couldn't save a subtitle: {e.strerror or e}"
    except Exception as e:                       # noqa: BLE001 - never kill the tick
        log.warning("subtitle pass failed: %s", e)
        out["error"] = "unexpected error (see the log)"
    if written:
        log.info("Fetched %d subtitle(s): %s", len(written), ", ".join(out["fetched"]))
        try:                                     # let Plex see them now
            from . import plex
            if plex.enabled():
                plex.scan_files(written)
        except Exception as e:                   # noqa: BLE001
            log.debug("Plex scan after subtitles failed: %s", e)
    if out["fetched"] or out["error"] or force:
        db.set_setting("_subtitles_last", {**out, "fetched": out["fetched"][:20]})
    return out
