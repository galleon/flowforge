"""files sent in a chat: message attachments, and the conversation an upload belongs to

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-17
"""
import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_messages", sa.Column("attachments", sa.JSON()))
    with op.batch_alter_table("uploads") as t:
        t.add_column(sa.Column("conversation_id", sa.Uuid()))
        t.create_foreign_key("fk_uploads_conversation_id", "conversations", ["conversation_id"], ["id"], ondelete="SET NULL")
        t.create_index("ix_uploads_conversation_id", ["conversation_id"])


def downgrade() -> None:
    with op.batch_alter_table("uploads") as t:
        t.drop_index("ix_uploads_conversation_id")
        t.drop_constraint("fk_uploads_conversation_id", type_="foreignkey")
        t.drop_column("conversation_id")
    op.drop_column("chat_messages", "attachments")
