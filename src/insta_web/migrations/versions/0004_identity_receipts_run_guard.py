"""Google identity binding, Meta callback receipts, one running run per account.

Additive only:
- user_identities (provider + stable subject, e.g. Google OIDC `sub`)
- meta_callback_receipts (hash of processed signed_requests: replay/idempotency)
- partial unique index on sync_runs(account_id) WHERE status = 'running'
  (upgrade first closes any duplicate 'running' rows per account so the index can be built;
  there are none in a healthy database)
Downgrade drops exactly these objects.

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-14
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "user_identities",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("email_at_link", sa.String(320), nullable=False),
        sa.Column("linked_at", TS, nullable=False),
        sa.Column("last_login_at", TS, nullable=True),
        sa.UniqueConstraint("provider", "subject", name="uq_identity_provider_subject"),
        sa.UniqueConstraint("provider", "user_id", name="uq_identity_provider_user"),
    )
    op.create_index("ix_user_identities_user_id", "user_identities", ["user_id"])

    op.create_table(
        "meta_callback_receipts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("fb_user_hash", sa.String(64), nullable=False),
        sa.Column("issued_at", sa.Integer, nullable=True),
        sa.Column("confirmation_code", sa.String(32), nullable=True),
        sa.Column("received_at", TS, nullable=False),
    )

    # Keep only the newest 'running' run per account before adding the guard index.
    op.execute("""
        UPDATE sync_runs SET status = 'failed', error_summary = 'Closed by migration 0004 (duplicate running run).'
        WHERE status = 'running' AND id NOT IN (
            SELECT MAX(id) FROM sync_runs WHERE status = 'running' GROUP BY account_id)
    """)
    op.create_index("uq_sync_runs_one_running_per_account", "sync_runs", ["account_id"], unique=True,
                    sqlite_where=sa.text("status = 'running'"),
                    postgresql_where=sa.text("status = 'running'"))


def downgrade():
    op.drop_index("uq_sync_runs_one_running_per_account", table_name="sync_runs")
    op.drop_table("meta_callback_receipts")
    op.drop_index("ix_user_identities_user_id", table_name="user_identities")
    op.drop_table("user_identities")
