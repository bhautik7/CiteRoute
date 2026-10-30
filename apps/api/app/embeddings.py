"""Dense embeddings: Gemini over plain REST (httpx), plus a deterministic fake for tests.

``GeminiEmbedder`` calls ``models/{model}:batchEmbedContents`` with
``taskType=RETRIEVAL_DOCUMENT`` for chunks and ``RETRIEVAL_QUERY`` for queries, in
batches of at most ``batch_size`` (100 is the API's per-request cap). 429, 5xx,
timeouts and transport errors are retried with exponential backoff (``Retry-After``
honoured, capped); when retries run out ``EmbeddingUnavailable`` is raised so the Celery
task retries later. Other 4xx responses raise ``EmbeddingError`` immediately. Vectors are
requested at ``dim`` (``outputDimensionality``), checked against it, and L2-normalised
(Gemini only normalises the full 3072-d output).
"""

import hashlib
import math
import random
import struct
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from functools import lru_cache
from typing import Any

import httpx

from app.config import get_settings

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DOCUMENT_TASK = "RETRIEVAL_DOCUMENT"
QUERY_TASK = "RETRIEVAL_QUERY"
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class EmbeddingError(RuntimeError):
    """Embedding failed (bad request, bad key, unexpected response)."""


class EmbeddingUnavailable(EmbeddingError):
    """Transient failure that persisted through every retry (quota, outage, timeouts)."""


class Embedder(ABC):
    dim: int
    batch_size: int = 100  # texts per embed_documents call made by the indexer

    @abstractmethod
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    @abstractmethod
    def embed_query(self, text: str) -> list[float]: ...


def _normalise(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm else vec


class GeminiEmbedder(Embedder):
    def __init__(
        self,
        api_key: str,
        model: str,
        dim: int,
        *,
        batch_size: int = 100,
        max_retries: int = 5,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        timeout: float = 30.0,
        base_url: str = GEMINI_BASE_URL,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not 1 <= batch_size <= 100:
            raise ValueError("batch_size must be between 1 and 100")
        self.api_key = api_key
        self.model = model.removeprefix("models/")
        self.dim = dim
        self.batch_size = batch_size
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._sleep = sleep

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            out.extend(self._embed_batch(texts[start : start + self.batch_size], DOCUMENT_TASK))
        return out

    def embed_query(self, text: str) -> list[float]:
        return self._embed_batch([text], QUERY_TASK)[0]

    def _embed_batch(self, texts: list[str], task_type: str) -> list[list[float]]:
        if not self.api_key:
            raise EmbeddingError("GEMINI_API_KEY is not set; cannot compute embeddings")
        body = {
            "requests": [
                {
                    "model": f"models/{self.model}",
                    "content": {"parts": [{"text": t}]},
                    "taskType": task_type,
                    "outputDimensionality": self.dim,
                }
                for t in texts
            ]
        }
        data = self._post(f"{self.base_url}/models/{self.model}:batchEmbedContents", body)
        try:
            vectors = [[float(x) for x in e["values"]] for e in data["embeddings"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise EmbeddingError(f"unexpected Gemini embedding response: {exc!r}") from exc
        if len(vectors) != len(texts):
            raise EmbeddingError(f"Gemini returned {len(vectors)} embeddings for {len(texts)}")
        for v in vectors:
            if len(v) != self.dim:
                raise EmbeddingError(
                    f"embedding dimension mismatch: got {len(v)}, EMBEDDING_DIM is {self.dim}"
                )
        return [_normalise(v) for v in vectors]

    def _delay(self, attempt: int, response: httpx.Response | None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After", "")
            try:
                return max(0.0, min(float(retry_after), self.max_delay))
            except ValueError:
                pass
        exp: float = self.base_delay * 2**attempt
        return float(min(exp, self.max_delay) * random.uniform(0.5, 1.0))

    def _post(self, url: str, body: dict[str, Any]) -> Any:
        last = ""
        for attempt in range(self.max_retries + 1):
            response: httpx.Response | None = None
            try:
                response = self._client.post(
                    url, json=body, headers={"x-goog-api-key": self.api_key}
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code < 400:
                    return response.json()
                last = f"HTTP {response.status_code}: {_error_message(response)}"
                if response.status_code not in RETRYABLE_STATUS:
                    raise EmbeddingError(f"Gemini embedding request failed ({last})")
            if attempt < self.max_retries:
                self._sleep(self._delay(attempt, response))
        raise EmbeddingUnavailable(
            f"Gemini embeddings unavailable after {self.max_retries + 1} attempts ({last})"
        )


def _error_message(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["message"])[:300]
    except Exception:
        return response.text[:300]


class FakeEmbedder(Embedder):
    """Deterministic, offline vectors derived from a SHA-256 of the text (tests only).

    Equal texts map to equal unit vectors; documents and queries share the space, so a
    query identical to a chunk's text is its nearest neighbour.
    """

    def __init__(self, dim: int = 32, batch_size: int = 100) -> None:
        self.dim = dim
        self.batch_size = batch_size

    def _vector(self, text: str) -> list[float]:
        raw = b""
        counter = 0
        while len(raw) < self.dim * 4:
            raw += hashlib.sha256(f"{counter}:{text}".encode()).digest()
            counter += 1
        ints = struct.unpack(f"<{self.dim}I", raw[: self.dim * 4])
        return _normalise([i / 2**32 - 0.5 for i in ints])

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


@lru_cache(maxsize=1)
def get_embedder() -> Embedder:
    s = get_settings()
    return GeminiEmbedder(
        api_key=s.gemini_api_key,
        model=s.embedding_model,
        dim=s.embedding_dim,
        batch_size=s.embedding_batch_size,
        max_retries=s.embedding_max_retries,
        timeout=s.embedding_timeout_seconds,
    )
