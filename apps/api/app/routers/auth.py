import hmac

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.auth import create_token
from app.config import get_settings
from app.ratelimit import limit_demo, limit_login

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    password: str


class TokenResponse(BaseModel):
    token: str


@router.post("/login", dependencies=[Depends(limit_login)])
def login(body: LoginRequest) -> TokenResponse:
    settings = get_settings()
    settings.validate_secrets()
    if not hmac.compare_digest(body.password.encode(), settings.owner_password.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid credentials")
    return TokenResponse(token=create_token("owner"))


@router.post("/demo", dependencies=[Depends(limit_demo)])
def demo() -> TokenResponse:
    return TokenResponse(token=create_token("demo"))
