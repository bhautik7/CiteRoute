import uuid
from collections.abc import Generator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.auth import create_token
from app.config import Settings
from app.cost import estimate
from app.main import app
from app.models import ChatSession, Message, RouteLog
from app.routers import admin

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
STRONG, WEAK = Settings().gemini_strong_model, "llama-3.1-8b-instant"  # baseline follows config


def _auth(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_token(role)}"}  # type: ignore[arg-type]


@pytest.fixture
def stats_client(client: TestClient) -> Generator[TestClient]:
    app.dependency_overrides[admin.get_now] = lambda: NOW
    yield client
    app.dependency_overrides.pop(admin.get_now, None)


def _log(
    s: Session,
    workspace: str,
    at: datetime,
    tier: str,
    model: str,
    tokens: tuple[int, int],
    latency_ms: int,
) -> None:
    chat = ChatSession(workspace=workspace, owner_subject="owner")
    s.add(chat)
    s.flush()
    msg = Message(session_id=chat.id, role="assistant", content="a", created_at=at)
    s.add(msg)
    s.flush()
    s.add(
        RouteLog(
            message_id=msg.id,
            tier=tier,
            score=0.5,
            model=model,
            latency_ms=latency_ms,
            tokens_in=tokens[0],
            tokens_out=tokens[1],
            est_cost=estimate(model, *tokens),
        )
    )


@pytest.fixture
def seeded(engine: Engine) -> None:
    with Session(engine) as s:
        # owner: 4 answers inside a 3-day window (Oct 28..30 UTC) and 1 just before it
        _log(
            s, "owner", datetime(2026, 10, 30, 10, tzinfo=UTC), "strong", STRONG, (1000, 200), 1000
        )
        _log(s, "owner", datetime(2026, 10, 30, 11, tzinfo=UTC), "weak", WEAK, (1000, 200), 200)
        _log(s, "owner", datetime(2026, 10, 29, 23, 30, tzinfo=UTC), "weak", WEAK, (1000, 200), 300)
        _log(
            s,
            "owner",
            datetime(2026, 10, 28, 0, 0, tzinfo=UTC),
            "none",
            "retrieval-only",
            (0, 0),
            50,
        )
        _log(
            s, "owner", datetime(2026, 10, 27, 23, 59, tzinfo=UTC), "strong", STRONG, (9, 9), 99999
        )
        # demo workspace: one strong answer
        _log(s, "demo", datetime(2026, 10, 30, 9, tzinfo=UTC), "strong", STRONG, (2000, 0), 5000)
        s.commit()


def test_routing_stats_aggregates_route_logs(stats_client: TestClient, seeded: None) -> None:
    r = stats_client.get("/admin/routing-stats?days=3", headers=_auth("owner"))
    assert r.status_code == 200, r.text
    body = r.json()

    strong_cost = (0.30 * 1000 + 2.50 * 200) / 1e6  # 0.0008
    weak_cost = (0.05 * 1000 + 0.08 * 200) / 1e6  # 0.000066
    actual, baseline = strong_cost + 2 * weak_cost, 3 * strong_cost

    assert body["days"] == 3
    assert body["baseline_model"] == STRONG
    assert body["strong_share"] == pytest.approx(1 / 3)  # strong / (strong + weak)
    assert body["cost_saved_pct"] == pytest.approx(100 * (baseline - actual) / baseline)
    assert body["cost_saved_pct"] == pytest.approx(61.1666, abs=1e-3)
    assert body["p95_latency_ms"] == 1000  # nearest rank over [50, 200, 300, 1000]

    totals = body["totals"]
    assert totals["answers"] == 4
    assert (totals["strong"], totals["weak"], totals["other"]) == (1, 2, 1)
    assert (totals["tokens_in"], totals["tokens_out"]) == (3000, 600)
    assert totals["cost_usd"] == pytest.approx(actual)
    assert totals["baseline_cost_usd"] == pytest.approx(baseline)
    assert totals["cost_saved_usd"] == pytest.approx(baseline - actual)

    days = body["by_day"]
    assert [d["date"] for d in days] == ["2026-10-28", "2026-10-29", "2026-10-30"]
    assert [(d["total"], d["strong"], d["weak"], d["other"]) for d in days] == [
        (1, 0, 0, 1),
        (1, 0, 1, 0),
        (2, 1, 1, 0),
    ]
    assert days[0]["cost_usd"] == 0.0
    assert days[1]["cost_usd"] == pytest.approx(weak_cost)
    assert days[1]["baseline_cost_usd"] == pytest.approx(strong_cost)
    assert days[1]["cost_saved_usd"] == pytest.approx(strong_cost - weak_cost)
    assert days[2]["cost_usd"] == pytest.approx(strong_cost + weak_cost)
    assert days[2]["baseline_cost_usd"] == pytest.approx(2 * strong_cost)


def test_routing_stats_isolates_workspaces(stats_client: TestClient, seeded: None) -> None:
    body = stats_client.get("/admin/routing-stats?days=3", headers=_auth("demo")).json()
    assert body["totals"]["answers"] == 1
    assert body["strong_share"] == 1.0
    assert body["cost_saved_pct"] == 0.0  # all strong: nothing saved
    assert body["p95_latency_ms"] == 5000
    assert [d["total"] for d in body["by_day"]] == [0, 0, 1]

    owner = stats_client.get("/admin/routing-stats?days=3", headers=_auth("owner")).json()
    assert owner["p95_latency_ms"] != 5000
    assert owner["totals"]["tokens_in"] == 3000  # demo's 2000 tokens are not counted


def test_routing_stats_window_includes_older_days(stats_client: TestClient, seeded: None) -> None:
    body = stats_client.get("/admin/routing-stats?days=4", headers=_auth("owner")).json()
    assert body["totals"]["answers"] == 5
    assert body["p95_latency_ms"] == 99999
    assert body["by_day"][0] == {
        "date": "2026-10-27",
        "total": 1,
        "strong": 1,
        "weak": 0,
        "other": 0,
        "tokens_in": 9,
        "tokens_out": 9,
        "cost_usd": pytest.approx(estimate(STRONG, 9, 9)),
        "baseline_cost_usd": pytest.approx(estimate(STRONG, 9, 9)),
        "cost_saved_usd": pytest.approx(0.0),
    }


def test_routing_stats_empty(stats_client: TestClient) -> None:
    r = stats_client.get("/admin/routing-stats", headers=_auth("demo"))
    assert r.status_code == 200
    body = r.json()
    assert body["days"] == 30  # default window
    assert body["strong_share"] == 0.0
    assert body["cost_saved_pct"] == 0.0
    assert body["p95_latency_ms"] == 0
    assert body["totals"] == {
        "answers": 0,
        "strong": 0,
        "weak": 0,
        "other": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "baseline_cost_usd": 0.0,
        "cost_saved_usd": 0.0,
    }
    assert len(body["by_day"]) == 30  # zero-filled, oldest first, ending today (UTC)
    assert body["by_day"][0]["date"] == "2026-10-01"
    assert body["by_day"][-1]["date"] == "2026-10-30"
    assert all(d["total"] == 0 and d["cost_usd"] == 0.0 for d in body["by_day"])


@pytest.mark.parametrize("days", ["0", "91", "-1", "x"])
def test_routing_stats_days_bounds(stats_client: TestClient, days: str) -> None:
    r = stats_client.get(f"/admin/routing-stats?days={days}", headers=_auth("owner"))
    assert r.status_code == 422


def test_routing_stats_max_window(stats_client: TestClient) -> None:
    r = stats_client.get("/admin/routing-stats?days=90", headers=_auth("owner"))
    assert r.status_code == 200
    assert len(r.json()["by_day"]) == 90


def test_routing_stats_requires_auth(stats_client: TestClient) -> None:
    assert stats_client.get("/admin/routing-stats").status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert stats_client.get("/admin/routing-stats", headers=bad).status_code == 401


def test_routing_stats_ignores_user_messages_without_logs(
    stats_client: TestClient, engine: Engine
) -> None:
    with Session(engine) as s:
        chat = ChatSession(workspace="owner", owner_subject="owner")
        s.add(chat)
        s.flush()
        s.add(
            Message(id=uuid.uuid4(), session_id=chat.id, role="user", content="q", created_at=NOW)
        )
        s.commit()
    body = stats_client.get("/admin/routing-stats", headers=_auth("owner")).json()
    assert body["totals"]["answers"] == 0
