"""workflow instances (step 3b)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instances",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workflow_id", sa.Uuid(), sa.ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("secrets_enc", sa.JSON(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workflow_id", "name", name="uq_instance_name"),
    )
    op.create_index("ix_instances_workflow_id", "instances", ["workflow_id"])
    with op.batch_alter_table("runs") as b:
        b.add_column(sa.Column("instance_id", sa.Uuid(), nullable=True))
        b.add_column(sa.Column("config", sa.JSON(), nullable=False, server_default="{}"))
        b.create_foreign_key("fk_runs_instance", "instances", ["instance_id"], ["id"], ondelete="SET NULL")
        b.create_index("ix_runs_instance_id", ["instance_id"])


def downgrade() -> None:
    with op.batch_alter_table("runs") as b:
        b.drop_index("ix_runs_instance_id")
        b.drop_constraint("fk_runs_instance", type_="foreignkey")
        b.drop_column("config")
        b.drop_column("instance_id")
    op.drop_index("ix_instances_workflow_id", "instances")
    op.drop_table("instances")
