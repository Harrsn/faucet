"""Cascade test suite. Run with: pytest -q"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from faucet import search
from faucet.clients import make_client, DownloadClientError
from faucet.clients.base import Transfer, TransferFile, AddResult


# ---------------- search / badges ----------------
def test_human_size():
    assert search.human_size(0) == "0.0 B"
    assert search.human_size(1024) == "1.0 KB"
    assert search.human_size(int(1.5 * 1024**3)) == "1.5 GB"


@pytest.mark.parametrize("title,res,src,ext", [
    ("Dune 2024 2160p BluRay x265.mkv", "2160p", "BluRay", "MKV"),
    ("Show S01E01 1080p WEB-DL", "1080p", "WEB-DL", None),
    ("Movie 720p HDTV XviD.avi", "720p", "HDTV", "AVI"),
    ("Plain release name", None, None, None),
])
def test_badges(title, res, src, ext):
    b = search.parse_badges(title)
    assert b["res"] == res and b["source"] == src and b["ext"] == ext


def test_search_requires_key():
    with pytest.raises(search.SearchError):
        search.search("http://x", "", "all", "q", "all", 10)


# ---------------- client factory ----------------
def test_factory_known_clients():
    for kind in ("transmission", "qbittorrent", "deluge"):
        c = make_client(kind, "http://localhost", "u", "p")
        assert c.name == kind


def test_factory_unknown():
    with pytest.raises(DownloadClientError):
        make_client("notaclient", "http://x")


# ---------------- transmission parsing (no network) ----------------
def test_transmission_transfer_mapping(monkeypatch):
    from faucet.clients.transmission import TransmissionClient
    c = TransmissionClient("http://x")
    monkeypatch.setattr(c, "_rpc", lambda m, a: {"torrents": [
        {"id": 1, "name": "T", "percentDone": 0.5, "rateDownload": 1000,
         "rateUpload": 0, "status": 4, "eta": 60, "uploadRatio": 0.5,
         "totalSize": 2000, "errorString": ""}]})
    xs = c.list_transfers()
    assert len(xs) == 1
    t = xs[0]
    assert t.percent == 50.0 and t.status == "downloading" and not t.done


def test_transmission_done_flag():
    t = Transfer("1", "x", 100.0, 0, 0, "seeding", -1, 2.0, 100)
    assert t.done


# ---------------- app endpoints with mocked client ----------------
@pytest.fixture
def client_app(monkeypatch, tmp_path):
    os.environ["JACKETT_API_KEY"] = "test"
    os.environ["SESSION_SECRET"] = "test-secret"
    # isolated DB/events per test so auth state is deterministic
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db as dbmod
    importlib.reload(dbmod)
    dbmod.init()
    from faucet import auth as authmod
    importlib.reload(authmod)
    from faucet import app as appmod
    importlib.reload(appmod)

    class Mock:
        name = "transmission"
        def test(self): return True
        def add(self, m, d=None): return AddResult(id="1", name="Test")
        def list_transfers(self):
            return [Transfer("1", "Dune", 45.0, 5_000_000, 0, "downloading", 600, 0.0, 4_000_000_000)]
        def files(self, i):
            return [TransferFile("dune.mkv", "Dune/dune.mkv", 4_000_000_000, 45.0, True)]
        def pause(self, i): pass
        def resume(self, i): pass
        def remove(self, i, delete_data=False): pass

    monkeypatch.setattr(appmod, "client", lambda: Mock())
    monkeypatch.setattr(appmod.searchmod, "search",
                        lambda *a, **k: [{"title": "Dune 1080p", "href": "magnet:x",
                                          "is_magnet": True, "seeders": 400, "peers": 9,
                                          "size": 4_000_000_000, "size_h": "3.7 GB",
                                          "tracker": "t", "badges": {"res": "1080p", "source": None, "ext": None}}])
    from fastapi.testclient import TestClient
    client = TestClient(appmod.app)
    # register the first user (auto-admin) and log in, so requests pass the
    # auth gate exactly as a real admin would.
    client.post("/api/auth/register", json={"username": "admin", "password": "supersecret123"})
    client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"})
    # state-changing API calls now require the CSRF header app-wide
    client.headers.update({"X-CSRF-Token": client.cookies.get("faucet_csrf") or ""})
    return client


def test_api_search(client_app):
    r = client_app.get("/api/search?q=dune")
    assert r.status_code == 200 and r.json()["total"] == 1


def test_api_add(client_app):
    r = client_app.post("/api/add", json={"magnet": "magnet:x"})
    assert r.status_code == 200 and r.json()["name"] == "Test"


def test_api_add_empty(client_app):
    assert client_app.post("/api/add", json={"magnet": ""}).status_code == 400


def test_api_transfers(client_app):
    r = client_app.get("/api/transfers")
    assert r.json()["transfers"][0]["percent"] == 45.0


def test_api_files(client_app):
    assert client_app.get("/api/torrent/1/files").json()["files"][0]["name"] == "dune.mkv"


def test_api_action(client_app):
    assert client_app.post("/api/torrent/1", json={"action": "pause"}).json()["action"] == "pause"


def test_api_action_bad(client_app):
    assert client_app.post("/api/torrent/1", json={"action": "nope"}).status_code == 400


def test_api_config(client_app):
    cfg = client_app.get("/api/config").json()
    assert cfg["title"] and "theme" in cfg and "client" in cfg


# ---------------- database ----------------
def test_db_settings_and_history(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    db.set_setting("k", {"a": 1})
    assert db.get_setting("k") == {"a": 1}
    db.add_history("completed", "X", "sorted", 1000)
    assert len(db.recent_history()) == 1
    s = db.history_stats()
    assert s["completed_count"] == 1 and s["completed_bytes"] == 1000


def test_db_default_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM profiles").fetchone()["n"]
    assert n >= 1


# ---------------- tmdb ----------------
def test_tmdb_disabled_without_key(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import tmdb
    importlib.reload(tmdb)
    assert not tmdb.enabled()
    assert tmdb.search("dune") == []


def test_tmdb_parse_and_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import tmdb
    importlib.reload(tmdb)
    db.set_setting("tmdb_key", "k")
    tmdb._get = lambda path, params: {"results": [
        {"id": 1, "media_type": "movie", "title": "Dune", "release_date": "2021-01-01",
         "poster_path": "/p.jpg", "vote_average": 8.0},
        {"id": 2, "media_type": "person", "name": "x"}]}
    res = tmdb.search("dune")
    assert len(res) == 1 and res[0]["year"] == 2021
    assert res[0]["search_query"] == "Dune 2021"


# ---------------- setup wizard ----------------
def test_config_save_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("FAUCET_CONFIG_FILE", str(tmp_path / "faucet.env"))
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    # other tests may have set these in the process env; clear for isolation
    for k in ("JACKETT_API_KEY", "CLIENT_URL", "DOWNLOAD_CLIENT", "UI_THEME"):
        monkeypatch.delenv(k, raising=False)
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    assert not cfgmod.config.configured()
    cfgmod.save({"JACKETT_API_KEY": "k", "CLIENT_URL": "http://c",
                 "DOWNLOAD_CLIENT": "deluge", "UI_THEME": "light"})
    assert cfgmod.config.configured()
    assert cfgmod.config.client_kind == "deluge"
    assert cfgmod.config.ui_theme == "light"


def test_config_save_whitelist(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_CONFIG_FILE", str(tmp_path / "cascade.env"))
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    cfgmod.save({"EVIL": "x", "JACKETT_INDEXER": "1337x"})
    stored = cfgmod.stored()
    assert "EVIL" not in stored
    assert stored["JACKETT_INDEXER"] == "1337x"


# ---------------- content classification ----------------
def test_classify_game_by_platform():
    from faucet.classify import classify, dest_folder
    r = classify("Lego Harry Potter Years 1-4 PS3", 1000)
    assert r["type"] == "game" and r["platform"] == "PS3"
    assert dest_folder("game") == "games"


def test_classify_movie_and_tv_by_category():
    from faucet.classify import classify
    assert classify("Dune 2024 1080p BluRay", 2000)["type"] == "movie"
    assert classify("The Office S03E07", 5000)["type"] == "tv"


def test_classify_game_by_scene_group_no_category():
    from faucet.classify import classify
    r = classify("Cyberpunk 2077 v2.1 REPACK FitGirl", None)
    assert r["type"] == "game"


def test_classify_switch_and_console():
    from faucet.classify import classify
    assert classify("Super Mario Odyssey NSW", None)["platform"] == "Nintendo Switch"
    assert classify("Elden Ring PS5", None)["type"] == "game"


# ---------------- quality profiles ----------------
def test_profile_passes_and_score():
    from faucet import profiles as p
    GB = 1024 ** 3
    prof = {"min_seeders": 3, "resolutions": ["1080p", "720p"],
            "sources": ["WEB-DL", "BluRay"], "max_size_gb": 8, "min_size_gb": 0}
    good = {"seeders": 50, "size": int(4 * GB), "badges": {"res": "1080p", "source": "WEB-DL"}}
    toobig = {"seeders": 50, "size": int(40 * GB), "badges": {"res": "1080p", "source": "WEB-DL"}}
    lowseed = {"seeders": 1, "size": int(4 * GB), "badges": {"res": "1080p", "source": "WEB-DL"}}
    assert p.passes(good, prof)[0] is True
    assert p.passes(toobig, prof)[0] is False
    assert p.passes(lowseed, prof)[0] is False


def test_profile_ranking_prefers_better():
    from faucet import profiles as p
    GB = 1024 ** 3
    prof = {"min_seeders": 0, "resolutions": ["1080p", "720p"],
            "sources": ["WEB-DL", "BluRay"], "max_size_gb": 0}
    results = [
        {"title": "720p WEB", "seeders": 5, "size": GB, "badges": {"res": "720p", "source": "WEB-DL"}},
        {"title": "1080p WEB", "seeders": 5, "size": GB, "badges": {"res": "1080p", "source": "WEB-DL"}},
    ]
    assert p.best(results, prof)["title"] == "1080p WEB"


def test_profile_api_crud(client_app):
    created = client_app.post("/api/profiles", json={
        "name": "T", "min_seeders": 2, "resolutions": ["1080p"], "sources": ["WEB-DL"]})
    pid = created.json()["id"]
    names = [p["name"] for p in client_app.get("/api/profiles").json()["profiles"]]
    assert "T" in names
    client_app.delete(f"/api/profiles/{pid}")


# ---------------- subscriptions / scheduler ----------------
def test_subscription_crud(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    sid = db.create_subscription("Show", "show s01", "tv", 1)
    assert db.get_subscription(sid)["title"] == "Show"
    db.update_subscription(sid, enabled=0)
    assert db.get_subscription(sid)["enabled"] == 0
    assert len(db.list_subscriptions(enabled_only=True)) == 0
    db.delete_subscription(sid)
    assert db.get_subscription(sid) is None


def test_grabbed_dedupe(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    assert db.mark_grabbed("Release.X.1080p") is True
    assert db.already_grabbed("Release.X.1080p") is True
    assert db.mark_grabbed("Release.X.1080p") is False  # dedupe


def test_scheduler_grabs_and_dedupes(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import scheduler as sch
    importlib.reload(sch)
    GB = 1024 ** 3
    db.create_subscription("Show", "show s01", "tv", 1)
    sch.searchmod.search = lambda *a, **k: [
        {"title": "Show S01E01 1080p WEB-DL", "href": "magnet:x", "seeders": 50,
         "size": int(2 * GB), "badges": {"res": "1080p", "source": "WEB-DL"}}]

    class FakeAdd:
        id = "a"; name = "x"; duplicate = False

    class FakeClient:
        def add(self, *a, **k):
            return FakeAdd()
    sch.make_client = lambda *a, **k: FakeClient()
    r1 = sch.run_once()
    assert r1["grabbed"] == 1
    r2 = sch.run_once()
    assert r2["grabbed"] == 0   # dedupe: same release not grabbed twice


# ---------------- library awareness (scan/reconcile/hunt) ----------------
def _fake_library(tmp_path):
    tv = tmp_path / "lib" / "tvshows" / "Test Show" / "Season 01"
    tv.mkdir(parents=True)
    (tv / "Test Show - S01E01 1080p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    (tv / "Test Show - S01E02 720p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    return tmp_path / "lib"


def test_library_scan_and_have(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(_fake_library(tmp_path)))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    s = L.scan()
    assert s["episodes"] == 2
    assert L.have_episode("Test Show", 1, 1)
    assert not L.have_episode("Test Show", 1, 5)
    # incremental: rescan skips
    assert L.scan()["skipped"] == 2


def test_reconcile_missing_and_upgrade(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(_fake_library(tmp_path)))
    import importlib, json
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import tmdb as T
    importlib.reload(T)
    T.details = lambda tid, mt: {"seasons": 1, "title": "Test Show"}
    T.episodes = lambda tid, n: [
        {"season": 1, "episode": 1, "title": "P", "air_date": "2020-01-01"},
        {"season": 1, "episode": 2, "title": "T", "air_date": "2020-01-08"},
        {"season": 1, "episode": 3, "title": "Th", "air_date": "2020-01-15"}]
    from faucet import series as S
    importlib.reload(S)
    with db.connect() as c:
        c.execute("INSERT INTO profiles (name,min_seeders,resolutions,sources,max_size_gb) "
                  "VALUES (?,?,?,?,?)", ("HD", 1, json.dumps(["1080p"]), json.dumps(["WEB-DL"]), 10))
        pid = c.execute("SELECT id FROM profiles WHERE name='HD'").fetchone()["id"]
    sid = S.add_series(123, "Test Show", 2020, None, pid)
    r = S.reconcile(sid)
    assert r["missing"] == 1   # S01E03
    assert r["upgrades"] == 1  # S01E02 in 720p, want 1080p
    assert r["have"] == 2


def test_title_normalization():
    from faucet.library import normalize_title as nt
    # real-world mismatches that must collapse to the same key
    assert nt("Bobs Burgers") == nt("Bob's Burgers")
    assert nt("American Dad") == nt("American Dad!")
    assert nt("Stranger Things [1080p]") == nt("Stranger Things")
    assert nt("Ted (2024) [720p]") == nt("Ted")
    assert nt("Rick and Morty") == nt("Rick & Morty")


def test_movie_monitor_and_reconcile(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    lib = tmp_path / "lib" / "movies" / "Dune (2021)"
    lib.mkdir(parents=True)
    (lib / "Dune (2021) 1080p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import movies as M
    importlib.reload(M)
    m1 = M.add_movie(1, "Dune", 2021, None, None)
    m2 = M.add_movie(2, "Dune Part Two", 2024, None, None)
    assert M.get_movie(m1)["status"] == "have"
    assert M.get_movie(m2)["status"] == "wanted"
    assert M.reconcile_all() == {"have": 1, "wanted": 1}


def test_library_auto_import(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    tv = tmp_path / "lib" / "tvshows" / "The Office" / "Season 01"
    tv.mkdir(parents=True)
    (tv / "The Office - S01E01.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    db.set_setting("tmdb_key", "k")
    from faucet import library as L
    importlib.reload(L)
    from faucet import tmdb as T
    importlib.reload(T)
    T.enabled = lambda: True
    T.search = lambda q, kind="multi": [{"tmdb_id": 1, "media_type": "tv",
        "title": "The Office", "year": "2005", "poster": None, "search_query": "The Office"}]
    T.details = lambda tid, mt: {"seasons": 1, "title": "x"}
    T.episodes = lambda tid, n: []
    from faucet import series as S
    importlib.reload(S)
    from faucet import movies as M
    importlib.reload(M)
    from faucet import importer as I
    importlib.reload(I)
    r = I.import_library()
    assert r["shows_imported"] == 1
    assert any(s["title"] == "The Office" for s in S.list_series())


def test_movie_subset_matching():
    from faucet.movies import _movie_matches as mm
    # truncated disk folders should match full TMDb titles when years agree
    assert mm("The Chronicles of Narnia", 2005,
              "The Chronicles of Narnia: The Lion, the Witch and the Wardrobe", 2005)
    assert mm("The Hobbit Battle Of The Five Armies", 2014,
              "The Hobbit: The Battle of the Five Armies", 2014)
    # franchise entries with shared truncated folder names disambiguate by year
    assert not mm("The Hunger Games Mockingjay", 2015,
                  "The Hunger Games: Mockingjay - Part 1", 2014)
    assert not mm("The Chronicles of Narnia", 2008,
                  "The Chronicles of Narnia: The Lion, the Witch and the Wardrobe", 2005)
    # exact title tolerates 1-year metadata fuzz; unrelated titles don't match
    assert mm("Dune", 2021, "Dune", 2020)
    assert not mm("The Batman", 2022, "Batman Begins", 2005)


def test_pack_classification():
    from faucet.packs import classify_pack as cp
    assert cp("American Dad S01E07 1080p")["kind"] == "single"
    assert cp("American Dad S03 1080p WEB-DL") == {"kind": "season", "season": 3}
    assert cp("American Dad Season 3 Complete 1080p") == {"kind": "season", "season": 3}
    assert cp("American Dad Seasons 1-15 1080p")["kind"] == "series"
    assert cp("Stranger Things Complete Series")["kind"] == "series"
    assert cp("The Office Season 2 1080p")["season"] == 2


def test_scan_report(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    tv = tmp_path / "lib" / "tvshows" / "Good Show" / "Season 01"
    tv.mkdir(parents=True)
    (tv / "Good Show - S01E01.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    (tv / "mysteryfile.mkv").write_bytes(b"x" * (60 * 1024 * 1024))  # unparsable
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    rep = L.scan_report()
    assert rep["total"] == 1
    assert rep["unparsed_tv"][0]["name"] == "mysteryfile.mkv"


def test_monitor_mode_future_skips_backlog(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    (tmp_path / "lib" / "tvshows").mkdir(parents=True)
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import tmdb as T
    importlib.reload(T)
    T.details = lambda tid, mt: {"seasons": 1, "title": "Show"}
    T.episodes = lambda tid, n: [{"season": 1, "episode": e, "title": f"E{e}",
                                  "air_date": f"2020-01-0{e}"} for e in range(1, 4)]
    from faucet import series as S
    importlib.reload(S)
    sid = S.add_series(1, "Show", 2020, None, None)
    assert S.reconcile(sid)["missing"] == 3
    S.set_monitor_mode(sid, "future")
    with db.connect() as c:
        w = c.execute("SELECT COUNT(*) n FROM wanted WHERE series_id=? AND status='wanted'",
                      (sid,)).fetchone()["n"]
    assert w == 0  # backlog skipped


def test_episode_hunt_rejects_series_packs(tmp_path, monkeypatch):
    """A per-episode hunt must never grab a multi-season pack that merely
    contains the wanted episode (re-downloading seasons you own)."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    monkeypatch.setenv("HUNT_MAX_PER_RUN", "5")
    monkeypatch.setenv("HUNT_MAX_ACTIVE", "10")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import scheduler as SCH
    importlib.reload(SCH)
    GB = 1024 ** 3
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,total_seasons,monitored) VALUES (1,'AD',21,1)")
        sid = c.execute("SELECT id FROM series WHERE title='AD'").fetchone()["id"]
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                  "VALUES ('episode',?,1,1,'AD S01E01','missing','wanted')", (sid,))
    SCH.searchmod.search = lambda *a, **k: [
        {"title": "AD 2005.S01-S21.720p-Zero00", "href": "magnet:s", "seeders": 500,
         "size": int(200 * GB), "badges": {"res": "720p"}},
        {"title": "AD S01E01 720p", "href": "magnet:e", "seeders": 10,
         "size": int(GB), "badges": {"res": "720p"}}]

    class FA:
        id = "a"; name = "x"; duplicate = False

    class FC:
        def list_transfers(self): return []
        def add(self, *a, **k): return FA()
    SCH.make_client = lambda *a, **k: FC()
    r = SCH.hunt_wanted()
    grabbed = [d["grabbed"] for d in r["details"] if d.get("grabbed")]
    assert grabbed and "S01E01" in grabbed[0] and "S01-S21" not in grabbed[0]


def test_multisegment_episode_parsing(tmp_path, monkeypatch):
    """SpongeBob-style multi-segment files (S01E01ab) should parse, while real
    extras with no season/episode stay unmatched."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    sb = tmp_path / "lib" / "tvshows" / "SpongeBob SquarePants" / "Season 01"
    sb.mkdir(parents=True)
    (sb / "SpongeBob SquarePants - S01E01abc - Help Wanted WEBDL-1080p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    (sb / "SpongeBob.SquarePants.S01E02a.Bubblestand.1080p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    (sb / "Behind the Scenes.mkv").write_bytes(b"x" * (60 * 1024 * 1024))  # real extra
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    s = L.scan()
    assert s["episodes"] == 2          # the two multi-segment files parsed
    assert L.have_episode("SpongeBob SquarePants", 1, 1)
    assert L.have_episode("SpongeBob SquarePants", 1, 2)
    rep = L.scan_report()
    # only the genuine extra remains unparsed
    assert rep["total"] == 1
    assert "Behind the Scenes" in rep["unparsed_tv"][0]["name"]


def _auth_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import auth
    importlib.reload(auth)
    return auth


def test_auth_first_user_is_admin(tmp_path, monkeypatch):
    auth = _auth_setup(tmp_path, monkeypatch)
    uid, err = auth.create_user("admin1", "supersecret123")
    assert err is None
    u = auth.get_user(uid)
    assert u["role"] == "admin" and u["status"] == "active"
    assert u["pw_hash"].startswith("$2b$")


def test_auth_pending_gate_and_login(tmp_path, monkeypatch):
    auth = _auth_setup(tmp_path, monkeypatch)
    auth.create_user("admin1", "supersecret123")          # bootstrap admin
    uid2, _ = auth.create_user("guest", "guestpass123")    # pending
    u2 = auth.get_user(uid2)
    assert u2["status"] == "pending"
    _, err = auth.authenticate("guest", "guestpass123")
    assert "approval" in err
    auth.set_status(uid2, "active")
    user, err = auth.authenticate("guest", "guestpass123")
    assert user and not err


def test_auth_sessions_and_revocation(tmp_path, monkeypatch):
    auth = _auth_setup(tmp_path, monkeypatch)
    uid, _ = auth.create_user("admin1", "supersecret123")
    cookie = auth.create_session(uid)
    assert auth.session_user(cookie)["username"] == "admin1"
    assert auth.session_user(cookie + "x") is None         # tampered
    auth.destroy_session(cookie)
    assert auth.session_user(cookie) is None               # revoked


def test_auth_lockout(tmp_path, monkeypatch):
    auth = _auth_setup(tmp_path, monkeypatch)
    auth.create_user("admin1", "supersecret123")
    # account-wide backstop (per-IP throttling: tests/test_security.py)
    for _ in range(auth.MAX_FAILED):
        auth.authenticate("admin1", "wrong")
    _, err = auth.authenticate("admin1", "supersecret123")
    assert err == auth.LOCKED


def test_request_flow_lifecycle(tmp_path, monkeypatch):
    """User requests -> pending -> admin approves -> monitored; trusted users
    auto-approve; duplicates are blocked."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import auth
    importlib.reload(auth)
    from faucet import series as smod
    importlib.reload(smod)
    smod.add_series = lambda *a, **k: 999
    smod.reconcile = lambda sid: None
    from faucet import requests_flow
    importlib.reload(requests_flow)

    aid, _ = auth.create_user("admin", "adminpass123")
    admin = auth.get_user(aid)
    bid, _ = auth.create_user("bob", "bobpass1234")
    auth.set_status(bid, "active")
    bob = auth.get_user(bid)

    r = requests_flow.create_request(bob, "tv", 1396, "Breaking Bad", 2008)
    assert r["status"] == "pending"
    a = requests_flow.approve_request(r["request_id"], decider=admin)
    assert a["status"] == "approved" and a.get("series_id") == 999
    assert requests_flow.list_requests(admin)[0]["status"] == "approved"

    with db.connect() as c:
        c.execute("UPDATE users SET can_autoapprove=1 WHERE id=?", (bid,))
    bob = auth.get_user(bid)
    r2 = requests_flow.create_request(bob, "tv", 1100, "Some Show", 2020)
    assert r2["status"] == "auto_approved"

    r3 = requests_flow.create_request(bob, "tv", 1396, "Breaking Bad", 2008)
    assert r3["status"] in ("already_requested", "already_available")


def test_request_gating(tmp_path, monkeypatch):
    """Regular users can browse library + TMDb but not indexer search/torrents."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    for m in ["config", "db", "auth", "requests_flow", "auth_routes", "app"]:
        importlib.reload(importlib.import_module("faucet." + m))
    from faucet import db, app as appmod
    db.init()
    from fastapi.testclient import TestClient
    admin = TestClient(appmod.app, follow_redirects=False)
    admin.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    acsrf = admin.cookies.get("faucet_csrf")
    admin.post("/api/admin/users",
               json={"username": "bob", "password": "bobpass1234", "role": "user", "status": "active"},
               headers={"X-CSRF-Token": acsrf})
    bob = TestClient(appmod.app, follow_redirects=False)
    bob.post("/api/auth/login", json={"username": "bob", "password": "bobpass1234"})
    bcsrf = bob.cookies.get("faucet_csrf")
    assert bob.get("/api/series").status_code == 200          # browse library
    assert bob.get("/api/search?q=x").status_code == 403       # indexer blocked
    assert bob.get("/api/transfers").status_code == 403        # torrents blocked
    assert bob.post("/api/add", json={}, headers={"X-CSRF-Token": bcsrf}).status_code == 403
    assert bob.post("/api/series", json={}, headers={"X-CSRF-Token": bcsrf}).status_code == 403


def test_sorter_no_duplicate_on_same_share(tmp_path, monkeypatch):
    """On CIFS (hardlink unsupported) but same share, files MOVE without
    duplicating; only genuine cross-fs falls back to copy."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib, os, logging
    from faucet import sort as S
    importlib.reload(S)
    S.MODE = "auto"
    logging.disable(logging.CRITICAL)

    # simulate CIFS: hardlink unsupported
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("cifs")))

    src = tmp_path / "torrents" / "show.mkv"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x" * 1000)
    dest = tmp_path / "media" / "tvshows" / "show.mkv"
    S.place(src, dest, dry=False)
    assert dest.exists() and not src.exists()      # moved, no duplicate

    # cross-fs: rename also fails -> copy (source kept)
    monkeypatch.setattr(os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError("xdev")))
    src2 = tmp_path / "dl" / "m.mkv"
    src2.parent.mkdir(parents=True)
    src2.write_bytes(b"q" * 800)
    dest2 = tmp_path / "lib2" / "m.mkv"
    S.place(src2, dest2, dry=False)
    assert dest2.exists() and src2.exists()        # copied (last resort)
    logging.disable(logging.NOTSET)


def test_clean_torrent_name_strips_watermarks():
    from faucet.clients.transmission import _clean_torrent_name as cn
    assert cn("[www.UIndex.org](https://www.UIndex.org) - American Dad S01E01 1080p") \
        == "American Dad S01E01 1080p"
    assert cn("www.SomeTracker.net - American.Dad.S05E01.1080p") \
        == "American.Dad.S05E01.1080p"
    assert "/" not in cn("[x](https://y/z) - Show S01E01")     # no path seps survive
    assert cn("American Dad S01E01 1080p") == "American Dad S01E01 1080p"  # clean passes


def test_sorter_recovers_mangled_path(tmp_path):
    import logging
    from faucet import sort as S
    logging.disable(logging.CRITICAL)
    real = tmp_path / "American Dad S01E01 Pilot 1080p"
    real.mkdir()
    (real / "American Dad S01E01.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    mangled = "[www.UIndex.org](https://www.UIndex.org) - American Dad S01E01 Pilot 1080p"
    rec = S._recover_inputs(str(tmp_path), mangled)
    assert rec and any(p.exists() for p in rec)
    logging.disable(logging.NOTSET)


def test_cleanup_release_dir(tmp_path):
    import logging
    from faucet import sort as S
    logging.disable(logging.CRITICAL)
    # junk-only dir -> removed
    d = tmp_path / "release"
    d.mkdir()
    (d / "Torrent Downloaded From UIndex.org.txt").write_text("junk")
    (d / "poster.jpg").write_bytes(b"x" * 1000)
    S._cleanup_release_dir(d)
    assert not d.exists()
    # dir with a sizeable unknown file -> kept (safety)
    d2 = tmp_path / "release2"
    d2.mkdir()
    (d2 / "important.bin").write_bytes(b"x" * (10 * 1024 * 1024))
    S._cleanup_release_dir(d2)
    assert d2.exists()
    logging.disable(logging.NOTSET)


def test_season_from_folder(tmp_path, monkeypatch):
    """Episodes that carry only an episode number in the filename get their
    season from a 'Season NN' parent folder (Sonarr-style layout)."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    sv = tmp_path / "lib" / "tvshows" / "Silicon Valley (2014)" / "Season 01"
    sv.mkdir(parents=True)
    (sv / "Episode 01.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    (sv / "Episode 02.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    s = L.scan()
    assert s["episodes"] == 2
    assert L.have_episode("Silicon Valley", 1, 1)
    assert L.have_episode("Silicon Valley", 1, 2)


def test_season_from_path_helper():
    from faucet.library import _season_from_path
    from pathlib import Path
    assert _season_from_path(Path("Show/Season 03/ep.mkv").parent) == 3
    assert _season_from_path(Path("Show/S01/ep.mkv").parent) == 1
    assert _season_from_path(Path("Show/Specials/ep.mkv").parent) == 0
    assert _season_from_path(Path("Show/ep.mkv").parent) is None


def test_import_matches_year_suffixed_folder(monkeypatch, tmp_path):
    """A folder named 'Show (2014)' must search TMDb as 'Show' (not the
    parenthesized form, which TMDb won't match) and use the year as a filter."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import importer as I
    importlib.reload(I)
    calls = []

    def fake_search(q, kind):
        calls.append(q)
        return [{"tmdb_id": 1431, "title": "Silicon Valley", "year": 2014, "poster": None}] \
            if q == "Silicon Valley" else []
    monkeypatch.setattr(I.tmdb, "search", fake_search)
    m = I._best_tmdb_match("Silicon Valley (2014)", "tv")
    assert calls == ["Silicon Valley"]          # clean query, no (2014)
    assert m and m["tmdb_id"] == 1431


def test_clean_for_search():
    from faucet.importer import _clean_for_search
    assert _clean_for_search("Silicon Valley (2014)") == ("Silicon Valley", 2014)
    assert _clean_for_search("Stranger Things [1080p]") == ("Stranger Things", None)
    assert _clean_for_search("Ted (2024) [720p]") == ("Ted", 2024)


def test_fixmatch_status_and_relink(monkeypatch, tmp_path):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import fixmatch as F
    importlib.reload(F)
    with db.connect() as c:
        sid = c.execute("INSERT INTO series (tmdb_id,title,year,monitored,lib_status) "
                        "VALUES (999,'Wrong',2020,1,'monitored')").lastrowid
        mid = c.execute("INSERT INTO movies (tmdb_id,title,year,monitored,lib_status) "
                        "VALUES (888,'Wrong',2019,1,'monitored')").lastrowid
    # status: ignored zeroes the monitored flag
    assert F.set_status("show", sid, "ignored")["status"] == "ignored"
    with db.connect() as c:
        r = c.execute("SELECT lib_status,monitored FROM series WHERE id=?", (sid,)).fetchone()
    assert r["lib_status"] == "ignored" and r["monitored"] == 0
    assert "error" in F.set_status("show", sid, "bogus")
    # fix movie match re-links + resets to monitored
    monkeypatch.setattr(F.tmdb, "details",
                        lambda tid, k: {"title": "Right", "year": 2021, "poster": "/p", "seasons": 1})
    monkeypatch.setattr(F.movies_mod, "reconcile", lambda m: {"have": 1})
    res = F._fix_movie(mid, 24)
    assert res["ok"] and res["title"] == "Right"
    with db.connect() as c:
        r = c.execute("SELECT tmdb_id,lib_status FROM movies WHERE id=?", (mid,)).fetchone()
    assert r["tmdb_id"] == 24 and r["lib_status"] == "monitored"


def test_in_library_status_sets_have_pill(monkeypatch, tmp_path):
    """Marking a movie 'in_library' must also flip its have/wanted status so the
    UI pill updates."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import fixmatch as F
    importlib.reload(F)
    with db.connect() as c:
        mid = c.execute("INSERT INTO movies (tmdb_id,title,year,monitored,lib_status,status) "
                        "VALUES (4242,'M',2020,1,'monitored','wanted')").lastrowid
    F.set_status("movie", mid, "in_library")
    with db.connect() as c:
        r = c.execute("SELECT status,lib_status,monitored FROM movies WHERE id=?", (mid,)).fetchone()
    assert r["status"] == "have" and r["lib_status"] == "in_library" and r["monitored"] == 0


def test_language_detection():
    from faucet import langdetect as L
    assert L.detect({"title": "American Dad S09E16 720p WEB-DL"}) == "en"
    assert L.detect({"title": "Американский Папаша Сезон 5 WEB-DL 720p"}) == "ru"
    assert L.detect({"title": "American.Dad.S01E01.FRENCH.1080p"}) == "fr"
    assert L.detect({"title": "Breaking Bad S01E01 GERMAN 720p"}) == "de"
    assert L.detect({"title": "Show.S01E01.MULTI.1080p"}) == "en"
    # 'und' and exact preferred both pass matches(); wrong language fails
    assert L.matches({"title": "American Dad 720p"}, "en")
    assert not L.matches({"title": "Американский Папаша"}, "en")
    assert L.matches({"title": "Американский Папаша"}, "ru")
    assert L.matches({"title": "anything"}, "any")        # 'any' disables filter


def test_profile_language_filter():
    from faucet import profiles as P
    rels = [
        {"title": "American Dad S01E01 720p", "seeders": 50, "badges": {"res": "720p"}},
        {"title": "Американский Папаша 720p", "seeders": 200, "badges": {"res": "720p"}},
    ]
    prof = {"min_seeders": 0, "resolutions": [], "sources": [], "language": "en"}
    ranked = P.rank(rels, prof)
    assert len(ranked) == 1 and "American Dad" in ranked[0]["title"]
    # 'any' keeps both
    prof["language"] = "any"
    assert len(P.rank(rels, prof)) == 2


def test_filebrowser_path_safety(tmp_path, monkeypatch):
    """Every traversal/symlink/absolute escape must be blocked; legit ops work."""
    import os
    root = tmp_path / "nas"
    outside = tmp_path / "outside"
    (root / "tvshows").mkdir(parents=True)
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET")
    (root / "dl").mkdir()
    (root / "dl" / "ep.mkv").write_bytes(b"x" * 1000)
    os.symlink(str(outside), str(root / "escape"))
    monkeypatch.setenv("BROWSE_ROOT", str(root))
    # keep the settings store in the test's own directory: without this the
    # default /config/cascade.db was created when the suite ran as root, and
    # the BROWSE_ROOT it stored broke the next run
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "config" / "events.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import filebrowser as FB
    importlib.reload(FB)

    assert "error" not in FB.list_dir("")               # root lists
    for bad in ["..", "../", "../../etc", "/etc", "tvshows/../../", "escape"]:
        assert "error" in FB.list_dir(bad), f"{bad} should be blocked"
    # legit move within root
    assert FB.move("dl/ep.mkv", "tvshows", "show.mkv").get("ok")
    assert (root / "tvshows" / "show.mkv").exists()
    assert not (root / "dl" / "ep.mkv").exists()
    # move escape blocked
    assert "error" in FB.move("tvshows/show.mkv", "../../outside")
    # no overwrite
    (root / "tvshows" / "dup.mkv").write_bytes(b"y")
    assert "error" in FB.move("tvshows/show.mkv", "tvshows", "dup.mkv")


def test_default_profile_fallback(monkeypatch, tmp_path):
    """A show with no profile_id uses the configured default_profile_id, which
    must filter out resolutions the default profile excludes (e.g. 480p)."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib, json
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    with db.connect() as c:
        pid = c.execute("INSERT INTO profiles (name,min_seeders,resolutions,sources,language) "
                        "VALUES ('Default',0,?,?,'en')",
                        (json.dumps(["1080p", "720p"]), json.dumps(["BluRay"]))).lastrowid
        sid = c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (1,'X',1)").lastrowid
    db.set_setting("default_profile_id", pid)
    from faucet import scheduler as S
    importlib.reload(S)
    prof = S._load_profile_for_series(sid)
    assert prof and prof["name"] == "Default"
    from faucet import profiles as P
    rels = [{"title": "X 480p", "seeders": 99, "badges": {"res": "480p"}},
            {"title": "X 1080p", "seeders": 1, "badges": {"res": "1080p"}}]
    ranked = P.rank(rels, prof)
    assert len(ranked) == 1 and "1080p" in ranked[0]["title"]


def test_link_movie_file(tmp_path, monkeypatch):
    """Selecting a file in the browser links it to a movie (no move): records
    the path and flips the movie to have/in_library."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    root = tmp_path / "nas"
    (root / "movies" / "Pack").mkdir(parents=True)
    f = root / "movies" / "Pack" / "Hey Watch This.avi"
    f.write_bytes(b"x" * 1000)
    monkeypatch.setenv("BROWSE_ROOT", str(root))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import filebrowser as FB
    importlib.reload(FB)
    from faucet import fixmatch as F
    importlib.reload(F)
    with db.connect() as c:
        mid = c.execute("INSERT INTO movies (tmdb_id,title,year,status,monitored) "
                        "VALUES (1,'Hey Watch This',2008,'wanted',1)").lastrowid
    abs_ = FB.resolve_abs("movies/Pack/Hey Watch This.avi")
    assert abs_ and F.link_movie_file(mid, abs_).get("ok")
    with db.connect() as c:
        m = c.execute("SELECT status,lib_status FROM movies WHERE id=?", (mid,)).fetchone()
        lm = c.execute("SELECT path FROM library_movies WHERE title='Hey Watch This'").fetchone()
    assert m["status"] == "have" and m["lib_status"] == "in_library"
    assert lm and lm["path"].endswith("Hey Watch This.avi")
    # escape still blocked
    assert FB.resolve_abs("../../etc/passwd") is None


def test_dashboard_endpoint(tmp_path, monkeypatch):
    """Dashboard endpoint returns the consolidated overview structure."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "f.db"))
    monkeypatch.setenv("JACKETT_API_KEY", "test")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (1,'X',1)")
        c.execute("INSERT INTO movies (tmdb_id,title,status,monitored) VALUES (1,'Y','have',1)")
    from faucet import auth
    importlib.reload(auth)
    from faucet import app as appmod
    importlib.reload(appmod)
    from fastapi.testclient import TestClient
    cl = TestClient(appmod.app, follow_redirects=False)
    cl.post("/api/auth/register", json={"username": "admin", "password": "supersecret123"})
    cl.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"})
    d = cl.get("/api/dashboard").json()
    assert d["library"]["shows"] == 1 and d["library"]["movies"] == 1
    assert "transfers" in d and "users" in d and "requests" in d
    assert d["users"]["total"] == 1 and d["users"]["admins"] == 1


# ---------------- regression: user disable route collision ----------------
def test_admin_disable_user_changes_status(client_app):
    """Regression: /api/admin/users/{uid}/status was being shadowed by the
    greedy /api/admin/{kind}/{item_id}/status title route, so 'disable' silently
    no-op'd. The title routes are now namespaced under /title/, so the user
    status route must actually flip the status."""
    csrf = client_app.cookies.get("faucet_csrf")
    H = {"X-CSRF-Token": csrf}
    # create a second user to disable
    client_app.post("/api/admin/users",
                    json={"username": "victim", "password": "pw1234567",
                          "role": "user", "status": "active"}, headers=H)
    users = {u["username"]: u for u in client_app.get("/api/admin/users").json()["users"]}
    uid = users["victim"]["id"]
    assert users["victim"]["status"] == "active"

    r = client_app.post(f"/api/admin/users/{uid}/status?status=disabled", headers=H)
    assert r.status_code == 200, r.text
    users = {u["username"]: u for u in client_app.get("/api/admin/users").json()["users"]}
    assert users["victim"]["status"] == "disabled"   # the bug: stayed "active"

    # and a disabled user can't log in
    fresh = type(client_app)(client_app.app)
    assert fresh.post("/api/auth/login",
                      json={"username": "victim", "password": "pw1234567"}).status_code != 200

    # re-enable
    client_app.post(f"/api/admin/users/{uid}/status?status=active", headers=H)
    users = {u["username"]: u for u in client_app.get("/api/admin/users").json()["users"]}
    assert users["victim"]["status"] == "active"


# ---------------- release-title verification (wrong-show bug) ----------------
def test_releasematch_rejects_spinoffs():
    from faucet.releasematch import matches_series
    # THE bug: hunting "Trailer Park Boys" must not accept its spin-offs
    assert matches_series("Trailer.Park.Boys.S01E01.1080p.WEB-DL", "Trailer Park Boys")
    assert not matches_series("Trailer.Park.Boys.Out.Of.The.Park.Europe.S01E01.1080p",
                              "Trailer Park Boys")
    assert not matches_series("Trailer Park Boys The Animated Series S01E01",
                              "Trailer Park Boys")
    assert not matches_series("Trailer.Park.Boys.Jail.S01E01", "Trailer Park Boys")
    # and the reverse: monitoring the spin-off must not match the parent show
    assert matches_series("Trailer Park Boys Out of the Park Europe S01E01",
                          "Trailer Park Boys: Out of the Park: Europe")
    assert not matches_series("Trailer.Park.Boys.S01E01", 
                              "Trailer Park Boys: Out of the Park: Europe")


def test_releasematch_tolerates_decorations():
    from faucet.releasematch import matches_series
    # trailing year, country tag, tracker watermark are all benign
    assert matches_series("Doctor Who 2005 S01E01 1080p", "Doctor Who (2005)")
    assert matches_series("The Office US S03E07 720p HDTV", "The Office")
    assert matches_series("[www.UIndex.org] - American Dad S01E01 1080p", "American Dad!")
    assert matches_series("Bobs.Burgers.S05E05.WEBRip", "Bob's Burgers")
    # season packs and alt episode syntax
    assert matches_series("American Dad S03 1080p WEB-DL", "American Dad!")
    assert matches_series("American Dad 3x07 HDTV", "American Dad!")
    # no episode marker at all -> not an episode release
    assert not matches_series("American Dad Original Soundtrack FLAC", "American Dad!")


def test_releasematch_movies():
    from faucet.releasematch import matches_movie
    assert matches_movie("Dune.2021.2160p.HDR.WEB-DL", "Dune", 2021)
    assert not matches_movie("Dune.Part.Two.2024.1080p", "Dune", 2021)
    assert not matches_movie("Dune.2021.1080p", "Dune", 1984)   # wrong film, wrong year
    # movie titles that ARE years
    assert matches_movie("1917.2019.1080p.BluRay", "1917", 2019)
    assert matches_movie("2012.2009.720p", "2012", 2009)
    # no year in the release name: title equality decides
    assert matches_movie("Dune 1080p WEBRip", "Dune", 2021)
    assert not matches_movie("Dune Messiah 1080p", "Dune", 2021)


def test_hunt_grabs_right_show_not_spinoff(tmp_path, monkeypatch):
    """Integration: even when a spin-off release is far better seeded, the hunt
    must grab the actual monitored show."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import scheduler as SCH
    importlib.reload(SCH)
    GB = 1024 ** 3
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,total_seasons,monitored) "
                  "VALUES (77,'Trailer Park Boys',12,1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=77").fetchone()["id"]
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                  "VALUES ('episode',?,1,1,'Take Your Little Gun','missing','wanted')", (sid,))
    SCH.searchmod.search = lambda *a, **k: [
        {"title": "Trailer Park Boys Out Of The Park Europe S01E01 1080p", "href": "magnet:wrong",
         "seeders": 900, "size": int(2 * GB), "badges": {"res": "1080p", "source": "WEB-DL"}},
        {"title": "Trailer Park Boys S01E01 720p HDTV", "href": "magnet:right",
         "seeders": 4, "size": int(GB), "badges": {"res": "720p", "source": "HDTV"}}]

    class FA:
        id = "a"; name = "x"; duplicate = False

    class FC:
        def list_transfers(self): return []
        def add(self, *a, **k): return FA()
    SCH.make_client = lambda *a, **k: FC()
    r = SCH.hunt_wanted()
    grabbed = [d["grabbed"] for d in r["details"] if d.get("grabbed")]
    assert grabbed == ["Trailer Park Boys S01E01 720p HDTV"]


# ---------------- stale library pruning ----------------
def test_scan_prunes_deleted_files(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    root = _fake_library(tmp_path)
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    assert L.scan()["episodes"] == 2
    assert L.have_episode("Test Show", 1, 2)
    # delete one file from disk -> next scan must drop its row
    (root / "tvshows" / "Test Show" / "Season 01" / "Test Show - S01E02 720p.mkv").unlink()
    s = L.scan()
    assert s["pruned"] == 1
    assert L.have_episode("Test Show", 1, 1)
    assert not L.have_episode("Test Show", 1, 2)


# ---------------- stuck 'grabbed' recovery ----------------
def test_stuck_grab_retries_after_window(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    (tmp_path / "lib" / "tvshows").mkdir(parents=True)
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import tmdb as T
    importlib.reload(T)
    T.details = lambda tid, mt: {"seasons": 1, "title": "Show"}
    T.episodes = lambda tid, n: [{"season": 1, "episode": 1, "title": "P",
                                  "air_date": "2020-01-01"}]
    from faucet import series as S
    importlib.reload(S)
    sid = S.add_series(5, "Show", 2020, None, None)
    S.reconcile(sid)
    # simulate a grab that never landed: fresh 'grabbed' stays grabbed...
    from datetime import datetime, timedelta
    with db.connect() as c:
        c.execute("UPDATE wanted SET status='grabbed', last_search=? WHERE series_id=?",
                  (datetime.now().isoformat(timespec="seconds"), sid))
    S.reconcile(sid)
    with db.connect() as c:
        st = c.execute("SELECT status FROM wanted WHERE series_id=?", (sid,)).fetchone()["status"]
    assert st == "grabbed"
    # ...but an old one flips back to wanted
    old = (datetime.now() - timedelta(hours=S.GRAB_RETRY_HOURS + 1)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE wanted SET last_search=? WHERE series_id=?", (old, sid))
    S.reconcile(sid)
    with db.connect() as c:
        st = c.execute("SELECT status FROM wanted WHERE series_id=?", (sid,)).fetchone()["status"]
    assert st == "wanted"


def test_tba_episodes_not_hunted(tmp_path, monkeypatch):
    """Episodes with NO air date (TBA) must not enter the wanted set."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "events.jsonl"))
    (tmp_path / "lib" / "tvshows").mkdir(parents=True)
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import tmdb as T
    importlib.reload(T)
    T.details = lambda tid, mt: {"seasons": 1, "title": "Show"}
    T.episodes = lambda tid, n: [
        {"season": 1, "episode": 1, "title": "aired", "air_date": "2020-01-01"},
        {"season": 1, "episode": 2, "title": "tba", "air_date": ""}]
    from faucet import series as S
    importlib.reload(S)
    sid = S.add_series(6, "Show", 2020, None, None)
    r = S.reconcile(sid)
    assert r["missing"] == 1   # only the aired episode


# ---------------- importer year handling ----------------
def test_importer_distinguishes_remakes(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import movies as M
    importlib.reload(M)
    from faucet import importer as I
    importlib.reload(I)
    M.add_movie(10, "Dune", 2021, None, None)
    assert I._already_have_movie("Dune", 2021)
    assert not I._already_have_movie("Dune", 1984)   # the remake is NOT the same film


def test_importer_no_blind_toplink(monkeypatch, tmp_path):
    """With no title-token overlap, the importer must report unmatched instead
    of monitoring whatever TMDb ranked first."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import importer as I
    importlib.reload(I)
    monkeypatch.setattr(I.tmdb, "search", lambda q, kind: [
        {"tmdb_id": 1, "title": "Totally Different Show", "year": 2019, "poster": None}])
    assert I._best_tmdb_match("My Home Videos", "tv") is None
    # ...but a subset-title result still matches
    monkeypatch.setattr(I.tmdb, "search", lambda q, kind: [
        {"tmdb_id": 2, "title": "The Chronicles of Narnia: The Lion, the Witch and the Wardrobe",
         "year": 2005, "poster": None}])
    m = I._best_tmdb_match("The Chronicles of Narnia (2005)", "movie")
    assert m and m["tmdb_id"] == 2


# ---------------- langdetect false positives ----------------
def test_langdetect_short_tag_false_positives():
    from faucet import langdetect as L
    # 'It' the movie is NOT Italian; 'Es' releases are not auto-Spanish
    assert L.detect({"title": "It.2017.1080p.BluRay.x264"}) == "en"
    assert L.detect({"title": "It Chapter Two 2019 2160p"}) == "en"
    # real uppercase scene tags still detect
    assert L.detect({"title": "Show.S01E01.FR.1080p"}) == "fr"
    assert L.detect({"title": "Movie.2020.ITA.1080p"}) == "it"
    # dual audio includes English -> passes an English profile
    assert L.detect({"title": "Movie.2020.ITA.ENG.1080p.BluRay"}) == "en"
    # ENG SUBS on a foreign release stays foreign
    assert L.detect({"title": "Movie.2020.FRENCH.ENG.SUBS.1080p"}) == "fr"


# ---------------- cam rejection ----------------
def test_profiles_reject_cam_releases():
    from faucet import profiles as P
    from faucet.search import parse_badges
    prof = {"min_seeders": 0, "resolutions": ["1080p"], "sources": ["WEB-DL"],
            "language": "any"}
    cam = {"title": "Movie 2026 1080p HDCAM", "seeders": 500,
           "badges": parse_badges("Movie 2026 1080p HDCAM")}
    ts = {"title": "Movie.2026.1080p.TS.x264", "seeders": 300,
          "badges": parse_badges("Movie.2026.1080p.TS.x264")}
    web = {"title": "Movie 2026 1080p WEB-DL", "seeders": 5,
           "badges": parse_badges("Movie 2026 1080p WEB-DL")}
    ranked = P.rank([cam, ts, web], prof)
    assert [r["title"] for r in ranked] == ["Movie 2026 1080p WEB-DL"]
    # a real .ts FILE extension is not a telesync tag
    assert parse_badges("Show S01E01 1080p HDTV.ts")["ext"] == "TS"
    assert parse_badges("Show S01E01 1080p HDTV.ts")["source"] == "HDTV"


# ---------------- normalized have_movie ----------------
def test_have_movie_normalized(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    with db.connect() as c:
        c.execute("INSERT INTO library_movies (title, year, quality, path) "
                  "VALUES ('Bobs Burgers The Movie', 2022, '1080p', '/x.mkv')")
    assert L.have_movie("Bob's Burgers: The Movie", 2022)
    assert not L.have_movie("Bob's Burgers: The Movie", 1999)


# ---------------- wanted dedupe migration ----------------
def test_wanted_dupes_collapsed_on_init(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    with db.connect() as c:
        # simulate the old title-keyed duplicates (insert bypassing the app)
        c.execute("DELETE FROM wanted")
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                  "VALUES ('episode',1,1,1,'Old Title','missing','wanted')")
        c.execute("INSERT OR IGNORE INTO wanted (id,kind,series_id,season,episode,title,reason,status) "
                  "VALUES (999,'episode',1,1,1,'New Title','missing','wanted')")
        db._migrate(c)
        n = c.execute("SELECT COUNT(*) AS n FROM wanted WHERE series_id=1").fetchone()["n"]
    assert n == 1


# ---------------- settings no longer leak internals ----------------
def test_all_settings_excludes_internal_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    db.set_setting("_tmdbcache:search:x", {"exp": 1, "data": []})
    db.set_setting("session_secret", "SUPERSECRET")
    db.set_setting("default_language", "en")
    s = db.all_settings()
    assert "default_language" in s
    assert "session_secret" not in s
    assert not any(k.startswith("_") for k in s)


# ---------------- first-run lockdown + global CSRF ----------------
def test_first_run_lockdown(tmp_path, monkeypatch):
    """With zero users, only the auth/public surface is reachable — the admin
    API must NOT be open just because the DB is empty."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    for m in ["config", "db", "auth", "auth_routes", "app"]:
        importlib.reload(importlib.import_module("faucet." + m))
    from faucet import db, app as appmod
    db.init()
    from fastapi.testclient import TestClient
    anon = TestClient(appmod.app, follow_redirects=False)
    assert anon.get("/api/transfers").status_code == 401
    assert anon.get("/api/settings").status_code == 401
    assert anon.get("/api/auth/me").status_code == 200      # public: shows setup_needed
    assert anon.get("/api/auth/me").json()["setup_needed"] is True
    assert anon.get("/login").status_code == 200
    # registration (the actual first-run path) works, then the app opens up
    anon.post("/api/auth/register", json={"username": "root", "password": "longpassword1"})
    anon.post("/api/auth/login", json={"username": "root", "password": "longpassword1"})
    csrf = anon.cookies.get("faucet_csrf")
    assert anon.get("/api/transfers").status_code in (200, 502)  # authed now


def test_global_csrf_on_api_writes(client_app):
    """State-changing calls outside the auth router now require the CSRF header."""
    naked = {"X-CSRF-Token": ""}
    r = client_app.post("/api/add", json={"magnet": "magnet:x"}, headers=naked)
    assert r.status_code == 403
    r = client_app.post("/api/torrent/1", json={"action": "pause"}, headers=naked)
    assert r.status_code == 403
    # with the header (fixture default) they work
    assert client_app.post("/api/add", json={"magnet": "magnet:x"}).status_code == 200


def test_health_public_is_minimal(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    import importlib
    for m in ["config", "db", "auth", "auth_routes", "app"]:
        importlib.reload(importlib.import_module("faucet." + m))
    from faucet import db, app as appmod
    db.init()
    from fastapi.testclient import TestClient
    anon = TestClient(appmod.app, follow_redirects=False)
    h = anon.get("/health")
    assert h.status_code == 200
    assert h.json() == {"status": "ok"}         # no internal reachability detail


# ---------------- stalled-download handling ----------------
def _stall_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import stalls as ST
    importlib.reload(ST)
    return db, ST


def test_stall_detected_removed_and_requeued(tmp_path, monkeypatch):
    db, ST = _stall_env(tmp_path, monkeypatch)
    from datetime import datetime, timedelta

    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (9,'American Dad!',1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=9").fetchone()["id"]
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                  "VALUES ('episode',?,1,2,'Threat Levels','missing','grabbed')", (sid,))

    removed = []

    class T:
        id = "h1"; name = "American.Dad.S01E02.Threat.Levels.1080p.HEVC.x265-MeGusta"
        percent = 42.0; status = "downloading"

    class FC:
        def list_transfers(self): return [T()]
        def remove(self, tid, delete_data=False): removed.append((tid, delete_data))
    monkeypatch.setattr(ST, "make_client", lambda *a, **k: FC())

    # tick 1: baseline snapshot, nothing removed
    r1 = ST.check()
    assert r1["stalled"] == [] and removed == []
    # backdate the snapshot beyond the stall window; percent unchanged
    old = (datetime.now() - timedelta(hours=ST.STALL_HOURS + 1)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE transfer_progress SET last_change=?", (old,))
    # tick 2: stalled -> removed with data, want flipped back
    r2 = ST.check()
    assert removed == [("h1", True)]
    assert len(r2["stalled"]) == 1 and r2["flipped"] == 1
    with db.connect() as c:
        st = c.execute("SELECT status FROM wanted WHERE series_id=?", (sid,)).fetchone()["status"]
        hist = c.execute("SELECT event FROM history ORDER BY id DESC LIMIT 1").fetchone()["event"]
    assert st == "wanted" and hist == "stalled"


def test_stall_progress_resets_clock(tmp_path, monkeypatch):
    db, ST = _stall_env(tmp_path, monkeypatch)
    from datetime import datetime, timedelta

    class T:
        id = "h2"; name = "Show.S01E01.1080p"; percent = 10.0; status = "downloading"

    removed = []

    class FC:
        def list_transfers(self): return [T()]
        def remove(self, tid, delete_data=False): removed.append(tid)
    monkeypatch.setattr(ST, "make_client", lambda *a, **k: FC())

    ST.check()
    old = (datetime.now() - timedelta(hours=ST.STALL_HOURS + 1)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE transfer_progress SET last_change=?", (old,))
    T.percent = 55.0                      # it moved — clock must restart
    r = ST.check()
    assert r["stalled"] == [] and removed == []
    with db.connect() as c:
        row = c.execute("SELECT percent FROM transfer_progress WHERE id='h2'").fetchone()
    assert row["percent"] == 55.0


def test_stall_season_pack_flips_whole_season(tmp_path, monkeypatch):
    db, ST = _stall_env(tmp_path, monkeypatch)
    from datetime import datetime, timedelta

    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (11,'The Simpsons',1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=11").fetchone()["id"]
        for ep in (1, 2, 3):
            c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                      "VALUES ('episode',?,19,?,?,'missing','grabbed')", (sid, ep, f"E{ep}"))

    class T:
        id = "h3"; name = "The.Simpsons.S19.720p.DSNP.WEB-DL.DDP5.1.H.264"
        percent = 83.7; status = "downloading"

    class FC:
        def list_transfers(self): return [T()]
        def remove(self, tid, delete_data=False): pass
    monkeypatch.setattr(ST, "make_client", lambda *a, **k: FC())

    ST.check()
    old = (datetime.now() - timedelta(hours=ST.STALL_HOURS + 1)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE transfer_progress SET last_change=?", (old,))
    r = ST.check()
    assert r["flipped"] == 3              # the whole grabbed season re-queued
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM wanted WHERE series_id=? "
                      "AND status='wanted'", (sid,)).fetchone()["n"]
    assert n == 3


def test_stall_seeding_and_queued_untouched(tmp_path, monkeypatch):
    db, ST = _stall_env(tmp_path, monkeypatch)

    class Seed:
        id = "s"; name = "Done.S01E01"; percent = 100.0; status = "seeding"

    class Queued:
        id = "q"; name = "Waiting.S01E01"; percent = 0.0; status = "queued"

    class FC:
        def list_transfers(self): return [Seed(), Queued()]
        def remove(self, tid, delete_data=False): raise AssertionError("must not remove")
    monkeypatch.setattr(ST, "make_client", lambda *a, **k: FC())
    r = ST.check()
    assert r["checked"] == 0 and r["stalled"] == []


# ---------------- season-pack ownership guard ----------------
def _pack_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    monkeypatch.setenv("HUNT_MAX_PER_RUN", "5")
    monkeypatch.setenv("HUNT_MAX_ACTIVE", "10")
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import scheduler as SCH
    importlib.reload(SCH)
    return db, SCH


def _mk_series(db, title, season, aired, missing_eps, reason="missing"):
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,total_seasons,monitored) "
                  "VALUES ((SELECT COALESCE(MAX(tmdb_id),0)+1 FROM series),?,?,1)",
                  (title, season))
        sid = c.execute("SELECT id FROM series WHERE title=?", (title,)).fetchone()["id"]
        for e in range(1, aired + 1):
            c.execute("INSERT INTO series_episodes (series_id,season,episode,title,air_date) "
                      "VALUES (?,?,?,?,'2020-01-01')", (sid, season, e, f"E{e}"))
        for e in missing_eps:
            c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                      "VALUES ('episode',?,?,?,?,?,'wanted')", (sid, season, e, f"E{e}", reason))
    return sid


class _FA:
    id = "a"; name = "x"; duplicate = False


class _FC:
    def list_transfers(self): return []
    def add(self, *a, **k): return _FA()


def test_pack_skipped_when_mostly_owned(tmp_path, monkeypatch):
    """Own 8 of 10 aired episodes -> the 2 missing hunt individually; the
    season pack (which would re-download the 8) must NOT be grabbed."""
    db, SCH = _pack_env(tmp_path, monkeypatch)
    _mk_series(db, "Resident Alien", 4, aired=10, missing_eps=[9, 10])
    GB = 1024 ** 3
    def fake_search(url, key, idx, query, cat, limit, timeout):
        if "S04E" in query:      # per-episode searches
            return [{"title": f"Resident Alien {query.split()[-1]} 1080p WEB-DL",
                     "href": "magnet:ep", "seeders": 50, "size": GB,
                     "badges": {"res": "1080p", "source": "WEB-DL"}}]
        return [{"title": "Resident Alien S04 1080p AMZN WEB-DL", "href": "magnet:pack",
                 "seeders": 500, "size": 14 * GB, "badges": {"res": "1080p", "source": "WEB-DL"}}]
    SCH.searchmod.search = fake_search
    SCH.make_client = lambda *a, **k: _FC()
    r = SCH.hunt_wanted()
    grabbed = [d["grabbed"] for d in r["details"] if d.get("grabbed")]
    assert all("S04E" in g for g in grabbed), grabbed     # episodes, not the pack
    assert not any(d.get("reason") == "pack" for d in r["details"])


def test_pack_used_when_season_fully_missing(tmp_path, monkeypatch):
    db, SCH = _pack_env(tmp_path, monkeypatch)
    _mk_series(db, "Family Guy", 13, aired=10, missing_eps=list(range(1, 11)))
    GB = 1024 ** 3
    SCH.searchmod.search = lambda *a, **k: [
        {"title": "Family Guy S13 1080p WEB-DL", "href": "magnet:pack",
         "seeders": 300, "size": 8 * GB, "badges": {"res": "1080p", "source": "WEB-DL"}}]
    SCH.make_client = lambda *a, **k: _FC()
    r = SCH.hunt_wanted()
    packs = [d for d in r["details"] if d.get("reason") == "pack" and d.get("grabbed")]
    assert len(packs) == 1 and packs[0]["covers"] == 10


def test_upgrade_wants_never_trigger_packs(tmp_path, monkeypatch):
    """A 720p library with a 1080p profile flags whole seasons as upgrades —
    that must hunt per-episode, never as a full-season re-download."""
    db, SCH = _pack_env(tmp_path, monkeypatch)
    _mk_series(db, "Ted", 2, aired=7, missing_eps=list(range(1, 8)), reason="upgrade")
    GB = 1024 ** 3
    calls = []
    def fake_search(url, key, idx, query, cat, limit, timeout):
        calls.append(query)
        return [{"title": "Ted S02 1080p WEBRip x265", "href": "magnet:pack",
                 "seeders": 400, "size": 6 * GB, "badges": {"res": "1080p", "source": "WEBRip"}}]
    SCH.searchmod.search = fake_search
    SCH.make_client = lambda *a, **k: _FC()
    r = SCH.hunt_wanted()
    assert not any(d.get("reason") == "pack" for d in r["details"])
    assert all("S02E" in q for q in calls)                # only episode searches


def test_hunt_upgrades_env_disables_upgrades(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("HUNT_UPGRADES", "0")
    lib = tmp_path / "lib" / "tvshows" / "Show" / "Season 01"
    lib.mkdir(parents=True)
    (lib / "Show - S01E01 720p.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib, json
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import tmdb as T
    importlib.reload(T)
    T.details = lambda tid, mt: {"seasons": 1, "title": "Show"}
    T.episodes = lambda tid, n: [{"season": 1, "episode": 1, "title": "P",
                                  "air_date": "2020-01-01"}]
    from faucet import series as S
    importlib.reload(S)
    with db.connect() as c:
        pid = c.execute("INSERT INTO profiles (name,min_seeders,resolutions,sources) "
                        "VALUES ('HD',1,?,?)",
                        (json.dumps(["1080p"]), json.dumps(["WEB-DL"]))).lastrowid
    sid = S.add_series(321, "Show", 2020, None, pid)
    r = S.reconcile(sid)
    assert r["upgrades"] == 0 and r["have"] == 1          # 720p kept, no re-grab


# ---------------- hunt-time ownership double-check ----------------
def test_hunt_skips_stale_want_for_owned_episode(tmp_path, monkeypatch):
    """A stale wanted row (mount blip / stall flip) for an episode that IS on
    disk must be cleared, never grabbed."""
    db, SCH = _pack_env(tmp_path, monkeypatch)
    lib = tmp_path / "lib" / "tvshows" / "American Dad" / "Season 20"
    lib.mkdir(parents=True)
    (lib / "American Dad - S20E03.mkv").write_bytes(b"x" * (60 * 1024 * 1024))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    _mk_series(db, "American Dad!", 20, aired=3, missing_eps=[3])   # stale want
    calls = []
    def fake_search(*a, **k):
        calls.append(a[3] if len(a) > 3 else "")
        return [{"title": "American Dad S20E03 1080p WEBRip", "href": "magnet:x",
                 "seeders": 100, "size": 10**9, "badges": {"res": "1080p"}}]
    SCH.searchmod.search = fake_search
    SCH.make_client = lambda *a, **k: _FC()
    r = SCH.hunt_wanted()
    assert r["grabbed"] == 0 and not calls        # never even searched
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM wanted").fetchone()["n"]
    assert n == 0                                  # stale want cleared


def test_prune_skipped_on_mass_disappearance(tmp_path, monkeypatch):
    """If most of the library 'vanishes' in one scan (NAS hiccup), pruning is
    skipped instead of wiping the inventory."""
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    root = tmp_path / "lib"
    tv = root / "tvshows" / "Show" / "Season 01"
    tv.mkdir(parents=True)
    monkeypatch.setenv("LIBRARY_ROOT", str(root))
    import importlib
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    # 20 rows recorded whose files never existed under this root (simulates a
    # subtree the mount stopped serving)
    with db.connect() as c:
        for e in range(1, 21):
            c.execute("INSERT INTO library_episodes (show_name,season,episode,path) "
                      "VALUES ('Show',1,?,?)", (e, str(tv / f"Show - S01E{e:02d}.mkv")))
    s = L.scan()
    assert s.get("pruned") == 0 and s.get("prune_skipped") == 20
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM library_episodes").fetchone()["n"]
    assert n == 20                                 # nothing deleted
    # small-scale deletion still prunes: drop to 5 gone by "restoring" 15 files
    with db.connect() as c:
        c.execute("DELETE FROM library_episodes WHERE episode > 5")
        for e in range(6, 21):
            f = tv / f"Show - S01E{e:02d}.mkv"
            f.write_bytes(b"x" * (60 * 1024 * 1024))
    L.scan()
    s2 = L.scan()
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM library_episodes WHERE episode <= 5").fetchone()["n"]
    assert n == 0                                  # the 5 truly-gone rows pruned


# ---------------- per-episode interactive search ----------------
def test_episode_releases_endpoint(client_app, monkeypatch):
    from faucet import app as appmod, db
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,year,monitored) VALUES (501,'The Office',2005,1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=501").fetchone()["id"]
    GB = 1024 ** 3
    monkeypatch.setattr(appmod.searchmod, "search", lambda *a, **k: [
        {"title": "The Office S03E07 1080p WEB-DL", "href": "magnet:good", "seeders": 80,
         "peers": 5, "size": GB, "size_h": "1.0 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": "WEB-DL", "ext": None}},
        {"title": "The Office US S03 COMPLETE 1080p", "href": "magnet:pack", "seeders": 300,
         "peers": 9, "size": 30 * GB, "size_h": "30 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": None, "ext": None}},
        {"title": "The Office Superfan Episodes S03E07 1080p", "href": "magnet:spin", "seeders": 50,
         "peers": 2, "size": GB, "size_h": "1.0 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": None, "ext": None}}])
    r = client_app.get(f"/api/series/{sid}/episodes/3/7/releases")
    assert r.status_code == 200
    d = r.json()
    assert d["query"] == "The Office S03E07"
    titles = [x["title"] for x in d["releases"]]
    assert titles == ["The Office S03E07 1080p WEB-DL"]   # pack + spin-off filtered
    assert d["considered"] == 3


def test_episode_grab_endpoint(client_app):
    from faucet import db
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,year,monitored) VALUES (502,'Show',2020,1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=502").fetchone()["id"]
        c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                  "VALUES ('episode',?,1,4,'ep','missing','wanted')", (sid,))
    r = client_app.post(f"/api/series/{sid}/episodes/1/4/grab",
                        json={"magnet": "magnet:x", "title": "Show S01E04 1080p WEB"})
    assert r.status_code == 200 and r.json()["status"] == "ok"
    with db.connect() as c:
        w = c.execute("SELECT status FROM wanted WHERE series_id=? AND episode=4", (sid,)).fetchone()
        g = c.execute("SELECT 1 FROM grabbed WHERE title='Show S01E04 1080p WEB'").fetchone()
    assert w["status"] == "grabbed" and g          # hunter won't double-grab


def test_episode_releases_admin_only(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    monkeypatch.setenv("SESSION_SECRET", "test")
    monkeypatch.setenv("JACKETT_API_KEY", "k")
    import importlib
    for m in ["config", "db", "auth", "auth_routes", "app"]:
        importlib.reload(importlib.import_module("faucet." + m))
    from faucet import db, app as appmod
    db.init()
    from fastapi.testclient import TestClient
    admin = TestClient(appmod.app, follow_redirects=False)
    admin.post("/api/auth/register", json={"username": "admin", "password": "adminpass123"})
    admin.post("/api/auth/login", json={"username": "admin", "password": "adminpass123"})
    csrf = admin.cookies.get("faucet_csrf")
    admin.post("/api/admin/users", json={"username": "bob", "password": "bobpass1234",
                                         "role": "user", "status": "active"},
               headers={"X-CSRF-Token": csrf})
    bob = TestClient(appmod.app, follow_redirects=False)
    bob.post("/api/auth/login", json={"username": "bob", "password": "bobpass1234"})
    assert bob.get("/api/series/1/episodes/1/1/releases").status_code == 403
    bcsrf = bob.cookies.get("faucet_csrf")
    assert bob.post("/api/series/1/episodes/1/1/grab", json={"magnet": "m"},
                    headers={"X-CSRF-Token": bcsrf}).status_code == 403


def test_matches_episode_rejects_wrong_episode():
    from faucet.releasematch import matches_episode, episode_numbers
    assert matches_episode("The.Office.S03E07.1080p.WEB-DL", "The Office", 3, 7)
    assert not matches_episode("The.Office.S03E07.1080p.WEB-DL", "The Office", 3, 2)
    assert not matches_episode("The.Office.S04E07.1080p", "The Office", 3, 7)
    # multi-episode releases cover their range
    assert matches_episode("Show.S01E01E02.1080p", "Show", 1, 2)
    assert matches_episode("Show.S01E01-03.1080p", "Show", 1, 3)
    assert matches_episode("Show 1x05 HDTV", "Show", 1, 5)
    assert not matches_episode("Show.S01E01E02.1080p", "Show", 1, 3)
    assert episode_numbers("Show.S02E10-12.720p") == (2, [10, 11, 12])


# ---------------- movie quality upgrades ----------------
def _mov_env(tmp_path, monkeypatch, files):
    monkeypatch.setenv("EVENTS_FILE", str(tmp_path / "ev.jsonl"))
    mv = tmp_path / "lib" / "movies"
    for rel in files:
        f = mv / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * (60 * 1024 * 1024))
    monkeypatch.setenv("LIBRARY_ROOT", str(tmp_path / "lib"))
    import importlib, json
    from faucet import config as cfgmod
    importlib.reload(cfgmod)
    from faucet import db
    importlib.reload(db)
    db.init()
    from faucet import library as L
    importlib.reload(L)
    L.scan()
    from faucet import movies as M
    importlib.reload(M)
    with db.connect() as c:
        pid = c.execute("INSERT INTO profiles (name,min_seeders,resolutions,sources) "
                        "VALUES ('HD',0,?,?)",
                        (json.dumps(["1080p"]), json.dumps(["WEB-DL"]))).lastrowid
    return db, L, M, pid


def test_movie_cam_flags_upgrade(tmp_path, monkeypatch):
    """A telesync file (Zootopia 2 case) must flag the movie for upgrade even
    though its name claims 1080p."""
    db, L, M, pid = _mov_env(tmp_path, monkeypatch,
                             ["Zootopia 2 (2025)/Zootopia 2 2025 1080p TS EN-RGB.mp4"])
    mid = M.add_movie(11, "Zootopia 2", 2025, None, pid)
    r = M.reconcile(mid)
    assert r["have"] is True and r["upgrade"] is True
    with db.connect() as c:
        w = c.execute("SELECT reason,status FROM wanted WHERE kind='movie' AND series_id=?",
                      (mid,)).fetchone()
        src = c.execute("SELECT source FROM library_movies").fetchone()["source"]
    assert w["reason"] == "upgrade" and w["status"] == "wanted" and src == "CAM"


def test_movie_720p_upgrades_and_clears_when_satisfied(tmp_path, monkeypatch):
    db, L, M, pid = _mov_env(tmp_path, monkeypatch,
                             ["Rags (2012)/Rags.2012.720p.WEB-DL.x264.mkv"])
    mid = M.add_movie(12, "Rags", 2012, None, pid)
    assert M.reconcile(mid)["upgrade"] is True
    # the better copy lands on disk -> want retired, better file kept
    f = tmp_path / "lib" / "movies" / "Rags (2012)" / "Rags.2012.1080p.WEB-DL.x264.mkv"
    f.write_bytes(b"x" * (60 * 1024 * 1024))
    L.scan()
    r = M.reconcile(mid)
    assert r["have"] is True and r["upgrade"] is False
    with db.connect() as c:
        row = c.execute("SELECT quality FROM library_movies WHERE title='Rags'").fetchone()
        n = c.execute("SELECT COUNT(*) AS n FROM wanted WHERE kind='movie' AND series_id=?",
                      (mid,)).fetchone()["n"]
    assert row["quality"] == "1080p" and n == 0
    # rescans don't regress to the worse file
    L.scan(force=True)
    with db.connect() as c:
        assert c.execute("SELECT quality FROM library_movies WHERE title='Rags'").fetchone()["quality"] == "1080p"


def test_movie_upgrade_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HUNT_UPGRADES", "0")
    db, L, M, pid = _mov_env(tmp_path, monkeypatch,
                             ["Rags (2012)/Rags.2012.720p.WEB-DL.mkv"])
    mid = M.add_movie(13, "Rags", 2012, None, pid)
    r = M.reconcile(mid)
    assert r["have"] is True and r["upgrade"] is False


def test_hunt_allows_movie_upgrade_want(tmp_path, monkeypatch):
    """The stale-want ownership guard must NOT eat movie upgrade wants."""
    db, SCH = _pack_env(tmp_path, monkeypatch)
    with db.connect() as c:
        c.execute("INSERT INTO movies (tmdb_id,title,year,monitored,status) "
                  "VALUES (44,'Rags',2012,1,'have')")
        mid = c.execute("SELECT id FROM movies WHERE tmdb_id=44").fetchone()["id"]
        c.execute("INSERT INTO wanted (kind,series_id,title,reason,status) "
                  "VALUES ('movie',?,?,'upgrade','wanted')", (mid, "Rags 2012"))
    GB = 1024 ** 3
    SCH.searchmod.search = lambda *a, **k: [
        {"title": "Rags.2012.1080p.WEB-DL.x264", "href": "magnet:up", "seeders": 40,
         "size": 2 * GB, "badges": {"res": "1080p", "source": "WEB-DL"}}]
    SCH.make_client = lambda *a, **k: _FC()
    r = SCH.hunt_wanted()
    grabbed = [d["grabbed"] for d in r["details"] if d.get("grabbed")]
    assert grabbed == ["Rags.2012.1080p.WEB-DL.x264"]


# ---------------- discover + calendar endpoints ----------------
def test_discover_endpoint_marks_library(client_app, monkeypatch):
    from faucet import app as appmod, db
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (777,'Known Show',1)")
    monkeypatch.setattr(appmod.tmdbmod, "enabled", lambda: True)
    monkeypatch.setattr(appmod.tmdbmod, "discover", lambda k, l: [
        {"tmdb_id": 777, "media_type": "tv", "title": "Known Show", "year": 2020,
         "overview": "", "poster": None, "rating": 8.0, "date": "2020-01-01"},
        {"tmdb_id": 888, "media_type": "tv", "title": "New Show", "year": 2026,
         "overview": "", "poster": None, "rating": 7.0, "date": "2026-01-01"}])
    d = client_app.get("/api/meta/discover?kind=tv&list=trending").json()
    by = {r["tmdb_id"]: r for r in d["results"]}
    assert by[777]["in_library"] is True and by[777]["library_id"]
    assert by[888]["in_library"] is False


def test_calendar_endpoint(client_app):
    from faucet import db
    from datetime import date, timedelta
    today = date.today()
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (901,'Cal Show',1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=901").fetchone()["id"]
        for off, ep in ((-1, 1), (0, 2), (3, 3)):
            c.execute("INSERT INTO series_episodes (series_id,season,episode,title,air_date) "
                      "VALUES (?,1,?,?,?)",
                      (sid, ep, f"E{ep}", (today + timedelta(days=off)).isoformat()))
        c.execute("INSERT INTO library_episodes (show_name,season,episode,path) "
                  "VALUES ('Cal Show',1,1,'/x1.mkv')")
    d = client_app.get("/api/calendar?past=7&days=14").json()
    eps = [e for e in d["episodes"] if e["title"] == "Cal Show"]
    st = {e["episode"]: e["status"] for e in eps}
    assert st[1] == "have" and st[2] == "missing" and st[3] == "upcoming"


# ---------------- season-pack interactive search ----------------
def test_season_releases_and_grab(client_app, monkeypatch):
    from faucet import app as appmod, db
    with db.connect() as c:
        c.execute("INSERT INTO series (tmdb_id,title,monitored) VALUES (902,'Family Guy',1)")
        sid = c.execute("SELECT id FROM series WHERE tmdb_id=902").fetchone()["id"]
        for ep in (1, 2, 3):
            c.execute("INSERT INTO wanted (kind,series_id,season,episode,title,reason,status) "
                      "VALUES ('episode',?,13,?,?,'missing','wanted')", (sid, ep, f"E{ep}"))
    GB = 1024 ** 3
    monkeypatch.setattr(appmod.searchmod, "search", lambda *a, **k: [
        {"title": "Family Guy S13 1080p WEB-DL", "href": "magnet:p", "seeders": 100,
         "peers": 4, "size": 9 * GB, "size_h": "9 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": "WEB-DL", "ext": None}},
        {"title": "Family Guy S13E02 1080p", "href": "magnet:e", "seeders": 60,
         "peers": 2, "size": GB, "size_h": "1 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": None, "ext": None}},
        {"title": "Family Guy S12 1080p WEB-DL", "href": "magnet:w", "seeders": 90,
         "peers": 2, "size": 9 * GB, "size_h": "9 GB", "tracker": "t",
         "badges": {"res": "1080p", "source": "WEB-DL", "ext": None}}])
    d = client_app.get(f"/api/series/{sid}/seasons/13/releases").json()
    assert [r["title"] for r in d["releases"]] == ["Family Guy S13 1080p WEB-DL"]
    r = client_app.post(f"/api/series/{sid}/seasons/13/grab",
                        json={"magnet": "magnet:p", "title": "Family Guy S13 1080p WEB-DL"})
    assert r.status_code == 200
    from faucet import db as _db
    with _db.connect() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM wanted WHERE series_id=? "
                      "AND status='grabbed'", (sid,)).fetchone()["n"]
    assert n == 3                                   # whole season flipped
