import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import liveset_sync as ls
import web

CH = {**ls.DEFAULTS, "exclude": ["aftermovie"]}


# Echte Einträge von @intentsfestival
@pytest.mark.parametrize("duration,title,expected", [
    (3568, "The Straikerz vs Damaxy vs Detailed | Intents Festival 2026", True),
    (1619, "BMBERJCK vs Revelation: Ascension LIVE | Intents Festival 2026", True),
    (1111, "Saturday Endshow - Intents Festival 2026 - Rise of Titans", False),
    (182, "Sickmode & Odium - MAKE ME FEEL", False),
    (1900, "Intents Festival 2026 | Official Aftermovie", False),
    (None, "Ohne Dauer", False),
])
def test_filter(duration, title, expected):
    assert ls.is_liveset({"duration": duration, "title": title}, CH) is expected


def test_running_stream_and_include():
    e = {"duration": 4000, "title": "Set", "live_status": "is_live"}
    assert not ls.is_liveset(e, CH)
    e["live_status"] = "was_live"
    assert ls.is_liveset(e, CH)
    assert not ls.is_liveset(e, {**CH, "include": ["festival"]})


def test_safe_name():
    assert ls.safe_name('A: B | C/D?  "x".') == "A- B - C-D- -x-"


@pytest.mark.parametrize("text", ["@abc", "youtube.com/@abc", "https://www.youtube.com/@abc/videos",
                                  " https://m.youtube.com/@abc?si=1 "])
def test_channel_url(text):
    assert ls.channel_url(text) == "https://www.youtube.com/@abc"


@pytest.mark.parametrize("text", ["", "abc", "https://evil.example/@abc", "https://youtube.com/watch?v=1",
                                  "file:///etc/passwd"])
def test_channel_url_rejects(text):
    with pytest.raises(ValueError):
        ls.channel_url(text)


@pytest.fixture
def env(tmp_path, monkeypatch):
    dates = {"new": "20260701", "bad": "20260620", "old": "20250601", "older": "20250101"}
    fetched = []

    def fetch(i):
        fetched.append(i)
        return {"id": i, "title": i, "channel": "K", "upload_date": dates[i]}

    def download(i, ch, cfg, report):
        report(phase="Lade Video", done=1, total=2)
        if i == "bad":
            raise RuntimeError("kaputt")
        return {"id": i, "title": i, "channel": "K", "upload_date": dates[i]}, 42

    monkeypatch.setattr(ls, "list_channel", lambda url, limit: (
        "Kanal", [[{"id": i, "title": i, "duration": 3600} for i in dates]]))
    monkeypatch.setattr(ls, "fetch_info", fetch)
    monkeypatch.setattr(ls, "download", download)
    cfg = {"state_dir": tmp_path / "s", "output_dir": tmp_path / "o", "tmp_dir": tmp_path / "t",
           "sleep_seconds": 0, "max_attempts": 3, "run_at": "03:00", "defaults": ls.DEFAULTS,
           "channels": [{"url": "@k"}]}
    return cfg, fetched


def test_run_retries_failures_then_gives_up(env):
    cfg, fetched = env
    assert ls.run(cfg) == (1, 1)
    assert fetched == ["new", "bad", "old"]
    assert [ls.run(cfg) for _ in range(3)] == [(0, 1), (0, 1), (0, 0)]
    assert len(fetched) == 3  # Daten kommen aus der Datenbank
    with ls.State(cfg) as s:
        assert s.rows("SELECT downloaded, errors FROM runs")[0] == {"downloaded": 1, "errors": 1}


def test_dry_run_records_nothing(env):
    cfg, _ = env
    assert ls.run(cfg, dry_run=True) == (0, 0)
    with ls.State(cfg) as s:
        assert not s.rows("SELECT * FROM runs")
    assert ls.run(cfg)[0] == 1


def test_limit_and_disk_space(env):
    cfg, _ = env
    assert ls.run({**cfg, "min_free_gb": 10**9}) == (0, 0)
    assert ls.run({**cfg, "max_downloads_per_run": 1}) == (1, 0)


def test_limit_rotates_channels(env):
    cfg, _ = env
    with ls.State(cfg) as s:
        s.add_channel("@zwei", None, {})
        s.execute("UPDATE channels SET last_checked='2026-01-01' WHERE id=1")
        assert [c["id"] for c in s.channels()] == [2, 1]


def test_migrates_first_database(env):
    cfg, _ = env
    cfg["state_dir"].mkdir()
    db = sqlite3.connect(cfg["state_dir"] / "state.db")
    db.execute("CREATE TABLE videos (id TEXT PRIMARY KEY, title TEXT, channel TEXT,"
               " upload_date TEXT, downloaded_at TEXT, error TEXT)")
    db.execute("INSERT INTO videos VALUES ('new','new','K','20260701','2026-12-25 11:00:00',NULL)")
    db.commit()
    db.close()
    assert ls.run(cfg) == (0, 1)  # "new" gilt weiter als geladen


@pytest.fixture
def client(env):
    cfg, _ = env

    class FakeRunner:
        current = None
        def start(self): return True
        def cancel(self): pass
    return web.create_app(cfg, FakeRunner()).test_client()


def test_channel_api(client):
    assert client.post("/api/channels", json={"url": "@neu", "format": "audio", "include": "live, set"}).status_code == 201
    assert client.post("/api/channels", json={"url": "youtube.com/@neu"}).status_code == 409
    assert client.post("/api/channels", json={"url": "quatsch"}).status_code == 400
    assert client.post("/api/channels", json={"url": "@x", "since": "gestern"}).status_code == 400
    ch = next(c for c in client.get("/api/state").json["channels"] if c["url"].endswith("@neu"))
    assert (ch["name"], ch["format"], ch["include"]) == ("Kanal", "audio", ["live", "set"])
    client.patch(f"/api/channels/{ch['id']}", json={"enabled": False})
    assert not next(c for c in client.get("/api/state").json["channels"] if c["id"] == ch["id"])["enabled"]
    client.delete(f"/api/channels/{ch['id']}", json={})
    assert len(client.get("/api/state").json["channels"]) == 1


def test_foreign_forms_are_rejected(client):
    assert client.post("/api/run", data="x").status_code == 415
    assert client.get("/").status_code == 200


def test_next_run():
    assert web.next_run("03:00", datetime(2026, 12, 25, 2)) == datetime(2026, 12, 25, 3)
    assert web.next_run("03:00", datetime(2026, 12, 25, 3)) == datetime(2026, 12, 26, 3)
