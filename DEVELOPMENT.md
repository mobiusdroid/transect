# Development

For installation, see the [README](README.md).

## Running locally

Restart the API automatically on code changes:

```bash
uv run transect api --reload
```

List discovered check modules:

```bash
uv run transect checks
```

Open a `psql` shell on the development database, then run `\d` to list tables or `\d hosts` to describe one:

```bash
docker compose exec db psql -U transect
```

Stop Postgres with `docker compose stop db`. Its data is kept in the `pgdata` volume; `docker compose down -v` deletes it.

Postgres only uses `POSTGRES_PASSWORD` from `.env` when it first creates the volume. To change the password later, change it in Postgres too, or delete the volume and start again.

## Run tests and audits (same stuff run in CI)

The tests need Postgres running (`docker compose up -d --wait db`)

[Gitleaks](https://github.com/gitleaks/gitleaks) is also required

```bash
uv run pytest
uv run pip-audit
uv run ruff check .
gitleaks detect --verbose --source .
```

Tests use their own database, set by `TRANSECT_TEST_DATABASE_URL` in `.env` (`transect_test` on the same server, in `.env.example`). It's created on first use, and every test run drops and recreates its schema with the migrations. The database name must end in `_test`, so the tests can't wipe a real database.

`.gitleaks.toml` adds a rule that catches real Transect API keys, and allows the short fake ones the tests use.

## Writing a check module

Add a module to `src/transect/checks/`. It's discovered automatically, so no registration is needed.

A check subclasses `Check` and defines:

- `name`: lowercase letters, digits, and underscores only
- `Config`: a Pydantic model with an example in `json_schema_extra={"examples": [...]}`. The API docs show it, and a test fails without it.
- `run(self, host, config)`: an async method that returns a `CheckResult`. `results` must be plain JSON, so convert datetimes, bytes, and similar values yourself.

`host` is a DNS name or IP address. Anything protocol-specific, such as a scheme, port, or path, belongs in `Config`. A check times out after 15 seconds.

Restart the API and daemon after adding a module. Until then, the API returns `{"detail":"Unknown check: checkname"}`.

Add unit tests to `tests/` for each new module. If you remove an included module, remove its tests too.

## Database migrations

Schema changes are managed with Alembic, and migrations live in `src/transect/migrations/versions/`. After changing a model in `src/transect/db.py`:

```bash
uv run alembic revision --autogenerate -m "describe the change"  # review the generated file before committing
uv run transect migrate
uv run alembic check  # confirms the models and database match
```

Roll back one migration with `uv run alembic downgrade -1`.

## Git workflow so I don't forget

```bash
git switch -c feat/http-check # make code changes, run tests and audits before pushing
git push -u origin feat/http-check
gh pr create --fill
gh pr merge --squash --delete-branch
git switch main && git pull
```

## TODO

- prometheus endpoint?
- add example grafana dashboard showing how to query json fields in postgres?
- timescaledb option
