# transect

[![ci](https://github.com/mobiusdroid/transect/actions/workflows/ci.yaml/badge.svg)](https://github.com/mobiusdroid/transect/actions/workflows/ci.yaml)
![Python 3.11+](https://img.shields.io/badge/python-3.15%2B-blue)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

This project is WIP and currently in alpha phase. Release will come soon.

Transect is a REST API-driven host monitoring framework. You add hosts, assign checks to them, run the checks and read their saved results, all through the API. Check modules are pluggable and return JSON results.

Included checks:

- `status_code`: sends an HTTP(S) GET request and records the response status
- `ports`: tries TCP connections to a list of ports

## Requirements

- [uv](https://docs.astral.sh/uv/), for managing the virtual environment
- PostgreSQL. For development, `docker-compose.yaml` runs one with [Docker](https://docs.docker.com/get-docker/).

## Installation

Transect requires at least Python 3.15. Install it with uv:

```bash
uv python install 3.15
```

Then clone the repository, create the virtual environment, and install the dependencies:

```bash
git clone https://github.com/mobiusdroid/transect.git
cd transect
uv venv --python 3.15
uv sync
```

Create a `.env` file with a generated database password. Git ignores `.env`:

```bash
cp .env.example .env
sed -i "s/change-me/$(openssl rand -hex 24)/g" .env
```

Then start Postgres and create the database schema:

```bash
docker compose up -d --wait db
uv run transect migrate
```

## Database

Transect stores its configuration and [check results](#results) in PostgreSQL. It reads the connection URL from `TRANSECT_DATABASE_URL`, which is required:

```bash
export TRANSECT_DATABASE_URL=postgresql+psycopg://user:password@db.example.com:5432/transect
```

Transect also reads `TRANSECT_*` variables from a `.env` file in the current directory, so run `transect` commands from the project root when you use one. A variable set in the environment overrides `.env`. Without a URL, `transect` exits with a message saying what to set.

The API and every `transect` command use the same URL, so set it wherever they run. In production, pass it the way your platform handles secrets, such as a systemd `EnvironmentFile` or a Docker or Kubernetes secret exposed as an environment variable. Transect works with self-hosted and managed Postgres; it needs no extensions.

## Running Transect

Start the API:

```bash
uv run transect api                 # http://127.0.0.1:8000
uv run transect api --log-results   # also log every check run, see Logging
```

Checks run only when the API is asked to run them, so to monitor on a schedule, call the [run endpoints](#running-checks) with `?save=true` from cron, a systemd timer, CI or any other scheduler.

List discovered check modules:

```bash
uv run transect checks
```

## Authentication

Every `/api` endpoint needs an API key, sent as a bearer token. Create keys with the CLI:

```bash
uv run transect keys create ci   # prints the token once; it can't be shown again
uv run transect keys list        # add --all to include revoked keys
uv run transect keys revoke 1
```

```bash
export TRANSECT_API_KEY=tsk_1_...
curl -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts
```

Only a hash of each key is stored. Keys are accepted only in the `Authorization` header, and tokens are redacted from logs. Bearer tokens must be sent over TLS, so if you serve the API beyond localhost, put it behind a reverse proxy that terminates TLS.

## API documentation

Swagger docs, with curl examples for every endpoint, are at `/docs`, such as http://127.0.0.1:8000/docs. Click **Authorize** to enter an API key before trying requests.

The curl examples read the server's address and your key from the environment, and take path parameters such as `{host_id}` from shell variables of the same name in capitals:

```bash
export TRANSECT_URL=http://127.0.0.1:8000 TRANSECT_API_KEY=tsk_1_... HOST_ID=1
```

## Results

### Running checks

Run every check on a host at once, or just one of its checks:

```bash
curl -X POST -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts/1/run
curl -X POST -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts/1/checks/status_code/run
```

Each run is returned, but **not saved unless you add `?save=true`**, so you can try a check without adding to its history. A scheduler that records results should always pass it:

```bash
curl -X POST -H "Authorization: Bearer $TRANSECT_API_KEY" "http://127.0.0.1:8000/api/hosts/1/run?save=true"
```

Saved runs go to the `check_results` table, where the [results endpoints](#reading-results) read them. A check that fails, or whose module was removed, still returns 200 with `error` set, and is saved too. A check that takes more than 15 seconds fails with a timeout, so a request returns within about 15 seconds however many checks the host has. With [result logging](#logging) on, every run is logged, whether or not it's saved.

With `save=true`, if the results can't be saved, for example because the database is unreachable, the request returns 503 and nothing is saved, so your scheduler can retry. With [result logging](#logging) on, the results are logged before saving, so the log still has them.

Transect doesn't stop a check from running twice at once, so if your scheduler can start a run before the previous one finishes, both are saved.

### Reading results

Results saved with `save=true` are available from the API, for all of a host's checks or for one:

```bash
curl -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts/1/results
curl -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts/1/checks/status_code/results
```

Each result has the same shape as one from `POST /api/hosts/{host_id}/run`. A check's history stays readable after the check is deleted.

These query parameters are all optional:

| Parameter | Meaning |
|---|---|
| `limit` | Most results to return, from 1 to 1000. Default 100. |
| `start_at` | Results from this time on, **including** it, oldest first. |
| `end_at` | Results before this time, **not including** it, newest first. |

With neither time, you get the newest results, newest first. With both, you get the results in that range, oldest first. `limit` applies in every case.

```bash
# the 10 most recent results
.../api/hosts/1/results?limit=10
# everything on November 10 (UTC), up to 1000 results
.../api/hosts/1/results?start_at=2026-11-10&end_at=2026-11-11&limit=1000
# the 100 results before 04:00 UTC
.../api/hosts/1/results?end_at=2026-11-10T04:00Z
```

Times can be given as a date or as a date and time:

| Format | Example |
|---|---|
| Date | `2026-11-10` (midnight) |
| Date and time | `2026-11-10T04:05` or `2026-11-10T04:05:40` |
| With fractions of a second | `2026-11-10T04:05:40.263433` |
| UTC, explicitly | `2026-11-10T04:05:40Z` |
| Another timezone | `2026-11-10T06:05:40+02:00` or `2026-11-09T23:05:40-05:00` |

Times without a timezone are UTC. Returned times are always UTC, such as `2026-11-10T04:05:40Z`.

In a URL, `+` means a space, so a `+` offset must be written as `%2B`: `start_at=2026-11-10T06:05:40%2B02:00`. Sent unencoded, it's rejected with a 422, not misread. curl can encode it for you with `-G` and `--data-urlencode`, as can HTTP libraries that take parameters separately, such as Python's `httpx` or `requests` with `params=`:

```bash
curl -G -H "Authorization: Bearer $TRANSECT_API_KEY" http://127.0.0.1:8000/api/hosts/1/results \
  --data-urlencode "start_at=2026-11-10T06:05:40+02:00"
```

When a page is full (`limit` results), the response has a `Link` header with the URL of the next page, which keeps your other parameters and adds a `cursor`. Follow it until a response has no `Link` header. Each result appears once, even when several checks started at the same moment. With curl, `-i` shows the header:

```bash
curl -i -H "Authorization: Bearer $TRANSECT_API_KEY" "http://127.0.0.1:8000/api/hosts/1/results?limit=2"
# link: </api/hosts/1/results?limit=2&cursor=WyIyMDI2LTEx...>; rel="next"
```

Python's `httpx` and `requests` parse it into `response.links["next"]["url"]`.

### Database size

Saved results add up to `hosts × checks per host × 86,400 ÷ seconds between runs` rows a day. A row takes about 300 bytes, index included, for checks with small results such as the included ones.

| Hosts | Checks each | Run every | Rows a day | Kept for 30 days |
|---|---|---|---|---|
| 100 | 2 | 60s | 288,000 | 8.6 million, about 3 GB |
| 1,000 | 5 | 60s | 7.2 million | 216 million, about 65 GB |

### Deleting old results

Saved results are kept until you prune them:

```bash
uv run transect results prune           # older than TRANSECT_RESULTS_RETENTION_DAYS, 30 by default
uv run transect results prune --days 7  # older than 7 days
```

It deletes in batches of 5,000 rows, each in its own short transaction, so it doesn't hold up the API's inserts. Run it once a day with your scheduler, for example from cron:

```
15 3 * * * cd /opt/transect && uv run transect results prune
```

Or with a systemd timer:

```ini
# /etc/systemd/system/transect-prune.service
[Service]
Type=oneshot
WorkingDirectory=/opt/transect
ExecStart=/usr/local/bin/uv run transect results prune

# /etc/systemd/system/transect-prune.timer
[Timer]
OnCalendar=*-*-* 03:15
Persistent=true

[Install]
WantedBy=timers.target
```

Then `sudo systemctl enable --now transect-prune.timer`. Adjust the paths for your install, and run it as the same user, with the same database settings, as the API.

Deleted rows don't shrink the table's files right away: Postgres's autovacuum frees the space, and new results reuse it.

## Logging

Logs are JSON on stderr by default. Set the options with environment variables (or in `.env`), or on the command line, which overrides them. `--log-results` goes after `api`; the others go before the subcommand:

```bash
uv run transect --log-level debug --log-format text --log-file transect.log api --log-results
```

| Option | Environment variable | Values | Default |
|---|---|---|---|
| `--log-level` | `TRANSECT_LOG_LEVEL` | `debug`, `info`, `warning`, `error` | `info` |
| `--log-format` | `TRANSECT_LOG_FORMAT` | `text`, `json` | `json` |
| `--log-file` | `TRANSECT_LOG_FILE` | file path | stderr |
| `--log-results` | `TRANSECT_LOG_RESULTS` | `true`, `false` | `false` |

Invalid values stop Transect at startup with a message naming the variable.

### Check results

With `--log-results`, every check run is logged too, as one entry per run, before it's saved. Results go where the other logs go, to `--log-file` or stderr, and are logged whatever `--log-level` is, since they're data rather than diagnostics. They're always JSON, even with `--log-format text`, which applies only to the other entries. Each result has `"logger": "transect.check_results"`, a `msg` of `check finished` or `check failed`, and the run's fields at the top level:

```json
{"ts": "2026-11-10T04:05:40.263433+00:00", "level": "info", "logger": "transect.check_results", "msg": "check finished", "host_id": 1, "host": "example.com", "check_name": "status_code", "started_at": "2026-11-10T04:05:40.012000Z", "duration_ms": 251.4, "results": {"status_code": 200}, "error": null}
```

The logger name `transect.check_results` won't change, so it's safe to filter on. To send results to Loki, have your log shipper (such as [Grafana Alloy](https://grafana.com/docs/alloy/)) collect stderr or the log file, and select results in LogQL by the `logger` field:

```logql
{app="transect"} | json | logger="transect.check_results" | error != ""
```

Use only `check_name` as a Loki label, if any, and keep `host` and `host_id` in the JSON body: one label value per host makes many small streams, which Loki handles poorly.

## Upgrading

```bash
git pull
uv sync
uv run transect migrate
```

Then restart the API.

## Development

See [DEVELOPMENT.md](DEVELOPMENT.md) for running tests, writing check modules, and managing migrations.

## License

MIT. See [LICENSE](LICENSE).
