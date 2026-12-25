"""Weboberfläche und Zeitplan. Downloads laufen als eigener Prozess (liveset_sync.py)."""
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from waitress import serve

import liveset_sync as ls

log = logging.getLogger("web")


def next_run(run_at, after):
    hour, minute = map(int, run_at.split(":"))
    t = after.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return t if t > after else t + timedelta(days=1)


class Runner:
    """Startet höchstens einen Lauf gleichzeitig und merkt sich dessen Fortschritt."""

    def __init__(self, cfg, config_path):
        self.cfg, self.config_path = cfg, str(config_path)
        self.lock = threading.Lock()
        self.current = None  # dict, solange ein Lauf aktiv ist
        self.proc = None
        self.cancelled = False
        self.close_open_runs("Durch Neustart unterbrochen")

    def close_open_runs(self, note):
        with ls.State(self.cfg) as s:
            s.execute("UPDATE runs SET finished_at=?, note=? WHERE finished_at IS NULL",
                      ls.now(), note)

    def start(self):
        with self.lock:
            if self.current is not None:
                return False
            self.current = {"phase": "Starte"}
            self.cancelled = False
        threading.Thread(target=self._work, daemon=True).start()
        return True

    def _spawn(self, cmd, **kw):
        with self.lock:
            if self.cancelled:
                return None
            # eigene Prozessgruppe, damit Abbrechen auch ffmpeg beendet
            self.proc = subprocess.Popen(cmd, start_new_session=os.name == "posix", **kw)
        return self.proc

    def _work(self):
        try:
            if os.environ.get("LIVESET_AUTO_UPDATE") == "1":
                self.current = {"phase": "Aktualisiere yt-dlp"}
                p = self._spawn([sys.executable, "-m", "pip", "install", "-q", "-U",
                                 "--disable-pip-version-check", "yt-dlp[default]"])
                if p and p.wait() != 0:
                    log.warning("yt-dlp-Update fehlgeschlagen, nutze vorhandene Version")
            p = self._spawn([sys.executable, str(Path(ls.__file__)), "-c", self.config_path,
                             "--progress"], stdout=subprocess.PIPE, text=True, encoding="utf-8")
            if p:
                with p.stdout:
                    for line in p.stdout:
                        self.current = json.loads(line)
                p.wait()
        except Exception:
            log.exception("Lauf fehlgeschlagen")
        finally:
            self.close_open_runs("Abgebrochen" if self.cancelled else "Unerwartet beendet")
            with self.lock:
                self.current = self.proc = None

    def cancel(self):
        with self.lock:
            if self.current is None:
                return
            self.cancelled = True
            if self.proc and self.proc.poll() is None:
                if os.name == "posix":
                    os.killpg(self.proc.pid, signal.SIGTERM)
                else:
                    self.proc.terminate()


def parse_channel(data, defaults):
    """Prüft die Formulareingaben und liefert (url, settings)."""
    url = ls.channel_url(str(data.get("url") or ""))
    words = lambda key: [w.strip() for w in str(data.get(key) or "").split(",") if w.strip()]
    settings = {
        "format": data.get("format") or defaults["format"],
        "min_minutes": int(data.get("min_minutes") or defaults["min_minutes"]),
        "since": date.fromisoformat(data.get("since") or str(defaults["since"])).isoformat(),
        "include": words("include"),
        "exclude": words("exclude"),
    }
    if settings["format"] not in ls.FORMATS:
        raise ValueError("Ungültiges Format")
    if settings["min_minutes"] < 0:
        raise ValueError("Mindestlänge darf nicht negativ sein")
    return url, settings


def create_app(cfg, runner):
    app = Flask(__name__)

    @app.before_request
    def json_only():
        # JSON erzwingt bei fremden Webseiten einen CORS-Preflight, den wir nie erlauben
        if request.method != "GET" and not request.is_json:
            return jsonify(error="JSON erwartet"), 415

    @app.get("/")
    def index():
        return render_template("index.html", defaults=cfg["defaults"])

    @app.get("/api/state")
    def state():
        with ls.State(cfg) as s:
            channels = sorted(s.channels(), key=lambda c: (c["name"] or c["url"]).lower())
            for c in channels:
                c["since"] = c["since"].isoformat()
            runs = s.rows("SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1")
            videos = s.rows("""SELECT id, title, channel, upload_date, downloaded_at, bytes FROM videos
                WHERE downloaded_at IS NOT NULL ORDER BY downloaded_at DESC LIMIT 50""")
            errors = s.rows("""SELECT id, title, channel, error, attempts FROM videos
                WHERE error IS NOT NULL ORDER BY attempts DESC, title LIMIT 50""")
        try:
            free = shutil.disk_usage(cfg["output_dir"]).free
        except OSError:
            free = None
        return jsonify(current=runner.current, last_run=runs[0] if runs else None,
                       next_run=next_run(cfg["run_at"], datetime.now()).strftime("%Y-%m-%d %H:%M:%S"),
                       free=free, channels=channels, videos=videos, errors=errors,
                       max_attempts=cfg.get("max_attempts", 5))

    @app.post("/api/run")
    def start():
        return ("", 204) if runner.start() else (jsonify(error="Es läuft bereits ein Lauf"), 409)

    @app.post("/api/cancel")
    def cancel():
        runner.cancel()
        return "", 204

    @app.post("/api/retry")
    def retry():
        with ls.State(cfg) as s:
            s.execute("UPDATE videos SET attempts=0, error=NULL WHERE error IS NOT NULL")
        return "", 204

    @app.post("/api/channels")
    def add_channel():
        try:
            url, settings = parse_channel(request.get_json(), cfg["defaults"])
            name, _ = ls.list_channel(url, 1)  # prüft zugleich, ob es den Kanal gibt
            with ls.State(cfg) as s:
                s.add_channel(url, name, settings)
        except ValueError as e:
            return jsonify(error=str(e)), 400
        except sqlite3.IntegrityError:
            return jsonify(error="Dieser Kanal ist schon eingetragen"), 409
        except Exception as e:
            log.warning("Kanal nicht lesbar: %s", e)
            return jsonify(error="Kanal wurde nicht gefunden oder YouTube antwortet nicht"), 502
        return "", 201

    @app.patch("/api/channels/<int:cid>")
    def toggle_channel(cid):
        with ls.State(cfg) as s:
            s.execute("UPDATE channels SET enabled=? WHERE id=?",
                      int(bool(request.get_json().get("enabled"))), cid)
        return "", 204

    @app.delete("/api/channels/<int:cid>")
    def delete_channel(cid):
        with ls.State(cfg) as s:
            s.execute("DELETE FROM channels WHERE id=?", cid)
        return "", 204

    return app


def scheduler(runner, run_at):
    due = next_run(run_at, datetime.now())
    while True:
        time.sleep(20)
        if datetime.now() >= due:
            log.info("Geplanter Lauf startet")
            runner.start()
            due = next_run(run_at, datetime.now())


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config_path = Path(os.environ.get("LIVESET_CONFIG", "config.yaml")).resolve()
    cfg = ls.load_config(config_path)
    cfg["output_dir"].mkdir(parents=True, exist_ok=True)
    runner = Runner(cfg, config_path)
    threading.Thread(target=scheduler, args=(runner, cfg["run_at"]), daemon=True).start()
    serve(create_app(cfg, runner), host=os.environ.get("LIVESET_HOST", "127.0.0.1"),
          port=int(os.environ.get("LIVESET_PORT", 8095)))


if __name__ == "__main__":
    main()
