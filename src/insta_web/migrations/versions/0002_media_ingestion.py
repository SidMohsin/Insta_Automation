"""Media ingestion: sync_runs, media, metric_snapshots, run_errors.

Additive only: creates four new tables; existing tables and rows are untouched.
Downgrade drops only these four tables (and therefore their ingested data).

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-13
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "sync_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("initiated_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trigger", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=True),
        sa.Column("max_media", sa.Integer, nullable=False),
        sa.Column("pagination_complete", sa.Boolean, nullable=False),
        sa.Column("limit_reached", sa.Boolean, nullable=False),
        sa.Column("media_discovered", sa.Integer, nullable=False),
        sa.Column("media_created", sa.Integer, nullable=False),
        sa.Column("media_updated", sa.Integer, nullable=False),
        sa.Column("media_processed", sa.Integer, nullable=False),
        sa.Column("media_failed", sa.Integer, nullable=False),
        sa.Column("snapshots_ok", sa.Integer, nullable=False),
        sa.Column("snapshots_missing", sa.Integer, nullable=False),
        sa.Column("snapshots_unsupported", sa.Integer, nullable=False),
        sa.Column("snapshots_error", sa.Integer, nullable=False),
        sa.Column("error_summary", sa.Text, nullable=True),
    )
    op.create_index("ix_sync_runs_account_id", "sync_runs", ["account_id"])

    op.create_table(
        "media",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ig_media_id", sa.String(64), nullable=False),
        sa.Column("shortcode", sa.String(64), nullable=True),
        sa.Column("media_type", sa.String(32), nullable=True),
        sa.Column("media_product_type", sa.String(32), nullable=True),
        sa.Column("permalink", sa.Text, nullable=True),
        sa.Column("caption", sa.Text, nullable=True),
        sa.Column("published_at", TS, nullable=True),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("is_available", sa.Boolean, nullable=False),
        sa.UniqueConstraint("account_id", "ig_media_id", name="uq_media_account_media"),
    )
    op.create_index("ix_media_account_id", "media", ["account_id"])
    op.create_index("ix_media_shortcode", "media", ["shortcode"])

    op.create_table(
        "metric_snapshots",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("media_id", sa.Integer, sa.ForeignKey("media.id", ondelete="CASCADE"), nullable=True),
        sa.Column("metric", sa.String(64), nullable=False),
        sa.Column("value", sa.Float, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text, nullable=True),
        sa.Column("period", sa.String(32), nullable=True),
        sa.Column("window_kind", sa.String(16), nullable=False),
        sa.Column("captured_at", TS, nullable=False),
        sa.Column("age_hours", sa.Float, nullable=True),
        sa.UniqueConstraint("run_id", "subject_type", "media_id", "metric",
                            name="uq_snapshot_run_subject_metric"),
    )
    op.create_index("ix_metric_snapshots_account_id", "metric_snapshots", ["account_id"])
    op.create_index("ix_snapshots_media_metric_time", "metric_snapshots",
                    ["media_id", "metric", "captured_at"])

    op.create_table(
        "run_errors",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("media_id", sa.Integer, sa.ForeignKey("media.id", ondelete="SET NULL"), nullable=True),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("code", sa.Integer, nullable=True),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_run_errors_run_id", "run_errors", ["run_id"])


def downgrade():
    op.drop_index("ix_run_errors_run_id", table_name="run_errors")
    op.drop_table("run_errors")
    op.drop_index("ix_snapshots_media_metric_time", table_name="metric_snapshots")
    op.drop_index("ix_metric_snapshots_account_id", table_name="metric_snapshots")
    op.drop_table("metric_snapshots")
    op.drop_index("ix_media_shortcode", table_name="media")
    op.drop_index("ix_media_account_id", table_name="media")
    op.drop_table("media")
    op.drop_index("ix_sync_runs_account_id", table_name="sync_runs")
    op.drop_table("sync_runs")
