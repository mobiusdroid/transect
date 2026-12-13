"""Database access: the engine and sessions, the SQLAlchemy tables, and the Pydantic models the API reads and returns."""
import ipaddress
import re
from collections.abc import Generator
from datetime import datetime
from functools import cache
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, computed_field, field_validator
from sqlalchemy import (
    DateTime,
    Double,
    Engine,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    create_engine,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from transect.checks import REGISTRY
from transect.settings import get_settings


@cache
def get_engine() -> Engine:
    """Create the engine for TRANSECT_DATABASE_URL on first use, so importing this module needs no config.

    Returns:
        The engine, the same one on every call.
    """
    url = get_settings().database_url.get_secret_value()
    return create_engine(url, pool_pre_ping=True)  # pre-ping replaces connections a DB restart broke


@cache
def _sessionmaker() -> sessionmaker[Session]:
    """Create the session factory on first use, bound to get_engine's engine.

    Returns:
        The session factory, the same one on every call.
    """
    return sessionmaker(bind=get_engine(), autoflush=False)


def new_session() -> Session:
    """Open a session on the configured database. Use it as a context manager so it's closed.

    Returns:
        A new session. It doesn't connect until it's first used.
    """
    return _sessionmaker()()


def get_db() -> Generator[Session]:
    """Open a database session for one request, and close it when the request finishes.

    Yields:
        The session.
    """
    db = new_session()
    try:
        yield db
    finally:
        db.close()


class Base(DeclarativeBase):
    """Declarative base for the ORM models."""
    type_annotation_map: ClassVar[dict] = {
        datetime: DateTime(timezone=True),  # timestamptz: stored as UTC, returned timezone-aware
        dict: JSONB,
    }


class Host(Base):
    """A monitored host. Soft-deleted rows are kept so IDs are never reused.

    Attributes:
        id: The host's ID.
        host: The host's DNS name or IP address, normalized by normalize_host.
        deleted_at: When the host was deleted, or None while it's active.
    """
    __tablename__ = "hosts"
    __table_args__ = (
        # a host name is unique among active hosts; a deleted host can be added again
        Index("uq_hosts_active_host", "host", unique=True, postgresql_where="deleted_at IS NULL"),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    host: Mapped[str] = mapped_column(String(253))
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)


class HostCheck(Base):
    """A check configured on a host, keyed by (host_id, check_name).

    Attributes:
        host_id: The host the check runs on.
        check_name: The check's name, as in transect.checks.REGISTRY.
        config: The check's config, as validated by its Config.
        created_at: When the row was created.
        updated_at: When the row last changed.
        deleted_at: When the check was removed from the host, or None while it's active.
    """
    __tablename__ = "host_checks"
    host_id: Mapped[int] = mapped_column(ForeignKey("hosts.id"), primary_key=True)
    check_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    config: Mapped[dict] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)


class ApiKey(Base):
    """An API key. Only a SHA-256 hash of the secret is stored. Revoked rows are kept so IDs are never reused.

    Attributes:
        id: The key's ID, which is also part of its token.
        name: What the key is for.
        secret_hash: The hex SHA-256 of the token's secret.
        created_at: When the key was created.
        last_used_at: When the key was last accepted, to within auth.LAST_USED_RESOLUTION, or None if never.
        revoked_at: When the key was revoked, or None while it's active.
    """
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    secret_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)


class SavedResult(Base):
    """One check run, saved by the API's run endpoints. Kept when its host or check is soft-deleted.

    The primary key starts with host_id, which also serves the foreign key's lookups and per-host queries, and it includes started_at, which time partitioning requires of every unique constraint.

    Attributes:
        host_id: The host the check ran on.
        check_name: The check that ran.
        started_at: When the run started.
        duration_ms: How long the run took.
        results: What the check found.
        error: Why the run failed, or None if it didn't.
    """
    __tablename__ = "check_results"
    __table_args__ = (
        Index("ix_check_results_started_at", "started_at"),  # for `transect results prune`
    )
    host_id: Mapped[int] = mapped_column(ForeignKey("hosts.id"), primary_key=True)
    check_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(primary_key=True)
    duration_ms: Mapped[float] = mapped_column(Double)
    results: Mapped[dict]
    error: Mapped[str | None] = mapped_column(Text)


_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")

def normalize_host(value: str) -> str:
    """Accept a DNS name or IP address and return it in canonical form.

    Args:
        value: A host as a client gave it.

    Returns:
        An IP address in its standard form, or a DNS name in lowercase without a trailing dot.

    Raises:
        ValueError: If 'value' is a URL, includes a port, or isn't a valid DNS name or IP address.
    """
    value = value.strip()
    if "://" in value or any(c in value for c in "/?#@"):
        raise ValueError("expected a DNS name or IP address, not a URL; set the scheme, port and path in the check's config")
    try:
        return str(ipaddress.ip_address(value.removeprefix("[").removesuffix("]")))
    except ValueError:
        pass
    if ":" in value:
        raise ValueError("expected a host without a port; set the port in the check's config")
    name = value.lower().removesuffix(".")
    try:
        ascii_name = name.encode("idna").decode()
    except UnicodeError:
        raise ValueError(f"{value!r} is not a valid DNS name") from None
    if len(ascii_name) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in ascii_name.split(".")):
        raise ValueError(f"{value!r} is not a valid DNS name")
    return name


class HostBase(BaseModel):
    """Fields shared by the host request and response models.

    Attributes:
        host: The host's DNS name or IP address.
    """
    host: str


class HostCreate(HostBase):
    """Body for POST /api/hosts. 'host' is normalized; URLs and host:port are rejected."""
    model_config = ConfigDict(json_schema_extra={"examples": [{"host": "example.com"}]})

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        """Normalize 'host'; pydantic turns normalize_host's ValueError into a validation error.

        Args:
            value: The host as the client sent it.

        Returns:
            The host, normalized by normalize_host.
        """
        return normalize_host(value)


class HostResponse(HostBase):
    """A host as returned by the API."""
    model_config = ConfigDict(from_attributes=True)
    id: int


class CheckInfo(BaseModel):
    """An installed check module, as listed by GET /api/checks."""
    name: str
    config_schema: dict


class CheckPut(BaseModel):
    """Body for PUT /api/hosts/{host_id}/checks/{check_name}."""
    # unknown keys are rejected, so a client still sending interval_seconds learns it's gone
    model_config = ConfigDict(extra="forbid")
    config: dict = {}


class HostCheckResponse(BaseModel):
    """A check configured on a host, as returned by the API."""
    model_config = ConfigDict(from_attributes=True)
    check_name: str
    config: dict
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def available(self) -> bool:
        """False if the check module has been removed from transect.checks."""
        return self.check_name in REGISTRY
