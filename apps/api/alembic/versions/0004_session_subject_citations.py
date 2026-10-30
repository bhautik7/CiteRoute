"""chat_sessions.owner_subject (per-visitor demo sessions); messages.citations (JSON text)

Revision ID: 0004
Revises: 0003

Existing sessions get owner_subject "owner" via the server default (pre-subject demo
sessions therefore belong to nobody who can reach them: demo principals never have
subject "owner" and the owner cannot read the demo workspace).
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_sessions",
        sa.Column("owner_subject", sa.String(64), nullable=False, server_default="owner"),
    )
    op.create_index("ix_chat_sessions_owner_subject", "chat_sessions", ["owner_subject"])
    op.add_column("messages", sa.Column("citations", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("messages") as batch:
        batch.drop_column("citations")
    op.drop_index("ix_chat_sessions_owner_subject", table_name="chat_sessions")
    with op.batch_alter_table("chat_sessions") as batch:
        batch.drop_column("owner_subject")
