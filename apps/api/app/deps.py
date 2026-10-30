import re
from dataclasses import dataclass
from typing import Annotated, Literal

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth import OWNER_SUBJECT, decode_token

_bearer = HTTPBearer(auto_error=False)
_DEMO_SUBJECT = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Principal:
    role: Literal["owner", "demo"]
    workspace: str
    # who owns chat sessions: "owner", or the demo token's random per-visitor id
    subject: str = OWNER_SUBJECT


def get_principal(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing token")
    if creds is None:
        raise unauthorized
    try:
        claims = decode_token(creds.credentials)
    except jwt.PyJWTError:
        raise unauthorized from None
    role, sub = claims["role"], claims.get("sub")
    if role == "owner":
        # single owner: tokens issued before subjects existed carry no sub
        if sub not in (None, OWNER_SUBJECT):
            raise unauthorized
        return Principal(role="owner", workspace="owner", subject=OWNER_SUBJECT)
    if role == "demo":
        # demo tokens without a per-visitor subject (pre-subject tokens) are rejected
        if not isinstance(sub, str) or not _DEMO_SUBJECT.fullmatch(sub):
            raise unauthorized
        return Principal(role="demo", workspace="demo", subject=sub)
    raise unauthorized


def require_owner(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if principal.role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Owner access required")
    return principal
