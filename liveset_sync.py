"""Lädt neue Livesets von YouTube-Kanälen herunter."""
import argparse
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import yaml
import yt_dlp

log = logging.getLogger("liveset-sync")
# yt-dlp-Fehler kommen als Exception an und werden dort geloggt
silent = logging.getLogger("yt-dlp")
silent.addHandler(logging.NullHandler())
silent.propagate = False

FORMATS = ("audio", "video", "both")
DEFAULTS = {
    "format": "both", "min_minutes": 20, "max_height": 1080,
    "since": date(2026, 1, 1), "scan_limit": 200, "include": [], "exclude": [],
}
BASE_OPTS = {
    "logger": silent, "quiet": True, "no_warnings": True, "noprogress": True,
    "js_runtimes": {"deno": {}, "node": {}},
}
CHANNEL_URL = re.compile(
    r"(?:https?://)?(?:(?:www\.|m\.)?youtube\.com/)?"
    r"(@[^/?#\s]+|channel/UC[\w-]{22}|c/[^/?#\s]+|user/[^/?#\s]+)(?:[/?#].*)?")


def load_config(path):
    path = Path(path).resolve()
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key in ("output_dir", "state_dir", "tmp_dir"):
        value = os.environ.get(f"LIVESET_{key.upper()}") or cfg.get(key)
        cfg[key] = path.parent / value if value else cfg["state_dir"] / "tmp"
    cfg["defaults"] = {**DEFAULTS, **(cfg.get("defaults") or {})}
    for entry in [cfg["defaults"], *(cfg.get("channels") or [])]:
        if entry.get("format", "both") not in FORMATS:
            raise ValueError(f"Ungültiges format: {entry['format']!r}")
        if not isinstance(entry.get("since", date.min), date):
            raise ValueError(f"since muss ein Datum JJJJ-MM-TT sein: {entry['since']!r}")
    return cfg


def channel_url(text):
    """Macht aus @handle oder einer beliebigen Kanal-URL die Grundadresse."""
    m = CHANNEL_URL.fullmatch(text.strip())
    if not m:
        raise ValueError("Bitte eine YouTube-Kanaladresse oder ein @Handle angeben")
    return f"https://www.youtube.com/{m[1]}"


def is_liveset(entry, ch):
    """Vorauswahl anhand der Kanalliste (Dauer, Titel, Live-Status)."""
    if entry.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        return False  # wird beim nächsten Lauf erneut geprüft
    if (entry.get("duration") or 0) < ch["min_minutes"] * 60:
        return False
    title = (entry.get("title") or "").lower()
    if any(str(w).lower() in title for w in ch["exclude"]):
        return False
    return not ch["include"] or any(str(w).lower() in title for w in ch["include"])


def safe_name(text, limit=120):
    """Dateiname, der auf Windows, OneDrive und FAT32 gültig ist."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", text)
    return re.sub(r"\s+", " ", text).strip()[:limit].rstrip(" .") or "unbenannt"


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class State:
    """SQLite-Datenbank mit Videos, Kanälen und Läufen."""

    def __init__(self, cfg):
        cfg["state_dir"].mkdir(parents=True, exist_ok=True)
        self.defaults = cfg["defaults"]
        self.db = sqlite3.connect(cfg["state_dir"] / "state.db", timeout=15)
        self.db.row_factory = sqlite3.Row
        if self.db.execute("PRAGMA user_version").fetchone()[0] < 1:
            self._create(cfg.get("channels") or [])

    def _create(self, seed):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("PRAGMA user_version").fetchone()[0] >= 1:
                return  # ein anderer Prozess war schneller
            self.db.execute("""CREATE TABLE IF NOT EXISTS videos (
                id TEXT PRIMARY KEY, title TEXT, channel TEXT, upload_date TEXT,
                downloaded_at TEXT, error TEXT)""")
            self.db.execute("ALTER TABLE videos ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            self.db.execute("ALTER TABLE videos ADD COLUMN bytes INTEGER")
            self.db.execute("""CREATE TABLE channels (
                id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, name TEXT, settings TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, last_checked TEXT, error TEXT)""")
            self.db.execute("""CREATE TABLE runs (
                id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT,
                downloaded INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, note TEXT)""")
            for entry in seed:
                self._insert_channel(entry["url"], None, entry)
            self.db.execute("PRAGMA user_version = 1")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def rows(self, sql, *args):
        return [dict(r) for r in self.db.execute(sql, args)]

    def execute(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args)

    # Kanäle
    def _insert_channel(self, url, name, settings):
        settings = {k: v for k, v in settings.items() if k in DEFAULTS}
        return self.db.execute("INSERT INTO channels (url, name, settings) VALUES (?,?,?)",
                               (channel_url(url), name, json.dumps(settings, default=str))).lastrowid

    def add_channel(self, url, name, settings):
        with self.db:
            return self._insert_channel(url, name, settings)

    def channels(self):
        """Am längsten nicht geprüfte zuerst, damit das Limit alle Kanäle drankommen lässt."""
        result = []
        for row in self.rows("SELECT * FROM channels ORDER BY last_checked, id"):
            ch = {**self.defaults, **json.loads(row.pop("settings")), **row}
            if isinstance(ch["since"], str):
                ch["since"] = date.fromisoformat(ch["since"])
            result.append(ch)
        return result

    # Videos
    def video(self, video_id):
        return self.db.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone()

    def save_info(self, info):
        self.execute("""INSERT INTO videos (id, title, channel, upload_date) VALUES (?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET title=excluded.title,
            channel=COALESCE(excluded.channel, channel),
            upload_date=COALESCE(excluded.upload_date, upload_date)""",
            info["id"], info.get("title"), info.get("channel"), info.get("upload_date"))

    def save_done(self, info, size):
        self.save_info(info)
        self.execute("UPDATE videos SET downloaded_at=?, bytes=?, error=NULL WHERE id=?",
                     now(), size, info["id"])

    def save_error(self, info, error):
        self.save_info(info)
        self.execute("UPDATE videos SET error=?, attempts=attempts+1 WHERE id=?",
                     error, info["id"])


def extract(url, **opts):
    with yt_dlp.YoutubeDL({**BASE_OPTS, **opts}) as ydl:
        return ydl.extract_info(url, download=False)


def list_channel(url, limit):
    """Kanalname sowie neueste Videos und vergangene Streams, jeweils neueste zuerst."""
    tabs, name = [], None
    for tab in ("videos", "streams"):
        try:
            info = extract(f"{url}/{tab}", extract_flat=True, playlist_items=f"1:{limit}")
            tabs.append(list(info["entries"]))
            name = name or info.get("channel")
        except yt_dlp.utils.DownloadError as e:
            if f"does not have a {tab} tab" not in str(e):
                raise
    if not tabs:
        raise RuntimeError("Kanal hat weder Videos noch Streams")
    return name, tabs


def fetch_info(video_id):
    return extract(f"https://www.youtube.com/watch?v={video_id}")


def find_new(ch, state, max_attempts):
    """Liefert (Video, Fehler) ab `since`; bricht je Liste beim ersten älteren ab."""
    since = ch["since"].strftime("%Y%m%d")
    name, tabs = list_channel(ch["url"], ch["scan_limit"])
    state.execute("UPDATE channels SET name=COALESCE(?, name) WHERE id=?", name, ch["id"])
    for entries in tabs:
        for entry in entries:
            if not is_liveset(entry, ch):
                continue
            known = state.video(entry["id"])
            if known and (known["downloaded_at"] or known["attempts"] >= max_attempts):
                continue
            if known and known["upload_date"]:
                info = {**entry, "upload_date": known["upload_date"]}
            else:
                try:
                    info = fetch_info(entry["id"])
                except yt_dlp.utils.DownloadError as e:
                    yield {**entry, "channel": name}, str(e)
                    continue
                state.save_info(info)
            if info["upload_date"] < since:
                break
            yield info, None


def write_media(src, thumb, dest, info, video):
    """Schreibt Datei mit Tags (und Cover bei Audio) ohne Neukodierung."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    if thumb and not video:
        cmd += ["-i", str(thumb), "-map", "0:a:0", "-map", "1:v:0",
                "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"] if video else ["-map", "0:a:0"]
    d = info["upload_date"]
    tags = {"title": info["title"], "artist": info["channel"], "album": info["channel"],
            "date": f"{d[:4]}-{d[4:6]}-{d[6:]}",
            "comment": f"https://www.youtube.com/watch?v={info['id']}"}
    for key, value in tags.items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(part)]
    try:
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, encoding="utf-8")
        part.replace(dest)  # Zielordner enthält nie halbfertige Dateien unter Endnamen
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"ffmpeg: {e.stderr.strip()}") from e
    finally:
        part.unlink(missing_ok=True)
    return dest.stat().st_size


def download(video_id, ch, cfg, report):
    """Lädt ein Video, legt die Dateien ab und liefert (Infos, Bytes)."""
    work = cfg["tmp_dir"] / video_id
    work.mkdir(parents=True, exist_ok=True)
    last = 0

    def hook(d):
        nonlocal last
        if d["status"] != "downloading" or time.monotonic() - last < 1:
            return
        last = time.monotonic()
        is_video = d["info_dict"].get("vcodec") not in (None, "none")
        report(phase="Lade Video" if is_video else "Lade Audio", done=d.get("downloaded_bytes"),
               total=d.get("total_bytes") or d.get("total_bytes_estimate"),
               speed=d.get("speed"), eta=d.get("eta"))

    # H.264/AAC spielt praktisch jeder Fernseher und jedes Handy ab
    fmt = ("ba[ext=m4a]/b[ext=mp4]" if ch["format"] == "audio" else
           f"bv[vcodec^=avc1][height<={ch['max_height']}]+ba[ext=m4a]/"
           f"b[ext=mp4][height<={ch['max_height']}]")
    opts = {**BASE_OPTS, "format": fmt, "merge_output_format": "mp4",
            "outtmpl": str(work / "source.%(ext)s"), "writethumbnail": True, "retries": 5,
            "progress_hooks": [hook],
            "postprocessors": [{"key": "FFmpegThumbnailsConvertor", "format": "jpg"}]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}")
    report(phase="Speichere")
    src = Path(info["requested_downloads"][0]["filepath"])
    thumb = work / "source.jpg"
    thumb = thumb if thumb.exists() else None
    d = info["upload_date"]
    name = f"{d[:4]}-{d[4:6]}-{d[6:]} {safe_name(info['title'])} [{info['id']}]"
    channel = safe_name(info["channel"])
    size = 0
    if ch["format"] != "audio":
        size += write_media(src, thumb, cfg["output_dir"] / "video" / channel / f"{name}.mp4",
                            info, True)
    if ch["format"] != "video":
        size += write_media(src, thumb, cfg["output_dir"] / "audio" / channel / f"{name}.m4a",
                            info, False)
    shutil.rmtree(work)  # bei Fehlern bleibt der Ordner, der Download wird fortgesetzt
    return info, size


def run(cfg, dry_run=False, since=None, report=lambda **_: None):
    """Prüft alle aktiven Kanäle; gibt (Anzahl geladen, Anzahl Fehler) zurück."""
    with State(cfg) as state:
        run_id = None if dry_run else state.execute(
            "INSERT INTO runs (started_at) VALUES (?)", now()).lastrowid
        counts = {"done": 0, "errors": 0}
        note = _run(cfg, state, counts, dry_run, since, report)
        if note:
            log.info(note)
        if run_id:
            state.execute("UPDATE runs SET finished_at=?, downloaded=?, errors=?, note=? WHERE id=?",
                          now(), counts["done"], counts["errors"], note, run_id)
    return counts["done"], counts["errors"]


def _run(cfg, state, counts, dry_run, since, report):
    limit = cfg.get("max_downloads_per_run", 10)
    min_free = cfg.get("min_free_gb", 0)
    tried = 0
    cfg["output_dir"].mkdir(parents=True, exist_ok=True)
    for ch in state.channels():
        if not ch["enabled"]:
            continue
        if since:
            ch["since"] = since
        name = ch["name"] or ch["url"]
        log.info("Prüfe %s", name)
        report(phase="Prüfe Kanal", title=name)
        state.execute("UPDATE channels SET last_checked=?, error=NULL WHERE id=?", now(), ch["id"])
        try:
            for info, error in find_new(ch, state, cfg.get("max_attempts", 5)):
                if tried >= limit:
                    return f"Limit von {limit} erreicht, Rest folgt beim nächsten Lauf"
                tried += 1
                if dry_run:
                    log.info("Würde laden: %s %s", info.get("upload_date"), info["title"])
                    continue
                if not error:
                    if shutil.disk_usage(cfg["output_dir"]).free < min_free * 1e9:
                        return f"Angehalten: weniger als {min_free} GB frei"
                    if tried > 1:
                        report(phase="Pause", title=info["title"])
                        time.sleep(cfg.get("sleep_seconds", 15))
                    log.info("Lade %s", info["title"])
                    report(phase="Starte", title=info["title"])
                    try:
                        full, size = download(info["id"], ch, cfg,
                                              lambda **k: report(title=info["title"], **k))
                        state.save_done(full, size)
                        counts["done"] += 1
                        continue
                    except Exception as e:  # ein defektes Video darf den Lauf nicht stoppen
                        error = str(e)
                log.error("%s: %s", info["title"], error)
                state.save_error(info, error)
                counts["errors"] += 1
        except Exception as e:  # ebenso ein nicht erreichbarer Kanal
            log.error("%s: %s", name, e)
            state.execute("UPDATE channels SET error=? WHERE id=?", str(e), ch["id"])
            counts["errors"] += 1
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("-c", "--config", default="config.yaml")
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts laden")
    p.add_argument("--since", type=date.fromisoformat, help="überschreibt since (JJJJ-MM-TT)")
    p.add_argument("--limit", type=int, help="überschreibt max_downloads_per_run")
    p.add_argument("--progress", action="store_true", help="Fortschritt als JSON-Zeilen ausgeben")
    args = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    if args.limit is not None:
        cfg["max_downloads_per_run"] = args.limit
    report = (lambda **k: print(json.dumps(k), flush=True)) if args.progress else (lambda **_: None)
    done, errors = run(cfg, args.dry_run, args.since, report)
    log.info("Fertig: %d geladen, %d Fehler", done, errors)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
