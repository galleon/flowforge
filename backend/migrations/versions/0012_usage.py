"""token usage and cost: per node run, per run; prices of declared models

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("node_runs") as b:
        b.add_column(sa.Column("usage", sa.JSON(), nullable=True))
    with op.batch_alter_table("runs") as b:
        b.add_column(sa.Column("usage", sa.JSON(), nullable=True))
    with op.batch_alter_table("ai_models") as b:
        b.add_column(sa.Column("prices", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("ai_models") as b:
        b.drop_column("prices")
    with op.batch_alter_table("runs") as b:
        b.drop_column("usage")
    with op.batch_alter_table("node_runs") as b:
        b.drop_column("usage")
