from alembic import context
from sqlalchemy import create_engine, text

from app import models  # noqa: F401  (register tables on Base.metadata)
from app.config import get_settings
from app.db import Base

target_metadata = Base.metadata

# Arbitrary constant key for pg_advisory_xact_lock: concurrent `alembic upgrade` runs (the
# container's RUN_MIGRATIONS=1 start and a manual run) queue up instead of racing. The lock
# is released when the migration transaction ends; the second run then finds head applied.
MIGRATION_LOCK_KEY = 0x0D0CA1A6


def run_migrations_online() -> None:
    engine = create_engine(get_settings().sqlalchemy_url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            if connection.dialect.name == "postgresql":
                connection.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
                )
            context.run_migrations()


run_migrations_online()
