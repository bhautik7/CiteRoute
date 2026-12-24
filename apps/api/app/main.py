from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import metrics, telemetry
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from app.routers import admin, auth, chat, documents, health

SERVICE_NAME = "docairag-api"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    get_settings().validate_secrets()
    yield


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    if settings.app_env != "test":  # tests keep pytest's own log capture and format
        configure_logging(SERVICE_NAME)
    telemetry.setup_telemetry(SERVICE_NAME)  # no-op without an OTLP endpoint
    application = FastAPI(title="CiteRoute API", lifespan=lifespan)
    # Explicit origins only (no wildcard). Auth is a bearer header, not cookies.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["X-Session-Id"],
    )
    # outermost user middleware: times every response, CORS preflights included
    application.add_middleware(metrics.MetricsMiddleware)
    application.include_router(health.router)
    application.include_router(metrics.router)
    application.include_router(auth.router)
    application.include_router(documents.router)
    application.include_router(chat.router)
    application.include_router(admin.router)
    telemetry.instrument_app(application)
    return application


app = create_app()
