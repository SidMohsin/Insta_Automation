"""Client timezone for reporting periods (Phase 9).

Additive: one NOT NULL column with server default 'Asia/Kolkata', so existing clients get
the default. Downgrade removes the column.

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    # Plain ADD COLUMN (no table copy): NOT NULL is allowed because of the server default.
    op.add_column("clients", sa.Column("timezone", sa.String(64), nullable=False, server_default="Asia/Kolkata"))


def downgrade():
    # SQLite: native DROP COLUMN (3.35+). A batch table-copy would have to drop and recreate
    # `clients`, which foreign-key enforcement refuses while other tables reference it.
    if op.get_bind().dialect.name == "sqlite":
        op.execute("ALTER TABLE clients DROP COLUMN timezone")
    else:
        op.drop_column("clients", "timezone")
