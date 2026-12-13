"""Configuration from environment variables, or a .env file in the current directory.

Environment variables take precedence over .env. Nothing secret has a default.
"""
from functools import cache
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """Required configuration is missing or invalid. The message says what to set."""


class Settings(BaseSettings):
    """Transect's configuration, from TRANSECT_* environment variables or .env.

    Attributes:
        database_url: The Postgres URL for the database that holds config and results.
        results_retention_days: `transect results prune` deletes saved results older than this.
        log_level: The lowest level of transect.* logs to write.
        log_format: json for log shippers, text for a console.
        log_file: Write logs here instead of stderr.
        log_results: Log every check run to the transect.check_results logger
            (transect.logs.RESULTS_LOGGER), before it's saved.
    """

    # an empty variable counts as unset, so TRANSECT_LOG_FILE= means stderr rather than a file named ""
    model_config = SettingsConfigDict(env_prefix="TRANSECT_", env_file=".env", extra="ignore", env_ignore_empty=True)

    # SecretStr keeps the password out of reprs, so it can't leak through a printed settings object or traceback
    database_url: SecretStr
    results_retention_days: int = Field(default=30, gt=0)

    log_level: Literal["debug", "info", "warning", "error"] = "info"
    log_format: Literal["json", "text"] = "json"
    log_file: str | None = None
    log_results: bool = False

    @field_validator("log_level", "log_format", mode="before")
    @classmethod
    def _lowercase(cls, value: object) -> object:
        """Accept INFO as well as info.

        Args:
            value: The variable's value, before validation.

        Returns:
            'value' in lowercase if it's a string, otherwise unchanged.
        """
        return value.lower() if isinstance(value, str) else value


@cache
def get_settings() -> Settings:
    """Load the settings once.

    Returns:
        The settings, the same object on every call.

    Raises:
        ConfigError: Naming each missing or invalid variable.
    """
    try:
        return Settings()
    except ValidationError as e:
        missing, invalid = [], []
        for err in e.errors():
            name = f"TRANSECT_{str(err['loc'][0]).upper()}"
            if err["type"] == "missing":
                missing.append(name)
            else:
                invalid.append(f"{name} ({err['msg'].lower()})")
        problems = []
        if missing:
            problems.append(f"set {', '.join(missing)}")
        if invalid:
            problems.append(f"fix {', '.join(invalid)}")
        raise ConfigError(f"{'; '.join(problems)} in the environment or in .env; see .env.example") from None
