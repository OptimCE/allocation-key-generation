<p align="center">
  <img src="logo.svg" alt="OptimCE-Logo" width="160">
</p>

# OptimCE — Erzeugung von Aufteilungsschlüsseln

[![Website](https://img.shields.io/badge/Website-optimce.be-2e7d32.svg)](https://www.optimce.be/de/)
[![Lizenz](https://img.shields.io/badge/Lizenz-Apache%202.0-blue.svg)](../LICENSE)
[![en](https://img.shields.io/badge/lang-en-lightgrey.svg)](../README.md)
[![fr](https://img.shields.io/badge/lang-fr-lightgrey.svg)](README.fr.md)
[![de](https://img.shields.io/badge/lang-de-43a047.svg)](README.de.md)
[![nl](https://img.shields.io/badge/lang-nl-lightgrey.svg)](README.nl.md)

Der Dienst zur **Erzeugung von Aufteilungsschlüsseln** berechnet
*Aufteilungsschlüssel* (französisch *clés de répartition*) für das Energieteilen
in Erneuerbare-Energie-Gemeinschaften. Aus den Messdaten einer Gemeinschaft —
eine Verbrauchszeitreihe pro Mitglied sowie eine geteilte Einspeisereihe
(Erzeugung) — führt er einen Optimierungsalgorithmus aus, um zu bestimmen, wie
die geteilte Erzeugung auf die Mitglieder verteilt werden soll, und erzeugt
Kandidaten-Aufteilungsschlüssel, die ein Benutzer prüfen und speichern kann.

Dieser Dienst ist Teil der OptimCE-Plattform. Er wird innerhalb des
[OptimCE-Entwicklungs-Monorepos](https://github.com/OptimCE/monorepo)
entwickelt, das den vollständigen Stack lokal ausführt; der Rest der Plattform
ist unter der [OptimCE-Organisation](https://github.com/OptimCE) verfügbar. Um
mehr über das Projekt zu erfahren, besuchen Sie
[www.optimce.be](https://www.optimce.be/de/).

## Algorithmen

Die Aufteilungsalgorithmen sind **modular**: Jeder liegt unter
`algorithms/algorithms_implemented/` und registriert sich in einer
automatisch erkannten Registry, wobei er leichtgewichtige Metadaten (von der API
genutzt) getrennt von seiner rechenintensiven Implementierung (vom Worker
genutzt) bereitstellt. Zwei Algorithmen werden bislang mitgeliefert:

| Algorithmus | Ansatz | Hinweise |
|---|---|---|
| `olagsa` | Genetischer Algorithmus mit konvexem Warmstart (Linear Optimization and Genetic Algorithm with Atypical Speciation) | Einstellbare Hyperparameter (Populationsgröße, Generationen, Kreuzungs-/Mutationsraten, …) |
| `brute_force` | Vollständige Aufzählung der Aufteilungsschlüssel | Auf eine kleine Anzahl von Iterationen begrenzt |

Jeder Algorithmus deklariert ein Pydantic-Eingabeschema, das als JSON Schema
bereitgestellt wird, sodass das Frontend ein passendes dynamisches Formular
anzeigen kann — mit pro Anfrage übersetzten Feldbeschriftungen.

### Standardschlüssel

Beide Algorithmen bieden `standard_only`, standardmäßig aktiviert: Sie erzeugen dann
nur Schlüssel, die der Regulator der Gemeinschaft als Standard ansieht. Was das
bedeutet, liest der Worker in der gemeinsamen Datei `reference/key-rules.json`
(`KEY_RULES_CONFIG_PATH`): wie viele Iterationen, welche Schlüsselarten, ob jede
Iteration alles verteilt, was übrig ist, und ob ein fester spezifischer Schlüssel seine
Prozentsätze behält.

- `brute_force` zählt 3, 9 oder 27 Schlüssel für 1, 2 oder 3 Iterationen auf.
- `olagsa` liefert einen Schlüssel. Er sucht eine einzige Reihe von Anteilen, die bei
  jeder Iteration gleich ist. Der genetische Algorithmus muss die Einspeisung also
  nicht mehr auf die Iterationen aufteilen, und seine Hyperparameter haben keine
  Wirkung.
- Ein Regulator, der in der Datei fehlt, hat keine Standardschlüssel: Die Option
  bewirkt dann nichts, und die Regeln eines anderen Regulators werden nie angewendet.
- Ohne die Option sind die meisten Schlüssel keine Standardschlüssel: Mit 4 Teilnehmern
  sind 5 der 99 Schlüssel von `brute_force` mit 2 Iterationen Standard, von `olagsa`
  keiner.

Dieser Dienst sagt nicht, ob ein Schlüssel Standard ist: Das bewertet crm-backend
(`POST /keys/conformity`), für erzeugte Schlüssel wie für alle anderen. Es speichert sie
auch (`POST /keys`): Dieser Dienst liest die Schlüssel, Mitglieder und Zähler des CRM
nur.

Ein anteiliger Verbrauchsanteil wird mit `-1` angegeben: Er ändert sich jede
Viertelstunde. `surplus_total` eines Schlüssels ist, was seine letzte Iteration übrig
lässt.

## Architektur

Der Dienst teilt sich in zwei Deployables, die sich eine Codebasis teilen:

- **API** (`main.py`, `api/`) — eine FastAPI-Anwendung. Sie nimmt Daten-Uploads
  entgegen, validiert sie, speichert die Datei, persistiert einen
  Erzeugungsdatensatz und veröffentlicht einen Auftrag über NATS. Sie stellt
  außerdem die Lese-/Listen-/Löschendpunkte und den Algorithmenkatalog bereit.
- **Worker** (`worker/`) — ein langlaufender NATS-JetStream-Consumer. Er lädt
  die Datei herunter, parst sie in Matrizen, führt den CPU-intensiven
  Algorithmus in einem Prozesspool aus und schreibt die Ergebnisse (oder einen
  erfassten Fehler) zurück in die Datenbank.

Schlüsseltechnologien:

- **FastAPI** + **Uvicorn** (Python 3.12)
- **SQLAlchemy** (async) + **asyncpg** auf **PostgreSQL** — zwei Datenbanken:
  die CRM-Datenbank (lesend) und die eigene Datenbank des Dienstes
- **Pydantic** / **pydantic-settings** für Validierung und Konfiguration
- **NATS** (JetStream) für die Nachrichtenübermittlung API → Worker
- **S3-kompatibler Objektspeicher** (MinIO in der Entwicklung) für hochgeladene
  Dateien
- **cvxpy**, **NumPy**, **pandas** für die numerische Arbeit und Optimierung
  (Worker)
- **OpenTelemetry** für Tracing, Metriken und Logs
- **i18n** mit Katalogen für Englisch, Französisch, Deutsch und Niederländisch
  (`locales/`)

### Authentifizierung

Der Dienst vertraut einem vorgelagerten API-Gateway (KrakenD, vor Keycloak): Er
prüft Tokens nicht selbst. Vom Gateway gelieferte Header identifizieren den
Benutzer und seine Gemeinschaft, Anfragen werden zur Mandantentrennung auf eine
einzelne Gemeinschaft eingegrenzt, und der Zugriff auf die Erzeugungsendpunkte
setzt voraus, dass die entsprechende Funktion für die Gemeinschaft aktiviert
ist. Der Dienst ist nicht dafür vorgesehen, direkt im Internet exponiert zu
werden.

## API

Alle Erzeugungsendpunkte werden an der Wurzel des Dienstes bereitgestellt (das
externe Pfadpräfix wird vom Gateway hinzugefügt). Die interaktive
OpenAPI-Dokumentation (`/docs`, `/redoc`, `/openapi.json`) wird **nur bei
`ENV=local`** exponiert.

| Methode | Pfad | Zweck |
|---|---|---|
| `GET` | `/` | Erzeugungen der Gemeinschaft des Aufrufers auflisten (paginiert) |
| `GET` | `/algorithms` | Verfügbare Algorithmen mit übersetzten Metadaten und Eingabeschemata auflisten |
| `GET` | `/algorithms/{algorithm_name}` | Übersetztes Eingabeschema eines Algorithmus abrufen |
| `GET` | `/key/{id_key}` | Einen erzeugten Aufteilungsschlüssel abrufen |
| `GET` | `/{id}` | Die von einer Erzeugung produzierten Schlüssel auflisten (paginiert) |
| `GET` | `/generation/{id_generation}` | Eine Erzeugung abrufen: Status, Fehlerursache, Spaltenzuordnung |
| `POST` | `/` | Eine Erzeugung starten (`multipart/form-data`: `file`, `name`, `injection_name` oder `column_mapping`, `algorithm_name`, `inputs`) |
| `DELETE` | `/generation/{id_generation}` | Eine gesamte Erzeugung löschen |
| `DELETE` | `/key/{id_key}` | Einen Schlüssel löschen |

Die Health-Probes liegen unter `/health`: `GET /health/liveness`,
`GET /health/readiness` (prüft Datenbank und NATS) und `GET /health/health`.

## Dateiformat

`POST /` nimmt eine CSV-Datei (`.csv`) oder eine Excel-Arbeitsmappe (`.xlsx`,
deren erstes Blatt) von höchstens 50 MB entgegen: eine Kopfzeile, dann eine
Zeile pro Zeitschritt, die älteste zuerst. Jede Spalte enthält die Energie einer
Reihe in **kWh pro Zeitschritt**.

- **Aufbau einer CSV-Datei.** Das Trennzeichen (Komma, Semikolon oder Tabulator)
  und das Dezimalzeichen (Punkt oder Komma) werden erkannt. Der Text ist UTF-8,
  mit oder ohne BOM, andernfalls Windows-1252. Über der Kopfzeile ist eine
  Zeile, die mit `#` beginnt, ein Kommentar, wenn ihre übrigen Felder leer sind;
  `#id;Alice;Bob` ist eine Kopfzeile.
- **Datumsangaben.** Eine erste Spalte mit dem Namen `timestamp`, `date`,
  `datetime`, `horodatage`, `date/heure` oder `datum` oder deren Zellen
  überwiegend Datumsangaben sind, gibt den Zeitpunkt jeder Zeile an. Sie wird
  nie als Messwert gelesen, und der Dienst verwendet sie nicht: Es zählt die
  Reihenfolge der Zeilen.
- **Werte.** Jede Zelle der verwendeten Spalten muss eine Zahl enthalten. Eine
  leere Zelle oder Text lässt die Generierung scheitern; schreiben Sie `0`, wo
  nichts ist.
- **Mehrdeutige Zahlen.** `1.234` wird wie `1,234` als Dezimalzahl gelesen.
  Schreibt die Datei ihre Dezimalstellen aber mit dem anderen Trennzeichen
  (irgendwo `0,5`), könnte ebenso 1234 gemeint sein: Die Zahl wird abgelehnt
  (`FILE_NON_NUMERIC_VALUE`), nicht erraten.

Welche Spalte was enthält, wird auf eine von zwei Arten angegeben.

### Über die Spaltennamen

`injection_name` nennt die eine Spalte mit der geteilten Erzeugung, und jede
andere Spalte ist ein Teilnehmer des erzeugten Schlüssels, benannt nach ihrer
Überschrift.

```text
Date;Alice;Bob;Production
01/03/2025 00:00;0,125;0;1,5
01/03/2025 00:15;0,130;0,040;1,2
```

### Mit einer Spaltenzuordnung

Stattdessen gibt `column_mapping`, ein JSON-Text, es an, unabhängig von den
Überschriften. `injection_name` ist dann nicht nötig und wird ignoriert.

```json
{
  "consumers": {
    "Alice": "consumption:541448200000000001",
    "Bob": "consumption:541448200000000002"
  },
  "injection": ["injection:541448200000000003"]
}
```

- `consumers`: die Spalte der Datei für jeden Teilnehmer, nach seinem Namen im
  Schlüssel. Nur diese Spalten werden Teilnehmer des erzeugten Schlüssels, unter
  diesen Namen.
- `injection`: eine oder mehrere Spalten, die zeilenweise zur geteilten
  Erzeugung summiert werden.
- Eine Spalte kann nur einmal verwendet werden (Fehler 2026).

### Die kanonische Datei

Das CRM wandelt die Dateien der Netzbetreiber (RESA, ORES) und allgemeine
Tabellen mit `POST /sharing_operations/consumptions/normalize` in ein einziges
Format um. Es wird unverändert gelesen, mit einer Spaltenzuordnung:

```text
#optimce-consumption-v1;format=ores;restored_cells=0
timestamp,consumption:541448200000000001,consumption:541448200000000002,injection:541448200000000003
2025-03-01T00:00:00Z,0.125,0.000,1.5
2025-03-01T00:15:00Z,0.130,0.040,1.2
```

Eine `#`-Zeile, die Kopfzeile, dann eine Zeile pro Viertelstunde. `timestamp`
ist der Beginn der Viertelstunde in UTC; er ist leer, wenn die Quelle keine
Datumsangaben hatte. Die Spalten sind `consumption:<EAN>` (was ein Zähler
bezieht), `injection:<EAN>` (was er einspeist) und `series:<Bezeichnung>` (eine
Spalte einer allgemeinen Tabelle).

### Wenn die Datei nicht verwendbar ist

Die Generierung endet mit `FAILED`. `GET /generation/{id_generation}` enthält
dann `error_code` und `error_params`, die die Web-App übersetzt, neben der
technischen `error_message`:

| `error_code` | Bedeutung | `error_params` |
|---|---|---|
| `FILE_UNSUPPORTED_FORMAT` | Weder `.csv` noch `.xlsx`; auch kein altes `.xls` |  |
| `FILE_EMPTY` | Keine Kopfzeile oder keine Zeile darunter |  |
| `FILE_INJECTION_COLUMN_NOT_FOUND` | Eine Erzeugungsspalte fehlt in der Datei | `columns` |
| `FILE_CONSUMER_COLUMNS_MISSING` | Ein Teilnehmer hat keine Spalte in der Datei | `columns` |
| `FILE_NON_NUMERIC_VALUE` | Eine Zelle ist leer oder keine Zahl | `column`, `row` (1 = erste Datenzeile) |
| `FILE_UNREADABLE` | Alles andere, zum Beispiel eine beschädigte Arbeitsmappe |  |

## Projektstruktur

```
allocation-key-generation/
├── main.py            # FastAPI-App: Middleware, Router, Lifespan (NATS + Tracing)
├── api/               # HTTP-Schicht (Erzeugungsendpunkte + Health-Probes)
├── algorithms/        # Modulares Algorithmen-Framework + implementierte Algorithmen
├── core/              # Querschnittsinfrastruktur (Config, DB, Queue, Speicher,
│                      #   Sicherheit, Middleware, i18n, Tracing, Fehler)
├── worker/            # NATS-Hintergrund-Worker (Dispatcher, Solver-Pool, Persistenz)
├── shared/            # Modelle, Konstanten und Helfer für API und Worker
├── locales/           # i18n-Nachrichtenkataloge (en, fr, de, nl)
├── scripts/           # export_openapi.py + sql/schema.sql (DDL der lokalen DB)
├── tests/             # pytest-Suiten und Fixtures
├── requirements/      # base / api / worker / development / testing / all
└── Dockerfile*        # API- (dev + production) und Worker-Images
```

## Erste Schritte

### Voraussetzungen

- **Python 3.12**
- **PostgreSQL**
- **Docker** (von der Test-Suite genutzt; und der einfachste Weg, NATS und MinIO
  für den vollständigen Ablauf zu erhalten)
- Für die vollständige Pipeline: ein **NATS**-Server und ein
  **S3-kompatibler** Objektspeicher. Das Ausführen des
  [Monorepo](https://github.com/OptimCE/monorepo)-Entwicklungsstacks stellt all
  dies bereit.

### Installation

```bash
git clone https://github.com/OptimCE/allocation-key-generation.git
cd allocation-key-generation

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements/development.txt

cp .env.exemple .env.local       # dann die Werte anpassen
```

### Konfiguration

Die Konfiguration wird aus einer `.env.<ENV>`-Datei gelesen, die durch die
Variable `ENV` ausgewählt wird (z. B. lädt `ENV=local` die Datei `.env.local`).
Die maßgebliche Liste der Einstellungen befindet sich in `core/config.py`; für
jede Umgebung werden Beispieldateien bereitgestellt (`.env.exemple` für lokal,
`.env.staging.exemple`, `.env.production.exemple` und `.env.test`).

| Variable | Beschreibung |
|---|---|
| `ENV` | `local`, `test`, `staging` oder `production` |
| `CRM_DATABASE_URL` | Async-DSN der CRM-Datenbank (`postgresql+asyncpg://…`) |
| `LOCAL_DATABASE_URL` | Async-DSN der eigenen Datenbank des Dienstes |
| `NATS_URL` | URL des NATS-Servers (außerhalb von local/test erforderlich) |
| `KEY_RULES_CONFIG_PATH` | Die gemeinsame Datei `reference/key-rules.json`; für den Worker in einem Container erforderlich |
| `STORAGE_ENDPOINT` | S3-kompatibler Endpunkt (z. B. MinIO); außerhalb von local/test erforderlich |
| `STORAGE_BUCKET` | Objektspeicher-Bucket (Standard `crm-files`) |
| `STORAGE_ACCESS_KEY` / `STORAGE_SECRET_KEY` | Zugangsdaten des Objektspeichers |
| `STORAGE_REGION` | Objektspeicher-Region (Standard `us-east-1`) |
| `ALLOW_ORIGIN` | Kommagetrennte CORS-Ursprünge; Platzhalter werden außerhalb von local abgelehnt |
| `LOGGING_TOKEN`, `LOGGING_TRACES_URL`, `LOGGING_LOGS_URL`, `LOGGING_METRICS_URL` | Konfiguration des OpenTelemetry-Exporters (in production erforderlich) |

Optionale Verbindungspool-Einstellungen (`*_DB_POOL_SIZE`, `*_DB_MAX_OVERFLOW`,
`*_DB_POOL_RECYCLE`, `*_DB_POOL_TIMEOUT`, `*_DB_SSL`) haben sinnvolle
Standardwerte. Pydantic validiert die Konfiguration beim Start und verweigert
den Start, wenn eine für die aktuelle Umgebung erforderliche Einstellung fehlt.

## Ausführen

### API

```bash
uvicorn main:app --reload --port 8002
```

Öffnen Sie dann <http://localhost:8002/docs> (verfügbar, da `ENV=local`).

### Worker

```bash
python -m worker.main
```

### Mit Docker

```bash
# Entwicklungs-API-Image (Hot-Reload)
docker build -t allocation-key-generation .

# Worker-Image
docker build -f Dockerfile.worker -t allocation-key-generation-worker .
```

`Dockerfile.production` baut das Produktions-API-Image. Im
Entwicklungsstack des Monorepos ist die API auf dem Host-Port **8002**
erreichbar.

## Ressourcenbemessung

Der Worker löst in einem Prozesspool, ein Prozess pro zugewiesener CPU minus eins
(die Compose-Dateien geben ihm 2 CPUs, also einen Solver-Prozess). Der Aufwand
einer Erzeugung wächst mit **Teilnehmer × Zeitschritte**, der Größe ihrer
Verbrauchsmatrix; eine Viertelstundenreihe hat 96 Zeitschritte pro Tag.

Solver-Prozess von OLAGSA, gemessen mit cvxpy 1.6.3 im Worker-Image auf einer CPU:

| Teilnehmer × Zeitschritte | Zum Beispiel | Spitzenspeicher | Ein Lösungslauf |
|---|---|---|---|
| 176.640 | 20 Zähler × 92 Tage | 0,5 GB | 2,5 s |
| 353.280 | 20 Zähler × 184 Tage | 0,85 GB | 5,5 s |
| 706.560 | 40 Zähler × 184 Tage | 1,5 GB | 10,5 s |

Eine Erzeugung löst einige hundert Mal: 208 Lösungsläufe und 9 Minuten für
20 Zähler × 92 Tage mit den Standard-Hyperparametern und 2 Iterationen.
Populationsgröße und Generationen ändern die Laufzeit, nicht den Spitzenspeicher.

- **Grenze.** Eine Erzeugung über **400.000** Teilnehmer × Zeitschritte (etwa
  1 GB pro Solver-Prozess) wird mit Fehler 2024 abgelehnt: von der CRM-Vorschau
  und `POST /from-crm` (bei den übrigen Blockern), von `POST /` für eine
  hochgeladene Datei und erneut vom Worker, sobald die Daten gelesen sind. Das
  entspricht 20 Zählern für höchstens 208 Tage oder 10 Zählern für ein Jahr. Der
  Wert steht in `shared/problem_size.py`; erhöhen Sie ihn nur zusammen mit dem
  Speicher des Workers.
- **Container-Speicher.** Geben Sie dem Worker etwa 0,3 GB plus 1 GB pro
  Solver-Prozess. Die Compose-Dateien des Monorepos und der Produktion setzen
  `mem_limit: 2g` für einen. Ohne Grenze wird ein Solver, der über den Speicher
  des Hosts hinauswächst, per OOM beendet, und andere Container können
  mitgerissen werden. Jeder Solver-Prozess macht sich zur ersten Wahl des
  Kernels, wenn dem Container der Speicher ausgeht (`oom_score_adj` 1000): Die
  Lösung scheitert und wird wie unten beschrieben wiederholt. Ein beendeter
  Hauptprozess würde dagegen den ganzen Worker stoppen, und seine Erzeugungen
  kämen alle 10 Minuten zurück, bis zur unten beschriebenen Zustellgrenze. Ein
  Solver-Prozess, der seinen Wert nicht erhöhen kann, protokolliert beim Start
  eine Warnung.
- **Solver-Abstürze.** Ein Solver-Prozess, der wegen Speichermangels beendet
  wird (oder abstürzt), bricht den ganzen Pool: jede Erzeugung, die in diesem
  Moment gelöst wird, scheitert mit ihm. Jede wird erneut zugestellt; ein
  Absturz ab der dritten Zustellung einer Erzeugung markiert sie als
  fehlgeschlagen mit `solver_crashed (likely out of memory)`. Eine Erzeugung,
  die schlicht zu groß für den Container ist, läuft daher bis zu dreimal.
- **brute_force** hält nur die Zeitreihen der wenigen Iterationen im Speicher,
  die er gerade berechnet, nicht die jedes Kandidatenschlüssels. Mit 20 Zählern
  erreichen 3 Iterationen (1.782 Schlüssel) 0,09 GB für 31 Tage, 0,12 GB für
  92 Tage und 0,21 GB an der obigen Grenze (208 Tage), in 25 s, 70 s und
  2,7 Minuten, die meiste Zeit in der Verteilung `prorata`. 1 oder
  2 Iterationen bleiben darunter und sind in höchstens 8 s fertig.
- **Lange Läufe.** Eine Erzeugung darf weit länger laufen als das 10-minütige
  `ack_wait` von JetStream (`worker/dispatcher.py`): solange sie verarbeitet
  wird, auch während sie auf einen freien Solver-Prozess wartet, sendet der
  Worker jede Minute eine In-Progress-Bestätigung. Erneut zugestellt wird sie
  erst, wenn diese ausbleiben, 10 Minuten nach der letzten: der Worker ist
  abgestürzt, hat NATS verloren oder wurde mitten im Lauf beendet.
- **Zustellgrenze.** Eine Erzeugung, deren Zustellungen immer wieder ohne
  Ergebnis enden, wird bei ihrer 10. Zustellung mit `delivery_limit_reached`
  als fehlgeschlagen markiert, ohne erneut zu laufen. Das betrifft
  vorübergehende Fehler (Objektspeicher oder CRM-Datenbank nicht erreichbar,
  alle 30 Sekunden wiederholt, sodass die ersten 9 Zustellungen etwa
  viereinhalb Minuten Ausfall überbrücken) und einen Worker, der mitten im Lauf
  gestorben ist oder neu gestartet wurde. Das `max_deliver` der Consumer ist 11,
  eine Absicherung, die der Worker beim Start auf bestehende Consumer anwendet:
  JetStream stoppt eine Nachricht dort, auch wenn ihr Fehlschlag nicht
  gespeichert werden konnte, und die Erzeugung bleibt dann ausstehend.

## Tests und Qualität

```bash
pytest            # Test-Suite (startet einen Wegwerf-PostgreSQL-Container über Docker)
ruff check .      # Lint
ruff format --check .
mypy .            # Typprüfung
```

## Mitwirken

Beiträge sind willkommen! Bitte lesen Sie die
[Beitragsrichtlinien](../CONTRIBUTING.md) und unseren
[Verhaltenskodex](../CODE_OF_CONDUCT.md) (auf Englisch), bevor Sie ein Issue oder
einen Pull Request eröffnen.

## Sicherheit

Um eine Sicherheitslücke zu melden, folgen Sie bitte der
[Sicherheitsrichtlinie](../SECURITY.md) — eröffnen Sie kein öffentliches Issue.

## Lizenz

Dieses Projekt steht unter der [Apache-Lizenz 2.0](../LICENSE).
