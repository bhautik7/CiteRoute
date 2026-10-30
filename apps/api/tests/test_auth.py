from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.deps import Principal, get_principal, require_owner


def _decode(token: str) -> dict[str, object]:
    return jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])


def _probe_client() -> TestClient:
    router = APIRouter()

    @router.get("/whoami")
    def whoami(p: Annotated[Principal, Depends(get_principal)]) -> dict[str, str]:
        return {"role": p.role, "workspace": p.workspace}

    @router.get("/owner-only")
    def owner_only(p: Annotated[Principal, Depends(require_owner)]) -> dict[str, str]:
        return {"workspace": p.workspace}

    probe = FastAPI()
    probe.include_router(router)
    return TestClient(probe)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_login_wrong_password_401(client: TestClient) -> None:
    r = client.post("/auth/login", json={"password": "nope"})
    assert r.status_code == 401


def test_login_owner_returns_owner_token(client: TestClient) -> None:
    r = client.post("/auth/login", json={"password": "owner-pass"})
    assert r.status_code == 200
    claims = _decode(r.json()["token"])
    assert claims["role"] == "owner"
    assert "exp" in claims
    assert _probe_client().get("/whoami", headers=_bearer(r.json()["token"])).json() == {
        "role": "owner",
        "workspace": "owner",
    }


def test_demo_token_has_demo_workspace(client: TestClient) -> None:
    token = client.post("/auth/demo").json()["token"]
    assert _decode(token)["role"] == "demo"
    r = _probe_client().get("/whoami", headers=_bearer(token))
    assert r.json() == {"role": "demo", "workspace": "demo"}


def test_require_owner_rejects_demo_403(client: TestClient) -> None:
    probe = _probe_client()
    demo = client.post("/auth/demo").json()["token"]
    owner = client.post("/auth/login", json={"password": "owner-pass"}).json()["token"]
    assert probe.get("/owner-only", headers=_bearer(demo)).status_code == 403
    assert probe.get("/owner-only").status_code == 401
    assert probe.get("/owner-only", headers=_bearer("garbage")).status_code == 401
    ok = probe.get("/owner-only", headers=_bearer(owner))
    assert ok.status_code == 200
    assert ok.json() == {"workspace": "owner"}
