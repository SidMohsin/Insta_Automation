"""Connection provider for Instagram Login.

Additive: meta_connections.provider, NOT NULL with server default 'facebook', so every
existing connection keeps working unchanged as a Facebook Login connection.

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("meta_connections",
                  sa.Column("provider", sa.String(16), nullable=False, server_default="facebook"))


def downgrade():
    # Same approach as 0008: native DROP COLUMN on SQLite (no table copy under FK enforcement).
    if op.get_bind().dialect.name == "sqlite":
        op.execute("ALTER TABLE meta_connections DROP COLUMN provider")
    else:
        op.drop_column("meta_connections", "provider")
