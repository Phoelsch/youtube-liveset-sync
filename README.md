# Liveset-Sync

Prüft jede Nacht YouTube-Kanäle auf neue Livesets und legt sie als Video (MP4) und Audio (M4A) auf dem NAS ab.
Kanäle, Fortschritt und Verlauf gibt es in der Weboberfläche auf Port 8095.

## Am PC testen
    docker compose -f docker-compose.local.yml up -d --build
Oberfläche: http://localhost:8095, Dateien: `data/livesets`

## Auf dem Raspberry Pi
1. Auf dem QNAP eine Freigabe (z. B. `Livesets`) und einen Benutzer mit Schreibrecht anlegen.
2. Projektordner ohne `venv` und `data` auf den Pi kopieren.
3. `cp .env.example .env`, NAS-Adresse und Zugangsdaten eintragen (Passwort ohne Komma), dann `chmod 600 .env`.
4. `docker compose up -d --build`
5. Oberfläche: http://ADRESSE-DES-PI:8095

Nach Änderungen an der NAS-Adresse oder dem Passwort das Volume neu anlegen
(löscht nur die Verknüpfung, nicht die Dateien):

    docker compose down && docker volume rm liveset-sync_nas; docker compose up -d

Startet der Container nicht (`mount error`), ist meist das NAS aus oder `NAS_SMB_VERSION` zu hoch.

## Gut zu wissen
- Uhrzeit, Limit pro Nacht und Vorgaben: `config.yaml`, danach `docker compose restart`.
- Die Oberfläche hat keine Anmeldung. Port 8095 nicht im Router freigeben.
- Protokoll: `docker compose logs -f`
