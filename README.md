# transect

Transect is a REST API-driven host monitoring framework. You add hosts and assign checks to them through the API, and a daemon runs those checks on a schedule. Check modules are pluggable and return JSON results.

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

Transect stores its configuration in PostgreSQL, and check results too if you turn [saving](#results) on. It reads the connection URL from `TRANSECT_DATABASE_URL`, which is required:

```bash
export TRANSECT_DATABASE_URL=postgresql+psycopg://user:password@db.example.com:5432/transect
```

Transect also reads `TRANSECT_*` variables from a `.env` file in the current directory, so run `transect` commands from the project root when you use one. A variable set in the environment overrides `.env`. Without a URL, `transect` exits with a message saying what to set.

The API, the daemon, and every `transect` command use the same URL, so set it wherever they run. In production, pass it the way your platform handles secrets, such as a systemd `EnvironmentFile` or a Docker or Kubernetes secret exposed as an environment variable. Transect works with self-hosted and managed Postgres; it needs no extensions.

## Running Transect

The API and the daemon are separate processes, so start each in its own terminal:

```bash
uv run transect api     # http://127.0.0.1:8000
uv run transect daemon --log-console  # runs checks on schedule, printing each result
```

The daemon picks up host and check changes within 5 seconds, without a restart.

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

## Results

The daemon logs every result to `--log-file`, or prints them with `--log-console` (see [Logging](#logging)). It can also save them to the database, in the `check_results` table. Saving is off by default; turn it on with either:

```bash
uv run transect daemon --save-results
export TRANSECT_SAVE_RESULTS=true  # or set it in .env
```

It's all or nothing: every check on every host is saved. Results from `POST /api/hosts/{host_id}/run` are returned but never saved.

The daemon saves results in batches, at least every 5 seconds. If the database is unreachable, it keeps up to 10,000 results in memory and retries; past that, it drops the oldest and logs how many. When the daemon is stopped, running checks get 5 seconds to finish, and their results are saved before it exits.

### Reading results

Saved results are available from the API, for all of a host's checks or for one:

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

To page through more results than `limit`, pass the last result's `started_at` as the next request's `end_at` (when going back in time) or `start_at` (when going forward). Since `start_at` is inclusive, going forward returns that last result again as the first one of the next page; skip it. On `/api/hosts/{host_id}/results`, going back in time can skip a result from another check that started in the same microsecond as the page's last result. That's rare; paging one check at a time avoids it.

### Database size

Saved results add up to `hosts × checks per host × 86,400 ÷ interval in seconds` rows a day. A row takes about 300 bytes, index included, for checks with small results such as the included ones.

| Hosts | Checks each | Interval | Rows a day | Kept for 30 days |
|---|---|---|---|---|
| 100 | 2 | 60s | 288,000 | 8.6 million, about 3 GB |
| 1,000 | 5 | 60s | 7.2 million | 216 million, about 65 GB |

### Deleting old results

Saved results are kept until you prune them:

```bash
uv run transect results prune           # older than TRANSECT_RESULTS_RETENTION_DAYS, 30 by default
uv run transect results prune --days 7  # older than 7 days
```

It deletes in batches of 5,000 rows, each in its own short transaction, so it doesn't hold up the daemon's inserts. Run it once a day with your scheduler, for example from cron:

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

Then `sudo systemctl enable --now transect-prune.timer`. Adjust the paths for your install, and run it as the same user, with the same database settings, as the daemon.

Deleted rows don't shrink the table's files right away: Postgres's autovacuum frees the space, and new results reuse it.

## Logging

Logs are JSON on stderr by default. Logging options go before the subcommand:

```bash
uv run transect --log-level debug --log-format text --log-file daemon_log.txt daemon
```

| Option | Environment variable | Values | Default |
|---|---|---|---|
| `--log-level` | `TRANSECT_LOG_LEVEL` | `debug`, `info`, `warning`, `error` | `info` |
| `--log-format` | `TRANSECT_LOG_FORMAT` | `text`, `json` | `json` |
| `--log-file` | `TRANSECT_LOG_FILE` | file path | stderr |

The daemon's check results are logged to `--log-file`, but not printed to stderr unless you pass `--log-console` to `daemon`. It combines with `--log-file` and `--save-results` in any combination:

```bash
uv run transect --log-file daemon_log.txt daemon --log-console --save-results
```

With `--log-file` and `--log-console` together, everything is written to the file, and only check results are printed too. Results are logged at `info`, so `--log-level warning` or above leaves them out everywhere.

## Upgrading

```bash
git pull
uv sync
uv run transect migrate
```

Then restart the API and daemon.

## Development

See [DEVELOPMENT.md](DEVELOPMENT.md) for running tests, writing check modules, and managing migrations.

## License

MIT. See [LICENSE](LICENSE).
