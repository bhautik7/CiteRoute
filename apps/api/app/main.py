from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import Settings, get_settings
from app.routers import auth, chat, documents, health


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    get_settings().validate_secrets()
    yield


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    application = FastAPI(title="DocAIRAG API", lifespan=lifespan)
    # Explicit origins only (no wildcard). Auth is a bearer header, not cookies.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["X-Session-Id"],
    )
    application.include_router(health.router)
    application.include_router(auth.router)
    application.include_router(documents.router)
    application.include_router(chat.router)
    return application


app = create_app()
