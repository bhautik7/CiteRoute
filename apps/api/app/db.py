from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


@lru_cache
def get_engine() -> Engine:
    return create_engine(get_settings().sqlalchemy_url, pool_pre_ping=True)


def new_session() -> Session:
    """A standalone session (worker/tasks); resolves the engine at call time."""
    return sessionmaker(bind=get_engine(), expire_on_commit=False)()


def get_db() -> Generator[Session]:
    with new_session() as session:
        yield session
