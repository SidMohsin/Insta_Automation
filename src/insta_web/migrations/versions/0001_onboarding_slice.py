"""Onboarding slice: users, clients, brands, memberships, OAuth state, Meta connections,
discovered and connected Instagram accounts, test results.

Revision ID: 0001
Revises:
Create Date: 2026-10-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "users",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("email", sa.String(320), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_table(
        "clients",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False, unique=True),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_table(
        "brands",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.UniqueConstraint("client_id", "name", name="uq_brand_client_name"),
    )
    op.create_table(
        "client_memberships",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
        sa.UniqueConstraint("user_id", "client_id", name="uq_membership"),
    )
    op.create_table(
        "oauth_states",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("state_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS, nullable=True),
    )
    op.create_table(
        "meta_connections",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("owner_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("fb_user_id", sa.String(64), nullable=False),
        sa.Column("fb_user_name", sa.String(200), nullable=False),
        sa.Column("token_ciphertext", sa.LargeBinary, nullable=False),
        sa.Column("token_expires_at", TS, nullable=True),
        sa.Column("granted_permissions", sa.JSON, nullable=False),
        sa.Column("missing_permissions", sa.JSON, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("owner_user_id", "fb_user_id", name="uq_connection_owner_fb"),
    )
    op.create_table(
        "discovered_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("connection_id", sa.Integer, sa.ForeignKey("meta_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ig_user_id", sa.String(64), nullable=False),
        sa.Column("ig_username", sa.String(200), nullable=False),
        sa.Column("page_id", sa.String(64), nullable=False),
        sa.Column("page_name", sa.String(200), nullable=False),
        sa.Column("discovered_at", TS, nullable=False),
        sa.UniqueConstraint("connection_id", "ig_user_id", name="uq_discovered"),
    )
    op.create_table(
        "instagram_accounts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("ig_user_id", sa.String(64), nullable=False, unique=True),
        sa.Column("ig_username", sa.String(200), nullable=False),
        sa.Column("page_id", sa.String(64), nullable=False),
        sa.Column("connection_id", sa.Integer, sa.ForeignKey("meta_connections.id"), nullable=False),
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id"), nullable=False),
        sa.Column("brand_id", sa.Integer, sa.ForeignKey("brands.id"), nullable=False),
        sa.Column("assigned_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("connected_at", TS, nullable=False),
    )
    op.create_table(
        "account_test_results",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fetched_at", TS, nullable=False),
        sa.Column("ok", sa.Boolean, nullable=False),
        sa.Column("error_kind", sa.String(32), nullable=True),
        sa.Column("message", sa.Text, nullable=True),
        sa.Column("payload", sa.JSON, nullable=False),
    )


def downgrade():
    for t in ("account_test_results", "instagram_accounts", "discovered_accounts", "meta_connections",
              "oauth_states", "client_memberships", "brands", "clients", "users"):
        op.drop_table(t)
