from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt

from app.config import get_settings

Role = Literal["owner", "demo"]
ALGORITHM = "HS256"


def create_token(role: Role) -> str:
    settings = get_settings()
    settings.validate_secrets()
    exp = datetime.now(UTC) + timedelta(minutes=settings.token_ttl_minutes)
    return jwt.encode({"role": role, "exp": exp}, settings.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> dict[str, Any]:
    """Raises jwt.PyJWTError on invalid or expired tokens."""
    settings = get_settings()
    settings.validate_secrets()
    claims: dict[str, Any] = jwt.decode(
        token, settings.jwt_secret, algorithms=[ALGORITHM], options={"require": ["exp", "role"]}
    )
    return claims
