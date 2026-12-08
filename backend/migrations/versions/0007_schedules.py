"""schedules (step 4)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "schedules",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("instance_id", sa.Uuid(), sa.ForeignKey("instances.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cron", sa.String(200), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("overlap", sa.String(20), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_schedules_instance_id", "schedules", ["instance_id"])
    with op.batch_alter_table("runs") as b:
        b.add_column(sa.Column("schedule_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("engine_id", sa.String(200), nullable=True))
        b.create_foreign_key("fk_runs_schedule", "schedules", ["schedule_id"], ["id"], ondelete="SET NULL")
        b.create_index("ix_runs_schedule_id", ["schedule_id"])


def downgrade() -> None:
    with op.batch_alter_table("runs") as b:
        b.drop_index("ix_runs_schedule_id")
        b.drop_constraint("fk_runs_schedule", type_="foreignkey")
        b.drop_column("engine_id")
        b.drop_column("schedule_id")
    op.drop_index("ix_schedules_instance_id", "schedules")
    op.drop_table("schedules")
