import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt

from app.config import get_settings

Role = Literal["owner", "demo"]
ALGORITHM = "HS256"


OWNER_SUBJECT = "owner"


def create_token(role: Role) -> str:
    """Signed token. ``sub`` is "owner" for the owner and a random uuid4 hex per demo token,
    so each demo visitor only sees their own chat sessions."""
    settings = get_settings()
    settings.validate_secrets()
    exp = datetime.now(UTC) + timedelta(minutes=settings.token_ttl_minutes)
    sub = OWNER_SUBJECT if role == "owner" else uuid.uuid4().hex
    claims = {"role": role, "sub": sub, "exp": exp}
    return jwt.encode(claims, settings.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> dict[str, Any]:
    """Raises jwt.PyJWTError on invalid or expired tokens."""
    settings = get_settings()
    settings.validate_secrets()
    claims: dict[str, Any] = jwt.decode(
        token, settings.jwt_secret, algorithms=[ALGORITHM], options={"require": ["exp", "role"]}
    )
    return claims
