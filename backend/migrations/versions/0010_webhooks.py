"""webhook trigger on instances

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("instances") as b:
        b.add_column(sa.Column("webhook_hash", sa.String(64), nullable=True))
        b.add_column(sa.Column("webhook_created_at", sa.DateTime(timezone=True), nullable=True))
        b.create_unique_constraint("uq_instance_webhook", ["webhook_hash"])


def downgrade() -> None:
    with op.batch_alter_table("instances") as b:
        b.drop_constraint("uq_instance_webhook", type_="unique")
        b.drop_column("webhook_created_at")
        b.drop_column("webhook_hash")
