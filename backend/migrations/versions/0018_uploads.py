"""who uploaded each file (runs and files private to their owner)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-16
"""
import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "uploads",
        sa.Column("key", sa.String(500), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("filename", sa.String(200)),
        sa.Column("size", sa.Integer()),
        sa.Column("content_type", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_uploads_owner_id", "uploads", ["owner_id"])
    _backfill()


def _keys(value, out: list) -> list:
    """The upload keys referenced in a run's parameters."""
    if isinstance(value, dict):
        uri = value.get("$artifact")
        if isinstance(uri, str) and "/uploads/" in uri:
            out.append(uri[uri.index("/uploads/") + 1:])
        for v in value.values():
            _keys(v, out)
    elif isinstance(value, list):
        for v in value:
            _keys(v, out)
    return out


def _backfill() -> None:
    """Earlier uploads: owned by who started the first run that was given them (most likely who
    uploaded them). The others stay without an owner: admins only."""
    import json
    from datetime import datetime, timezone

    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT created_by_id, params FROM runs WHERE created_by_id IS NOT NULL "
                                "ORDER BY created_at")).all()
    owners: dict[str, object] = {}
    for owner, params in rows:
        if isinstance(params, str):
            params = json.loads(params)
        for key in _keys(params or {}, []):
            owners.setdefault(key, owner)
    now = datetime.now(timezone.utc)
    table = sa.table("uploads", sa.column("key", sa.String), sa.column("owner_id", sa.Uuid),
                     sa.column("filename", sa.String), sa.column("created_at", sa.DateTime(timezone=True)))
    if owners:
        op.bulk_insert(table, [{"key": k[:500], "owner_id": o, "filename": k.rsplit("/", 1)[-1][:200], "created_at": now}
                               for k, o in owners.items()])


def downgrade() -> None:
    op.drop_table("uploads")
