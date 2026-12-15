"""what started each run: manual, schedule or webhook

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("runs") as b:
        b.add_column(sa.Column("trigger", sa.String(16), nullable=False, server_default="manual"))
    op.execute("UPDATE runs SET \"trigger\" = 'schedule' WHERE schedule_id IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("runs") as b:
        b.drop_column("trigger")
