"""Database access: the engine and sessions, the SQLAlchemy tables, and the Pydantic models the API reads and returns."""
import ipaddress
import re
from collections.abc import Generator
from datetime import datetime
from functools import cache
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator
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
    """Create the engine for TRANSECT_DATABASE_URL on first use, so importing this module needs no config."""
    url = get_settings().database_url.get_secret_value()
    return create_engine(url, pool_pre_ping=True)  # pre-ping replaces connections a DB restart broke


@cache
def _sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False)


def new_session() -> Session:
    """Open a session on the configured database. Use it as a context manager so it's closed."""
    return _sessionmaker()()


def get_db() -> Generator[Session]:
    """Yield a config DB session for one request, closing it when the request finishes."""
    db = new_session()
    try:
        yield db
    finally:
        db.close()


class Base(DeclarativeBase):
    """Declarative base for the config DB's ORM models."""
    type_annotation_map: ClassVar[dict] = {
        datetime: DateTime(timezone=True),  # timestamptz: stored as UTC, returned timezone-aware
        dict: JSONB,
    }


class Host(Base):
    """A monitored host. Soft-deleted rows are kept so IDs are never reused."""
    __tablename__ = "hosts"
    __table_args__ = (
        # a host name is unique among active hosts; a deleted host can be added again
        Index("uq_hosts_active_host", "host", unique=True, postgresql_where="deleted_at IS NULL"),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    host: Mapped[str] = mapped_column(String(253))
    deleted_at: Mapped[datetime | None] = mapped_column(default=None) # soft delete


class HostCheck(Base):
    """A check configured on a host, keyed by (host_id, check_name)."""
    __tablename__ = "host_checks"
    host_id: Mapped[int] = mapped_column(ForeignKey("hosts.id"), primary_key=True)
    check_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    config: Mapped[dict] = mapped_column(default=dict)
    interval_seconds: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(default=None) # soft delete


class ApiKey(Base):
    """An API key. Only a SHA-256 hash of the secret is stored. Revoked rows are kept so IDs are never reused."""
    __tablename__ = "api_keys"
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    secret_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None) # soft delete


class SavedResult(Base):
    """One check run saved by the daemon, when saving is on. Kept when its host or check is soft-deleted.

    The primary key starts with host_id, which also serves the foreign key's lookups and per-host queries, and it includes started_at, which time partitioning requires of every unique constraint.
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
    """Accept a DNS name or IP address and return it in canonical form. Raises ValueError otherwise."""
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
    """Fields shared by the host request and response models."""
    host: str


class HostCreate(HostBase):
    """Body for POST /api/hosts. 'host' is normalized; URLs and host:port are rejected."""
    model_config = ConfigDict(json_schema_extra={"examples": [{"host": "example.com"}]})

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        """Normalize 'host'; pydantic turns normalize_host's ValueError into a validation error."""
        return normalize_host(value)


class HostResponse(HostBase):
    """A host as returned by the API."""
    model_config = ConfigDict(from_attributes=True)
    id: int


class CheckInfo(BaseModel):
    """An installed check module, as listed by GET /api/checks."""
    name: str
    default_interval: int
    config_schema: dict


class CheckPut(BaseModel):
    """Body for PUT /api/hosts/{host_id}/checks/{check_name}."""
    interval_seconds: int | None = Field(default=None, gt=0)
    config: dict = {}


class HostCheckResponse(BaseModel):
    """A check configured on a host, as returned by the API."""
    model_config = ConfigDict(from_attributes=True)
    check_name: str
    interval_seconds: int
    config: dict
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def available(self) -> bool:
        """False if the check module has been removed from transect.checks."""
        return self.check_name in REGISTRY
