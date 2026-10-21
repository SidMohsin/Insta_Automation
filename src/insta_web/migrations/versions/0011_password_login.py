"""Email + password sign-in: password hash, forced change for temporary passwords, lockout.

Additive only. Existing users get no password (Google sign-in keeps working exactly as before).

Revision ID: 0011
Revises: 0010
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)
COLUMNS = [
    sa.Column("password_hash", sa.String(255), nullable=True),
    sa.Column("password_set_at", TS, nullable=True),
    sa.Column("must_change_password", sa.Boolean, nullable=False, server_default=sa.text("0")),
    sa.Column("password_expires_at", TS, nullable=True),
    sa.Column("failed_logins", sa.Integer, nullable=False, server_default="0"),
    sa.Column("locked_until", TS, nullable=True),
]


def upgrade() -> None:
    for col in COLUMNS:
        op.add_column("users", col)


def downgrade() -> None:
    for col in reversed(COLUMNS):
        op.drop_column("users", col.name)
