from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_SECRETS = {"", "changeme", "change-me", "secret", "your-secret-here"}
MIN_METRICS_TOKEN_CHARS = 16


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    database_url: str = "postgresql://docairag:docairag@localhost:5432/docairag"
    owner_password: str = ""
    jwt_secret: str = ""
    token_ttl_minutes: int = 60 * 24

    # Browser origins allowed by CORS (comma-separated; "*" is never accepted)
    cors_origins: str = "http://localhost:3000"

    # Celery / Redis (Upstash in production: rediss:// URLs are supported)
    redis_url: str = "redis://localhost:6379/0"
    celery_always_eager: bool = False
    # Idle worker issues one BRPOP per interval (Upstash bills per command): see celery_app
    celery_broker_polling_interval_seconds: float = 30.0
    celery_visibility_timeout_seconds: int = 3600  # > longest ingestion task (acks_late)

    # API-side Redis client (rate limiter, query-embedding cache): short timeouts and a
    # circuit breaker so a Redis outage never blocks requests or adds per-request latency.
    redis_socket_timeout_seconds: float = 1.0
    redis_connect_timeout_seconds: float = 2.0  # TLS handshake to Upstash included
    redis_breaker_cooldown_seconds: float = 30.0

    # Rate limits (fixed window; requests per window; 0 disables a limit). Login and demo
    # are keyed by client IP, chat by the authenticated principal's subject.
    rate_limit_login_requests: int = 10
    rate_limit_login_window_seconds: int = 300
    rate_limit_demo_requests: int = 20
    rate_limit_demo_window_seconds: int = 3600
    rate_limit_chat_requests: int = 10
    rate_limit_chat_window_seconds: int = 60
    # Reverse proxies in front of the API whose X-Forwarded-For entries are trusted. 0
    # ignores the header (it is client-controlled and trivially spoofed without a proxy).
    trusted_proxy_hops: int = 0

    # Query-embedding cache in Redis (0 disables)
    query_embedding_cache_ttl_seconds: int = 7 * 24 * 3600

    # GET /healthz/deep: per-dependency timeout and how long a report is reused
    deep_health_timeout_seconds: float = 2.0
    deep_health_cache_seconds: float = 15.0

    # Raw object storage: "local" (directory) or "r2" (S3-compatible via boto3)
    storage_backend: str = "local"
    local_storage_dir: str = "./data/objects"
    r2_endpoint: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket: str = ""

    # Ingestion limits
    max_upload_bytes: int = 25_000_000
    max_fetch_bytes: int = 10_000_000

    # Vector store (local default: the compose Qdrant)
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "chunks"
    qdrant_timeout_seconds: int = 30

    # Embeddings (Gemini REST). The collection is created with embedding_dim.
    gemini_api_key: str = ""
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = 768
    embedding_batch_size: int = 100  # Gemini batchEmbedContents max per request
    embedding_max_retries: int = 5
    embedding_timeout_seconds: float = 30.0

    # Retrieval: hybrid candidates -> rerank -> top_k
    retrieval_candidates: int = 30
    retrieval_top_k: int = 6

    # Reranking: Cohere REST primary; local fastembed cross-encoder, then lexical, as fallbacks
    cohere_api_key: str = ""
    cohere_rerank_model: str = "rerank-v3.5"
    cohere_rerank_url: str = "https://api.cohere.com/v2/rerank"
    rerank_timeout_seconds: float = 10.0
    local_rerank_model: str = "Xenova/ms-marco-MiniLM-L-6-v2"

    # Routing (app.routing): score = P(strong model wins); >= threshold -> strong tier.
    # "heuristic" (default, no deps) or "routellm" (optional lm-sys package; MF router).
    router_backend: str = "heuristic"
    router_threshold: float = 0.5  # applies to the configured backend
    router_heuristic_threshold: float = 0.3  # the heuristic's own (and routellm failover)
    routellm_router: str = "mf"
    routellm_checkpoint: str = "routellm/mf_gpt4_augmented"

    # LLM generation (app.llm): plain httpx against Gemini and Groq REST APIs.
    # strong: gemini_strong -> groq_strong -> weak chain; weak: groq_weak -> gemini_weak
    groq_api_key: str = ""
    gemini_strong_model: str = "gemini-2.5-flash"
    gemini_weak_model: str = "gemini-2.5-flash-lite"
    groq_strong_model: str = "llama-3.3-70b-versatile"
    groq_weak_model: str = "llama-3.1-8b-instant"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    llm_connect_timeout_seconds: float = 5.0
    llm_first_token_timeout_seconds: float = 20.0  # includes connect + time-to-first-token
    llm_stream_idle_timeout_seconds: float = 30.0  # max gap between tokens once streaming
    llm_total_timeout_seconds: float = 45.0  # whole chain, until the first token
    llm_max_output_tokens: int = 1024
    llm_max_retries: int = 1  # per target, on 429/5xx/timeouts (then fall back)
    llm_backoff_base_seconds: float = 0.5
    llm_max_retry_after_seconds: float = 5.0
    llm_breaker_failure_threshold: int = 2
    llm_breaker_cooldown_seconds: float = 30.0
    llm_breaker_auth_cooldown_seconds: float = 600.0  # after 401/403
    chaos_llm_fail_rate: float = 0.0  # fault injection (Task 17); 0.0 disables

    # Prometheus /metrics (app.metrics). With a token, "Authorization: Bearer <token>" is
    # required; without one only loopback clients in a dev/test APP_ENV may scrape.
    metrics_enabled: bool = True
    metrics_token: str = ""
    metrics_queue_depth_cache_seconds: float = 30.0  # one Redis LLEN per window at most

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip() and o.strip() != "*"]

    @property
    def sqlalchemy_url(self) -> str:
        """DATABASE_URL normalised to the psycopg (v3) driver for SQLAlchemy."""
        url = self.database_url
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+psycopg://", 1)
        return url

    def validate_secrets(self) -> None:
        """Fail clearly when secrets are unset/placeholder outside the test env."""
        if self.app_env == "test":
            return
        if self.jwt_secret.strip().lower() in PLACEHOLDER_SECRETS:
            raise RuntimeError("JWT_SECRET is unset or a placeholder; set a strong secret")
        if self.owner_password.strip().lower() in PLACEHOLDER_SECRETS:
            raise RuntimeError("OWNER_PASSWORD is unset or a placeholder; set a real password")
        token = self.metrics_token.strip()
        if token and (len(token) < MIN_METRICS_TOKEN_CHARS or token.lower() in PLACEHOLDER_SECRETS):
            raise RuntimeError(
                f"METRICS_TOKEN is too short; use at least {MIN_METRICS_TOKEN_CHARS} random chars"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
