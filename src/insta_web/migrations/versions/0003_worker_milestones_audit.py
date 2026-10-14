"""Worker, 7-day milestones, audit log, Meta data-deletion requests.

Additive only: creates five new tables and seeds the single worker-lock row.
Existing tables and rows are untouched. Downgrade drops only these tables.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-14
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "milestones",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("media_id", sa.Integer, sa.ForeignKey("media.id", ondelete="CASCADE"), nullable=False),
        sa.Column("milestone", sa.String(16), nullable=False),
        sa.Column("metric", sa.String(64), nullable=False),
        sa.Column("snapshot_id", sa.Integer, sa.ForeignKey("metric_snapshots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("captured_at", TS, nullable=False),
        sa.Column("age_hours", sa.Float, nullable=False),
        sa.Column("is_late", sa.Boolean, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("media_id", "milestone", "metric", name="uq_milestone_media_metric"),
    )
    op.create_index("ix_milestones_media_id", "milestones", ["media_id"])

    lock = op.create_table(
        "worker_lock",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("holder", sa.String(128), nullable=True),
        sa.Column("acquired_at", TS, nullable=True),
        sa.Column("expires_at", TS, nullable=True),
    )
    op.bulk_insert(lock, [{"name": "scheduler", "holder": None, "acquired_at": None, "expires_at": None}])

    op.create_table(
        "worker_cycles",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("holder", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=True),
        sa.Column("accounts_considered", sa.Integer, nullable=False),
        sa.Column("accounts_processed", sa.Integer, nullable=False),
        sa.Column("accounts_skipped", sa.Integer, nullable=False),
        sa.Column("accounts_failed", sa.Integer, nullable=False),
        sa.Column("outcomes", sa.JSON, nullable=False),
        sa.Column("error_summary", sa.Text, nullable=True),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_label", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("entity_type", sa.String(32), nullable=True),
        sa.Column("entity_id", sa.Integer, nullable=True),
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", ondelete="SET NULL"), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("details", sa.JSON, nullable=False),
    )
    op.create_index("ix_audit_log_created_at", "audit_log", ["created_at"])
    op.create_index("ix_audit_log_client_id", "audit_log", ["client_id"])

    op.create_table(
        "meta_deletion_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("confirmation_code", sa.String(32), nullable=False, unique=True),
        sa.Column("fb_user_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("connections_affected", sa.Integer, nullable=False),
        sa.Column("created_at", TS, nullable=False),
    )


def downgrade():
    op.drop_table("meta_deletion_requests")
    op.drop_index("ix_audit_log_client_id", table_name="audit_log")
    op.drop_index("ix_audit_log_created_at", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_table("worker_cycles")
    op.drop_table("worker_lock")
    op.drop_index("ix_milestones_media_id", table_name="milestones")
    op.drop_table("milestones")
