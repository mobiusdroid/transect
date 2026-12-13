"""The Check base class every check module subclasses, and the CheckResult a check returns."""
import re
from abc import ABC, abstractmethod
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, JsonValue

VALIDATE_CHECK_NAME = re.compile(r"[a-z0-9_]+")


class CheckResult(BaseModel):
    """What a check returns. 'results' must be plain JSON: convert datetimes, bytes, etc. yourself.

    Attributes:
        results: What the check found.
        error: Why the check failed, or None if it didn't.
    """
    results: dict[str, JsonValue] = {}
    error: str | None = None
    model_config = ConfigDict(
        extra="forbid",
        allow_inf_nan=False,
        revalidate_instances="always",
    )


class Check(ABC):
    """Base class for all checks. Subclasses must implement the 'run' method and define a 'Config' class for configuration.

    'Config' must give an example through json_schema_extra={"examples": [...]}; the API docs show it, and a test enforces it.

    Attributes:
        name: The check's name in the API, using only a-z, 0-9 and _.
        Config: The pydantic model a host's config for this check is validated against.
    """
    name: ClassVar[str]
    Config: ClassVar[type[BaseModel]]

    def __init_subclass__(cls, **kwargs):
        """Reject a subclass whose 'name' isn't a valid check name, as soon as the class is defined.

        Args:
            **kwargs: Passed on to object.__init_subclass__.

        Raises:
            TypeError: If the subclass's 'name' is missing or has characters other than a-z, 0-9 and _.
        """
        super().__init_subclass__(**kwargs)
        name = getattr(cls, "name", None)
        if not isinstance(name, str) or not VALIDATE_CHECK_NAME.fullmatch(name):
            raise TypeError(
                f"{cls.__module__}.{cls.__qualname__}: check name must contain only "
                f"a-z, 0-9 and _ (got {name!r})"
            )

    @abstractmethod
    async def run(self, host: str, config: BaseModel) -> CheckResult:
        """Check 'host' once. Subclasses must implement this.

        Args:
            host: A DNS name or IP address. Anything protocol-specific (scheme, port, path) comes from 'config'.
            config: The host's config for this check, an instance of the subclass's Config.

        Returns:
            What the check found, or why it failed.
        """
