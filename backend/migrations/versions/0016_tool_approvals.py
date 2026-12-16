"""approvals of agent tool calls

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("approvals") as b:
        b.add_column(sa.Column("kind", sa.String(10), nullable=False, server_default="node"))
        b.add_column(sa.Column("call_id", sa.String(100), nullable=False, server_default=""))
        b.add_column(sa.Column("tool", sa.String(200)))
        b.add_column(sa.Column("tool_state", sa.String(10)))
        b.add_column(sa.Column("tool_result", sa.JSON()))
        b.drop_constraint("uq_approval_node", type_="unique")
        b.create_unique_constraint("uq_approval_node", ["run_id", "node_id", "item", "call_id"])


def downgrade() -> None:
    with op.batch_alter_table("approvals") as b:
        b.drop_constraint("uq_approval_node", type_="unique")
        b.create_unique_constraint("uq_approval_node", ["run_id", "node_id", "item"])
        for c in ("tool_result", "tool_state", "tool", "call_id", "kind"):
            b.drop_column(c)
