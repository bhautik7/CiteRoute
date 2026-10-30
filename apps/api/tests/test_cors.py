from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

PREFLIGHT_HEADERS = {
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization,content-type",
}


def test_cors_preflight_from_allowed_origin_succeeds(client: TestClient) -> None:
    r = client.options(
        "/chat/stream", headers={"Origin": "http://localhost:3000", **PREFLIGHT_HEADERS}
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    allowed = r.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed
    assert "content-type" in allowed


def test_cors_preflight_from_other_origin_has_no_allow_header(client: TestClient) -> None:
    r = client.options(
        "/chat/stream", headers={"Origin": "https://evil.example", **PREFLIGHT_HEADERS}
    )
    assert "access-control-allow-origin" not in r.headers


def test_cors_exposes_session_id_header(client: TestClient) -> None:
    r = client.get("/healthz", headers={"Origin": "http://localhost:3000"})
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "x-session-id" in r.headers["access-control-expose-headers"].lower()


def test_cors_origins_setting_is_comma_separated() -> None:
    settings = Settings(cors_origins=" https://a.example, https://b.example ,")
    assert settings.cors_origin_list == ["https://a.example", "https://b.example"]
    app = create_app(settings)
    with TestClient(app) as c:
        ok = c.options("/healthz", headers={"Origin": "https://b.example", **PREFLIGHT_HEADERS})
        assert ok.headers["access-control-allow-origin"] == "https://b.example"
        no = c.options("/healthz", headers={"Origin": "http://localhost:3000", **PREFLIGHT_HEADERS})
        assert "access-control-allow-origin" not in no.headers
