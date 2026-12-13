"""API key authentication.

Tokens look like tsk_<key_id>_<secret>. The prefix makes leaked tokens easy to spot and lets secret
scanners and the log redaction in transect.logs match them; the key ID lets us fetch the row directly.
Only a SHA-256 hash of the secret is stored. A slow password hash isn't needed because the secret is
32 random bytes, not something a person chose.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from transect.db import ApiKey, get_db

PREFIX = "tsk"

# last_used_at is only written when it's older than this, so most requests don't need a write lock
LAST_USED_RESOLUTION = timedelta(seconds=60)

log = logging.getLogger(__name__)

# auto_error=False so a missing header gets the same 401 and log line as a bad key
bearer = HTTPBearer(auto_error=False, description="An API key from `transect keys create`")


def hash_secret(secret: str) -> str:
    """Hash a key's secret the way api_keys.secret_hash stores it.

    Args:
        secret: The secret part of a token.

    Returns:
        The hex SHA-256 of 'secret'.
    """
    return hashlib.sha256(secret.encode()).hexdigest()


def parse_token(token: str) -> tuple[int, str] | None:
    """Split an API key token into its key ID and secret.

    Args:
        token: The bearer token, expected as tsk_<key_id>_<secret>.

    Returns:
        (key_id, secret), or None if the token isn't in that form.
    """
    prefix, _, rest = token.partition("_")
    key_id, _, secret = rest.partition("_")  # the secret may itself contain '_'
    if prefix != PREFIX or not (key_id.isascii() and key_id.isdigit()) or len(key_id) > 18 or not secret:
        return None
    return int(key_id), secret


def create_api_key(db: Session, name: str) -> tuple[ApiKey, str]:
    """Create an API key.

    Args:
        db: The session to save the key with. It's committed.
        name: What the key is for, such as grafana or ci.

    Returns:
        The saved key and its token. Only a hash of the secret is stored, so the token can't be recovered later.
    """
    secret = secrets.token_urlsafe(32)
    key = ApiKey(name=name, secret_hash=hash_secret(secret))
    db.add(key)
    db.commit()
    db.refresh(key)
    return key, f"{PREFIX}_{key.id}_{secret}"


def require_api_key(request: Request,
                    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
                    db: Annotated[Session, Depends(get_db)]) -> ApiKey:
    """Return the request's API key, or raise 401. Records the time of use, to within LAST_USED_RESOLUTION.

    Logs the key ID on rejection, never the token.

    Args:
        request: The request being authenticated, for the log lines.
        credentials: The bearer token from the Authorization header, or None if there isn't one.
        db: The request's session.

    Returns:
        The key the token belongs to.

    Raises:
        HTTPException: 401 if the token is missing, malformed, unknown, wrong or revoked.
    """
    def reject(reason: str, key_id: int | None = None) -> HTTPException:
        """Log why a token was rejected and build the 401 to raise.

        Args:
            reason: Why the token was rejected, for the log.
            key_id: The token's key ID, if it got far enough to have one.

        Returns:
            The 401, for the caller to raise. Every reason gets the same response, so clients can't tell them apart.
        """
        log.warning("api key rejected", extra={"fields": {
            "reason": reason, "key_id": key_id, "method": request.method, "path": request.url.path,
            "client": request.client.host if request.client else None,
        }})
        return HTTPException(status_code=401, detail="Invalid or missing API key",
                             headers={"WWW-Authenticate": "Bearer"})

    if credentials is None:
        raise reject("missing")
    parsed = parse_token(credentials.credentials)
    if parsed is None:
        raise reject("malformed")
    key_id, secret = parsed
    key = db.get(ApiKey, key_id)
    if key is None:
        raise reject("unknown key", key_id)
    if not hmac.compare_digest(key.secret_hash, hash_secret(secret)):
        raise reject("wrong secret", key_id)
    if key.revoked_at is not None:
        raise reject("revoked", key_id)

    log.debug("api key accepted", extra={"fields": {"key_id": key.id, "key_name": key.name,
                                                   "method": request.method, "path": request.url.path}})
    record_use(db, key)
    return key


def record_use(db: Session, key: ApiKey) -> None:
    """Set key.last_used_at to now, unless it was set within LAST_USED_RESOLUTION.

    Checking the loaded value first means most requests never write. The UPDATE repeats the check so
    concurrent requests that all saw a stale value change the row once, not once each.

    Args:
        db: The session to write with. It's committed if the time is updated.
        key: The key that was used.
    """
    now = datetime.now(UTC)
    stale = now - LAST_USED_RESOLUTION
    if key.last_used_at is not None and key.last_used_at > stale:
        return
    db.execute(update(ApiKey)
               .where(ApiKey.id == key.id, or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at <= stale))
               .values(last_used_at=now))
    db.commit()
