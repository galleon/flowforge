"""loop items in node runs (step 3d)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("node_runs") as b:
        b.add_column(sa.Column("item", sa.Integer(), nullable=False, server_default="-1"))
        b.add_column(sa.Column("item_count", sa.Integer(), nullable=True))
        b.drop_constraint("uq_node_run", type_="unique")
        b.create_unique_constraint("uq_node_run_item", ["run_id", "node_id", "item"])


def downgrade() -> None:
    op.execute("DELETE FROM node_runs WHERE item >= 0")
    with op.batch_alter_table("node_runs") as b:
        b.drop_constraint("uq_node_run_item", type_="unique")
        b.create_unique_constraint("uq_node_run", ["run_id", "node_id"])
        b.drop_column("item_count")
        b.drop_column("item")
