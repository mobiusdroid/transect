import subprocess
import sys

import pytest

from transect.settings import ConfigError, get_settings

URL = "postgresql+psycopg://transect:hunter2@db.example:5432/transect"

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Run in an empty directory, so the project's .env isn't read, with the setting unset and no cached settings."""
    monkeypatch.chdir(tmp_path)
    for name in ("TRANSECT_DATABASE_URL", "TRANSECT_SAVE_RESULTS", "TRANSECT_RESULTS_RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

def test_missing_database_url_names_the_variable():
    with pytest.raises(ConfigError, match="set TRANSECT_DATABASE_URL in the environment or in .env"):
        get_settings()

def test_database_url_from_environment(monkeypatch):
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    assert get_settings().database_url.get_secret_value() == URL

def test_database_url_from_env_file(tmp_path):
    (tmp_path / ".env").write_text(f"TRANSECT_DATABASE_URL={URL}\nPOSTGRES_PASSWORD=hunter2\n")
    assert get_settings().database_url.get_secret_value() == URL  # other variables in .env are ignored

def test_results_are_not_saved_by_default(monkeypatch):
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    settings = get_settings()
    assert settings.save_results is False
    assert settings.results_retention_days == 30

def test_results_settings_from_environment(monkeypatch):
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_SAVE_RESULTS", "true")
    monkeypatch.setenv("TRANSECT_RESULTS_RETENTION_DAYS", "7")
    assert get_settings().save_results is True
    assert get_settings().results_retention_days == 7

def test_retention_must_be_positive(monkeypatch):
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_RESULTS_RETENTION_DAYS", "0")
    with pytest.raises(ConfigError, match="TRANSECT_RESULTS_RETENTION_DAYS"):
        get_settings()

def test_password_is_hidden_when_settings_are_printed(monkeypatch):
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    assert "hunter2" not in repr(get_settings())

def test_cli_reports_missing_config_without_a_traceback(tmp_path):
    script = "import sys; from transect.cli import main; sys.argv = ['transect', 'keys', 'list']; main()"
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=tmp_path, env={},
                       check=False)  # a non-zero exit is what's being tested
    assert r.returncode == 1
    assert r.stderr == "transect: set TRANSECT_DATABASE_URL in the environment or in .env; see .env.example\n"
