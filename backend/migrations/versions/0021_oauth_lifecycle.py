"""One-time consent requests, blocked metadata clients and code reuse detection."""
import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Earlier previews also shipped as 0020, before these two fields changed.
    schema = sa.inspect(op.get_bind())
    if not any(c["name"] == "connected_at" for c in schema.get_columns("oauth_clients")):
        op.add_column("oauth_clients", sa.Column("connected_at", sa.DateTime(timezone=True)))
        op.execute("UPDATE oauth_clients SET connected_at = (SELECT min(created_at) FROM oauth_grants "
                   "WHERE oauth_grants.client_id = oauth_clients.id)")
    if any(c["name"] == "redirect_uri" and not c["nullable"] for c in schema.get_columns("oauth_codes")):
        with op.batch_alter_table("oauth_codes") as batch:
            batch.alter_column("redirect_uri", existing_type=sa.Text(), nullable=True)

    op.add_column("oauth_clients", sa.Column("blocked", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("oauth_grants", sa.Column("code_hash", sa.String(64)))
    op.create_index("ix_oauth_grants_code_hash", "oauth_grants", ["code_hash"], unique=True)
    op.create_table(
        "oauth_requests",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("client_id", sa.String(500), sa.ForeignKey("oauth_clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_oauth_requests_client_id", "oauth_requests", ["client_id"])


def downgrade() -> None:
    op.drop_table("oauth_requests")
    op.drop_index("ix_oauth_grants_code_hash", table_name="oauth_grants")
    op.drop_column("oauth_grants", "code_hash")
    op.drop_column("oauth_clients", "blocked")
