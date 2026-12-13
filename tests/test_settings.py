import subprocess
import sys

import pytest

from transect.settings import ConfigError, get_settings

URL = "postgresql+psycopg://transect:hunter2@db.example:5432/transect"

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Run in an empty directory, so the project's .env isn't read, with the setting unset and no cached settings."""
    monkeypatch.chdir(tmp_path)
    for name in ("TRANSECT_DATABASE_URL", "TRANSECT_RESULTS_RETENTION_DAYS", "TRANSECT_LOG_LEVEL",
                 "TRANSECT_LOG_FORMAT", "TRANSECT_LOG_FILE", "TRANSECT_LOG_RESULTS"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

def test_missing_database_url_names_the_variable():
    """A missing database URL is reported by its variable's name."""
    with pytest.raises(ConfigError, match="set TRANSECT_DATABASE_URL in the environment or in .env"):
        get_settings()

def test_database_url_from_environment(monkeypatch):
    """TRANSECT_DATABASE_URL is read from the environment."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    assert get_settings().database_url.get_secret_value() == URL

def test_database_url_from_env_file(tmp_path):
    """TRANSECT_DATABASE_URL is read from .env, and other variables there are ignored."""
    (tmp_path / ".env").write_text(f"TRANSECT_DATABASE_URL={URL}\nPOSTGRES_PASSWORD=hunter2\n")
    assert get_settings().database_url.get_secret_value() == URL  # other variables in .env are ignored

def test_defaults(monkeypatch):
    """Every setting but the database URL has a default."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    settings = get_settings()
    assert settings.results_retention_days == 30
    assert (settings.log_level, settings.log_format, settings.log_file, settings.log_results) == (
        "info", "json", None, False)

def test_settings_from_environment(monkeypatch):
    """Every setting is read from the environment, with the log level and format in any case."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_RESULTS_RETENTION_DAYS", "7")
    monkeypatch.setenv("TRANSECT_LOG_LEVEL", "WARNING")  # any case
    monkeypatch.setenv("TRANSECT_LOG_FORMAT", "Text")
    monkeypatch.setenv("TRANSECT_LOG_FILE", "/var/log/transect.log")
    monkeypatch.setenv("TRANSECT_LOG_RESULTS", "true")
    settings = get_settings()
    assert settings.results_retention_days == 7
    assert (settings.log_level, settings.log_format, settings.log_file, settings.log_results) == (
        "warning", "text", "/var/log/transect.log", True)

def test_logging_settings_from_env_file(tmp_path):
    """Logging settings are read from .env."""
    (tmp_path / ".env").write_text(f"TRANSECT_DATABASE_URL={URL}\nTRANSECT_LOG_RESULTS=1\nTRANSECT_LOG_FORMAT=text\n")
    assert (get_settings().log_results, get_settings().log_format) == (True, "text")

@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
def test_log_results_false_values(monkeypatch, value):
    """The usual false values turn TRANSECT_LOG_RESULTS off."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_LOG_RESULTS", value)
    assert get_settings().log_results is False

def test_empty_variable_counts_as_unset(monkeypatch):
    """An empty variable counts as unset."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_LOG_FILE", "")
    assert get_settings().log_file is None

@pytest.mark.parametrize("name, value", [
    ("TRANSECT_LOG_LEVEL", "verbose"),
    ("TRANSECT_LOG_FORMAT", "jsno"),
    ("TRANSECT_LOG_RESULTS", "maybe"),
])
def test_invalid_logging_settings_name_the_variable(monkeypatch, name, value):
    """An invalid logging setting is reported by its variable's name."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=f"^fix {name} \\("):
        get_settings()

def test_missing_and_invalid_settings_are_reported_together(monkeypatch):
    """Missing and invalid settings are reported in one message."""
    monkeypatch.setenv("TRANSECT_LOG_FORMAT", "xml")
    with pytest.raises(ConfigError, match="^set TRANSECT_DATABASE_URL; fix TRANSECT_LOG_FORMAT"):
        get_settings()

def test_retention_must_be_positive(monkeypatch):
    """A retention period of 0 days is rejected."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    monkeypatch.setenv("TRANSECT_RESULTS_RETENTION_DAYS", "0")
    with pytest.raises(ConfigError, match="TRANSECT_RESULTS_RETENTION_DAYS"):
        get_settings()

def test_password_is_hidden_when_settings_are_printed(monkeypatch):
    """The database password doesn't appear in the settings' repr."""
    monkeypatch.setenv("TRANSECT_DATABASE_URL", URL)
    assert "hunter2" not in repr(get_settings())

def test_cli_reports_missing_config_without_a_traceback(tmp_path):
    """The CLI reports missing settings in one line and exits 1, without a traceback."""
    script = "import sys; from transect.cli import main; sys.argv = ['transect', 'keys', 'list']; main()"
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, cwd=tmp_path, env={},
                       check=False)  # a non-zero exit is what's being tested
    assert r.returncode == 1
    assert r.stderr == "transect: set TRANSECT_DATABASE_URL in the environment or in .env; see .env.example\n"
