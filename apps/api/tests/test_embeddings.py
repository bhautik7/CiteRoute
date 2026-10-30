import json
import math

import httpx
import pytest

from app import sparse
from app.embeddings import (
    DOCUMENT_TASK,
    QUERY_TASK,
    EmbeddingError,
    EmbeddingUnavailable,
    FakeEmbedder,
    GeminiEmbedder,
)

DIM = 8


def _vector(seed: int) -> list[float]:
    return [float(seed + i) for i in range(DIM)]


def _gemini(handler: httpx.MockTransport, **kwargs: object) -> tuple[GeminiEmbedder, list[float]]:
    slept: list[float] = []
    embedder = GeminiEmbedder(
        api_key="test-key",
        model="gemini-embedding-001",
        dim=DIM,
        client=httpx.Client(transport=handler),
        sleep=slept.append,
        **kwargs,  # type: ignore[arg-type]
    )
    return embedder, slept


def _ok(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        200, json={"embeddings": [{"values": _vector(i)} for i, _ in enumerate(body["requests"])]}
    )


def test_embedder_batches_and_retries_on_429() -> None:
    batch_sizes: list[int] = []
    task_types: set[str] = set()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": {"message": "quota"}})
        if calls["n"] == 3:
            return httpx.Response(503, text="unavailable")
        assert request.headers["x-goog-api-key"] == "test-key"
        assert request.url.path.endswith("/models/gemini-embedding-001:batchEmbedContents")
        body = json.loads(request.content)
        batch_sizes.append(len(body["requests"]))
        for item in body["requests"]:
            task_types.add(item["taskType"])
            assert item["outputDimensionality"] == DIM
            assert item["model"] == "models/gemini-embedding-001"
        return _ok(request)

    embedder, slept = _gemini(httpx.MockTransport(handler), batch_size=2)
    vectors = embedder.embed_documents(["a", "b", "c", "d", "e"])

    assert batch_sizes == [2, 2, 1]
    assert len(vectors) == 5
    assert all(len(v) == DIM for v in vectors)
    assert task_types == {DOCUMENT_TASK}
    assert len(slept) == 2  # one backoff for the 429, one for the 503
    assert slept[0] > 0
    # vectors come back L2-normalised (truncated Gemini output is not)
    assert math.isclose(sum(x * x for x in vectors[0]), 1.0, rel_tol=1e-6)


def test_embedder_honours_retry_after_and_raises_when_exhausted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"}, json={})

    embedder, slept = _gemini(httpx.MockTransport(handler), max_retries=3)
    with pytest.raises(EmbeddingUnavailable, match="429"):
        embedder.embed_documents(["a"])
    assert slept == [7.0, 7.0, 7.0]


def test_embedder_retries_on_timeout() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return _ok(request)

    embedder, slept = _gemini(httpx.MockTransport(handler))
    assert len(embedder.embed_documents(["a"])) == 1
    assert len(slept) == 1


def test_embedder_does_not_retry_client_errors() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "API key not valid"}})

    embedder, slept = _gemini(httpx.MockTransport(handler))
    with pytest.raises(EmbeddingError, match="API key not valid"):
        embedder.embed_documents(["a"])
    assert calls["n"] == 1
    assert slept == []


def test_embedder_rejects_wrong_dimension() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [{"values": [1.0, 2.0]}]})

    embedder, _ = _gemini(httpx.MockTransport(handler))
    with pytest.raises(EmbeddingError, match="dimension"):
        embedder.embed_documents(["a"])


def test_embed_query_uses_query_task_type() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.extend(item["taskType"] for item in json.loads(request.content)["requests"])
        return _ok(request)

    embedder, _ = _gemini(httpx.MockTransport(handler))
    assert len(embedder.embed_query("what is the leave policy?")) == DIM
    assert seen == [QUERY_TASK]


def test_embedder_without_api_key_fails_clearly() -> None:
    embedder = GeminiEmbedder(api_key="", model="m", dim=DIM)
    with pytest.raises(EmbeddingError, match="GEMINI_API_KEY"):
        embedder.embed_documents(["a"])


def test_embed_documents_empty_list_makes_no_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    embedder, _ = _gemini(httpx.MockTransport(handler))
    assert embedder.embed_documents([]) == []


def test_fake_embedder_is_deterministic_with_fixed_dimension() -> None:
    fake = FakeEmbedder(dim=16)
    a1, b = fake.embed_documents(["alpha", "beta"])
    assert len(a1) == 16
    assert fake.embed_query("alpha") == a1
    assert a1 != b
    assert FakeEmbedder(dim=16).embed_documents(["alpha"]) == [a1]


def test_sparse_encode_is_stable_and_weights_term_frequency() -> None:
    vec = sparse.encode("Leave policy: annual leave, LEAVE carry-over.")
    again = sparse.encode("leave policy annual leave leave carry over")
    assert vec == again  # case/punctuation-insensitive and process-independent
    assert len(vec.indices) == len(set(vec.indices))
    weights = dict(zip(vec.indices, vec.values, strict=True))
    leave = sparse.token_id("leave")
    policy = sparse.token_id("policy")
    assert weights[leave] > weights[policy] > 0
    assert all(0 <= i < 2**32 for i in vec.indices)
    # pinned value: the hash must never depend on PYTHONHASHSEED
    assert sparse.token_id("leave") == sparse.token_id("leave") == _pinned_leave_id()


def _pinned_leave_id() -> int:
    import zlib

    return zlib.crc32(b"leave")


def test_sparse_encode_empty_text() -> None:
    vec = sparse.encode("  ... !!! ")
    assert vec.indices == [] and vec.values == []


def test_negative_retry_after_is_clamped_to_zero() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "-5"}, json={})
        return _ok(request)

    embedder, slept = _gemini(httpx.MockTransport(handler))
    embedder.embed_documents(["a"])
    assert slept == [0.0]
