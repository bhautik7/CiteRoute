"""documents: unique (workspace, content_hash) for idempotent ingestion; storage_key

Revision ID: 0002
Revises: 0001

A unique index (not ALTER TABLE ADD CONSTRAINT) so it works on SQLite and Postgres.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("storage_key", sa.String(256), nullable=True))
    op.create_index(
        "uq_documents_workspace_content_hash",
        "documents",
        ["workspace", "content_hash"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_documents_workspace_content_hash", table_name="documents")
    with op.batch_alter_table("documents") as batch:
        batch.drop_column("storage_key")
