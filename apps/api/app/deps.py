from dataclasses import dataclass
from typing import Annotated, Literal

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.auth import decode_token

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    role: Literal["owner", "demo"]
    workspace: str


def get_principal(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing token")
    if creds is None:
        raise unauthorized
    try:
        role = decode_token(creds.credentials)["role"]
    except jwt.PyJWTError:
        raise unauthorized from None
    if role == "owner":
        return Principal(role="owner", workspace="owner")
    if role == "demo":
        return Principal(role="demo", workspace="demo")
    raise unauthorized


def require_owner(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if principal.role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Owner access required")
    return principal
