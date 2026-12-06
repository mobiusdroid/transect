"""Configuration from environment variables, or a .env file in the current directory.

Environment variables take precedence over .env. Nothing secret has a default.
"""
from functools import cache

from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """Required configuration is missing or invalid. The message says what to set."""


class Settings(BaseSettings):
    """Transect's configuration, from TRANSECT_* environment variables or .env."""

    model_config = SettingsConfigDict(env_prefix="TRANSECT_", env_file=".env", extra="ignore")

    # SecretStr keeps the password out of reprs, so it can't leak through a printed settings object or traceback
    database_url: SecretStr
    # the daemon saves every result to check_results; results from POST /api/hosts/{id}/run are never saved
    save_results: bool = False
    # `transect results prune` deletes saved results older than this
    results_retention_days: int = Field(default=30, gt=0)


@cache
def get_settings() -> Settings:
    """Load the settings once. Raises ConfigError naming each missing or invalid variable."""
    try:
        return Settings()
    except ValidationError as e:
        names = ", ".join(f"TRANSECT_{str(err['loc'][0]).upper()}" for err in e.errors())
        raise ConfigError(f"set {names} in the environment or in .env; see .env.example") from None
