<p align="center">
  <img src="docs/logo.svg" alt="OptimCE logo" width="160">
</p>

# OptimCE — Allocation Key Generation

[![Website](https://img.shields.io/badge/Website-optimce.be-2e7d32.svg)](https://www.optimce.be/en/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![en](https://img.shields.io/badge/lang-en-43a047.svg)](README.md)
[![fr](https://img.shields.io/badge/lang-fr-lightgrey.svg)](docs/README.fr.md)
[![de](https://img.shields.io/badge/lang-de-lightgrey.svg)](docs/README.de.md)
[![nl](https://img.shields.io/badge/lang-nl-lightgrey.svg)](docs/README.nl.md)

The **allocation key generation** service computes energy-sharing *allocation
keys* (French *clés de répartition*) for renewable energy communities. Given a
community's measurement data — one consumption time series per member plus a
shared injection (production) series — it runs an optimization algorithm to
determine how the shared production should be distributed among members, and
produces candidate allocation keys that a user can review and save.

This service is one part of the OptimCE platform. It is developed within the
[OptimCE development monorepo](https://github.com/OptimCE/monorepo), which runs
the full stack locally; the rest of the platform is available under the
[OptimCE organization](https://github.com/OptimCE). To learn more about the
project, visit [www.optimce.be](https://www.optimce.be/en/).

## Algorithms

Allocation algorithms are **pluggable**: each lives under
`algorithms/algorithms_implemented/` and registers itself in an auto-discovered
registry, exposing lightweight metadata (used by the API) separately from its
heavy implementation (used by the worker). Two algorithms ship today:

| Algorithm | Approach | Notes |
|---|---|---|
| `olagsa` | Genetic algorithm with a convex warm-start (Linear Optimization and Genetic Algorithm with Atypical Speciation) | Tunable hyperparameters (population size, generations, crossover/mutation rates, …) |
| `brute_force` | Exhaustive enumeration of allocation keys | Bounded to a small number of iterations |

Each algorithm declares a Pydantic input schema that is served as JSON Schema so
the frontend can render a matching dynamic form, with field labels localized per
request.

### Standard keys

Both algorithms offer `standard_only`, on by default: they then generate only keys
that the community's regulator considers standard. The worker reads what that means
in the shared `reference/key-rules.json` (`KEY_RULES_CONFIG_PATH`): how many
iterations, which types of key, whether each iteration hands out all that is left,
whether a fixed specific key keeps its percentages.

- `brute_force` enumerates 3, 9 or 27 keys for 1, 2 or 3 iterations.
- `olagsa` yields one key. It looks for a single set of shares, the same at every
  iteration, so there is no split of the injection left for the genetic algorithm:
  its hyperparameters have no effect.
- A regulator without an entry in the file has no standard keys: the option does
  nothing, and no other regulator's rules are applied.
- Without the option most keys are non-standard: with 4 participants, 5 of the 99
  keys of `brute_force` with 2 iterations are standard, and none of `olagsa`'s.

This service does not say whether a key is standard: crm-backend does
(`POST /keys/conformity`), for generated keys as for any other. It also saves them
(`POST /keys`), so this service only reads the CRM's keys, members and meters.

A pro rata share is reported as `-1`: it changes every quarter of an hour. The
`surplus_total` of a key is what its last iteration leaves.

## Architecture

The service is split into two deployables that share one codebase:

- **API** (`main.py`, `api/`) — a FastAPI application. It accepts data uploads,
  validates them, stores the file, persists a generation record, and publishes a
  job on NATS. It also serves the read/list/delete endpoints and the algorithm
  catalog.
- **Worker** (`worker/`) — a long-running NATS JetStream consumer. It downloads
  the file, parses it into matrices, runs the CPU-bound algorithm in a process
  pool, and writes the results (or a recorded failure) back to the database.

Key technologies:

- **FastAPI** + **Uvicorn** (Python 3.12)
- **SQLAlchemy** (async) + **asyncpg** over **PostgreSQL** — two databases: the
  CRM database (read) and the service's own database
- **Pydantic** / **pydantic-settings** for validation and configuration
- **NATS** (JetStream) for API → worker messaging
- **S3-compatible object storage** (MinIO in development) for uploaded files
- **cvxpy**, **NumPy**, **pandas** for the numerical/optimization work (worker)
- **OpenTelemetry** for tracing, metrics, and logs
- **i18n** with locales for English, French, German, and Dutch (`locales/`)

### Authentication

The service trusts an upstream API gateway (KrakenD, in front of Keycloak): it
does not verify tokens itself. Gateway-supplied headers identify the user and
their community, requests are scoped to a single community for multi-tenant
isolation, and access to the generation endpoints requires the community to have
the corresponding feature enabled. The service is not meant to be exposed
directly to the internet.

## API

All generation endpoints are served at the service root (the external path
prefix is added by the gateway). Interactive OpenAPI docs (`/docs`, `/redoc`,
`/openapi.json`) are exposed **only when `ENV=local`**.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | List generations for the caller's community (paginated) |
| `GET` | `/algorithms` | List available algorithms with localized metadata and input schemas |
| `GET` | `/algorithms/{algorithm_name}` | Get one algorithm's localized input schema |
| `GET` | `/key/{id_key}` | Get a single generated allocation key |
| `GET` | `/{id}` | List the keys produced by a generation (paginated) |
| `GET` | `/generation/{id_generation}` | Get one generation: its status, its failure cause, its column mapping |
| `POST` | `/` | Start a generation (`multipart/form-data`: `file`, `name`, `injection_name` or `column_mapping`, `algorithm_name`, `inputs`) |
| `DELETE` | `/generation/{id_generation}` | Delete an entire generation |
| `DELETE` | `/key/{id_key}` | Delete a single key |

Health probes live under `/health`: `GET /health/liveness`,
`GET /health/readiness` (checks the database and NATS), and `GET /health/health`.

## File format

`POST /` takes a CSV (`.csv`) or an Excel workbook (`.xlsx`, its first sheet) of
at most 50 MB: one header row, then one row per timestep, oldest first. Each
column holds the energy of one series, in **kWh per timestep**.

- **Layout of a CSV.** The delimiter (comma, semicolon or tab) and the decimal
  separator (point or comma) are recognised. The text is UTF-8, with or without
  a BOM, or else Windows-1252. Above the header, a line starting with `#` is a
  comment when it has nothing in its other fields; `#id;Alice;Bob` is a header.
- **Dates.** A first column named `timestamp`, `date`, `datetime`, `horodatage`,
  `date/heure` or `datum`, or whose cells are mostly dates, says when each row
  is. It is never read as data, and the service does not use it: the order of
  the rows is what counts.
- **Values.** Every cell of the columns that are used must hold a number. An
  empty or textual one fails the generation; write `0` where there is nothing.
- **Ambiguous numbers.** `1.234` is read as a decimal number, like `1,234`. But
  when the file writes its decimals with the other separator (`0,5` somewhere),
  it could as well be 1234: it is refused (`FILE_NON_NUMERIC_VALUE`) rather than
  guessed.

Which column is what is said in one of two ways.

### By column name

`injection_name` names the one column holding the shared production, and every
other column is a participant of the generated key, named by its header.

```text
Date;Alice;Bob;Production
01/03/2025 00:00;0,125;0;1,5
01/03/2025 00:15;0,130;0,040;1,2
```

### With a column mapping

`column_mapping`, a JSON text, says it instead, whatever the headers are.
`injection_name` is then not needed, and ignored.

```json
{
  "consumers": {
    "Alice": "consumption:541448200000000001",
    "Bob": "consumption:541448200000000002"
  },
  "injection": ["injection:541448200000000003"]
}
```

- `consumers`: the file column of each participant, by its name in the key. Only
  these columns become participants of the generated key, under these names.
- `injection`: one or more columns, summed row by row into the shared
  production.
- A column can be used once only (error 2026).

### The canonical file

The CRM turns the files of the network operators (RESA, ORES) and generic tables
into one format, with `POST /sharing_operations/consumptions/normalize`. It is
read as it is, with a column mapping:

```text
#optimce-consumption-v1;format=ores;restored_cells=0
timestamp,consumption:541448200000000001,consumption:541448200000000002,injection:541448200000000003
2025-03-01T00:00:00Z,0.125,0.000,1.5
2025-03-01T00:15:00Z,0.130,0.040,1.2
```

One `#` line, the header, then one row per quarter-hour. `timestamp` is the
start of the quarter-hour, in UTC; it is empty when the source had no dates. The
columns are `consumption:<EAN>` (what a meter draws), `injection:<EAN>` (what it
injects) and `series:<label>` (a column of a generic table).

### When the file cannot be used

The generation ends `FAILED`. `GET /generation/{id_generation}` then carries
`error_code` and `error_params` for the web app to translate, next to the
technical `error_message`:

| `error_code` | Meaning | `error_params` |
|---|---|---|
| `FILE_UNSUPPORTED_FORMAT` | Neither `.csv` nor `.xlsx`; a legacy `.xls` too |  |
| `FILE_EMPTY` | No header, or no row under it |  |
| `FILE_INJECTION_COLUMN_NOT_FOUND` | A production column is not in the file | `columns` |
| `FILE_CONSUMER_COLUMNS_MISSING` | A participant has no column in the file | `columns` |
| `FILE_NON_NUMERIC_VALUE` | A cell is empty or not a number | `column`, `row` (1 = first data row) |
| `FILE_UNREADABLE` | Anything else, a damaged workbook for instance |  |

## Project Structure

```
allocation-key-generation/
├── main.py            # FastAPI app: middleware, routers, lifespan (NATS + tracing)
├── api/               # HTTP layer (generation endpoints + health probes)
├── algorithms/        # Pluggable algorithm framework + implemented algorithms
├── core/              # Cross-cutting infrastructure (config, db, queue, storage,
│                      #   security, middleware, i18n, tracing, errors)
├── worker/            # Background NATS worker (dispatcher, solver pool, persistence)
├── shared/            # Models, constants, and helpers used by API and worker
├── locales/           # i18n message catalogs (en, fr, de, nl)
├── scripts/           # export_openapi.py + sql/schema.sql (local DB DDL)
├── tests/             # pytest suites and fixtures
├── requirements/      # base / api / worker / development / testing / all
└── Dockerfile*        # API (dev + production) and worker images
```

## Getting Started

### Prerequisites

- **Python 3.12**
- **PostgreSQL**
- **Docker** (used by the test suite; and the simplest way to obtain NATS and
  MinIO for the full flow)
- For the complete pipeline: a **NATS** server and an **S3-compatible** object
  store. Running the [monorepo](https://github.com/OptimCE/monorepo) dev stack
  provides all of these.

### Installation

```bash
git clone https://github.com/OptimCE/allocation-key-generation.git
cd allocation-key-generation

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements/development.txt

cp .env.exemple .env.local       # then edit the values
```

### Configuration

Configuration is read from a `.env.<ENV>` file selected by the `ENV` variable
(e.g. `ENV=local` loads `.env.local`). The authoritative list of settings is in
`core/config.py`; example files are provided for each environment
(`.env.exemple` for local, `.env.staging.exemple`, `.env.production.exemple`, and
`.env.test`).

| Variable | Description |
|---|---|
| `ENV` | `local`, `test`, `staging`, or `production` |
| `CRM_DATABASE_URL` | Async DSN for the CRM database (`postgresql+asyncpg://…`) |
| `LOCAL_DATABASE_URL` | Async DSN for the service's own database |
| `NATS_URL` | NATS server URL (required outside local/test) |
| `KEY_RULES_CONFIG_PATH` | The shared `reference/key-rules.json`; required by the worker in a container |
| `STORAGE_ENDPOINT` | S3-compatible endpoint (e.g. MinIO); required outside local/test |
| `STORAGE_BUCKET` | Object storage bucket (default `crm-files`) |
| `STORAGE_ACCESS_KEY` / `STORAGE_SECRET_KEY` | Object storage credentials |
| `STORAGE_REGION` | Object storage region (default `us-east-1`) |
| `ALLOW_ORIGIN` | Comma-separated CORS origins; wildcards are rejected outside local |
| `LOGGING_TOKEN`, `LOGGING_TRACES_URL`, `LOGGING_LOGS_URL`, `LOGGING_METRICS_URL` | OpenTelemetry exporter configuration (required in production) |

Optional connection-pool settings (`*_DB_POOL_SIZE`, `*_DB_MAX_OVERFLOW`,
`*_DB_POOL_RECYCLE`, `*_DB_POOL_TIMEOUT`, `*_DB_SSL`) have sensible defaults.
Pydantic validates the configuration on startup and refuses to start if a
setting required for the current environment is missing.

## Running

### API

```bash
uvicorn main:app --reload --port 8002
```

Then open <http://localhost:8002/docs> (available because `ENV=local`).

### Worker

```bash
python -m worker.main
```

### With Docker

```bash
# development API image (hot-reload)
docker build -t allocation-key-generation .

# worker image
docker build -f Dockerfile.worker -t allocation-key-generation-worker .
```

`Dockerfile.production` builds the production API image. In the monorepo dev
stack the API is reachable on host port **8002**.

## Resource sizing

The worker solves in a pool of processes, one per CPU it is given minus one (the
compose files give it 2 CPUs, hence one solver process). What a generation costs
grows with **participants × timesteps**, the size of its consumption matrix; a
quarter-hour series has 96 timesteps a day.

OLAGSA's solver process, measured with cvxpy 1.6.3 in the worker image on one CPU:

| Participants × timesteps | For example | Peak memory | One solve |
|---|---|---|---|
| 176,640 | 20 meters × 92 days | 0.5 GB | 2.5 s |
| 353,280 | 20 meters × 184 days | 0.85 GB | 5.5 s |
| 706,560 | 40 meters × 184 days | 1.5 GB | 10.5 s |

A generation solves a few hundred times: 208 solves and 9 minutes for 20 meters ×
92 days with the default hyperparameters and 2 iterations. Population size and
generations change the run time, not the peak memory.

- **Limit.** A generation over **400,000** participants × timesteps (about 1 GB
  per solver process) is refused with error 2024: by the CRM preview and
  `POST /from-crm` (listed with the other blockers), by `POST /` for an uploaded
  file, and again by the worker once the data is parsed. That is 20 meters for
  up to 208 days, or 10 meters for a year. The value lives in
  `shared/problem_size.py`; raise it only together with the worker's memory.
- **Container memory.** Give the worker about 0.3 GB plus 1 GB per solver
  process. The monorepo and production compose files set `mem_limit: 2g` for
  one. Without a limit, a solver that outgrows the host is OOM-killed and other
  containers may go too. Each solver process makes itself the kernel's first
  choice when the container runs out of memory (`oom_score_adj` 1000), so the
  solve fails and is retried as below. A killed main process would take the
  whole worker down instead, and its generations would come back every 10
  minutes until the delivery limit below. A solver process that cannot raise
  its score logs a warning when it starts.
- **Solver crashes.** A solver process killed for memory (or crashing) breaks
  the whole pool, so every generation solving at that moment fails with it. Each
  is delivered again; a crash on a generation's third delivery or later marks it
  failed with `solver_crashed (likely out of memory)`. A generation that is
  simply too big for the container therefore runs up to three times.
- **brute_force** holds the time series of the few iterations it is computing,
  not those of every candidate key. With 20 meters, 3 iterations (1,782 keys)
  peak at 0.09 GB for 31 days, 0.12 GB for 92 days and 0.21 GB at the limit
  above (208 days), in 25 s, 70 s and 2.7 minutes, most of it in the `prorata`
  distribution. 1 or 2 iterations peak lower and finish within 8 s.
- **Long runs.** A generation may run well past JetStream's 10-minute
  `ack_wait` (`worker/dispatcher.py`): while it is processed, including while it
  waits for a free solver process, the worker sends an in-progress
  acknowledgement every minute. It is delivered again only once those stop, 10
  minutes after the last one: the worker crashed, lost NATS, or was shut down
  mid-run.
- **Delivery limit.** A generation whose deliveries keep ending without a
  result is marked failed with `delivery_limit_reached` on its 10th delivery,
  without being run again. That covers transient failures (object storage or
  the CRM database unreachable, retried every 30 seconds, so the first 9
  deliveries ride out about four and a half minutes of outage) and a worker that
  died or was restarted mid-run. The consumers' `max_deliver` is 11, a backstop
  the worker applies to existing consumers when it starts: JetStream stops a
  message there even if its failure could not be recorded, and its generation
  then stays pending.

## Testing & Quality

```bash
pytest            # test suite (starts a throwaway PostgreSQL container via Docker)
ruff check .      # lint
ruff format --check .
mypy .            # type checking
```

## Contributing

Contributions are welcome! Please read the
[contributing guidelines](CONTRIBUTING.md) and our
[Code of Conduct](CODE_OF_CONDUCT.md) before opening an issue or pull request.

## Security

To report a security vulnerability, please follow the
[security policy](SECURITY.md) — do not open a public issue.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
