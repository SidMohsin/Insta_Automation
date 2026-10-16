"""General automatic sheet sync: per-sheet settings, sync runs/items, discovery cooldown.

Additive only. New NOT NULL columns have server defaults (sync off, 6 h, dry run, lifetime
'refresh', 7-day auto-write off), so existing sheets keep behaving exactly as before.

Revision ID: 0010
Revises: 0009
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)
SOURCE_COLUMNS = [
    sa.Column("sync_enabled", sa.Boolean, nullable=False, server_default=sa.text("0")),
    sa.Column("sync_interval_minutes", sa.Integer, nullable=False, server_default="360"),
    sa.Column("sync_mode", sa.String(16), nullable=False, server_default="dry_run"),
    sa.Column("lifetime_policy", sa.String(16), nullable=False, server_default="refresh"),
    sa.Column("auto_write_7d", sa.Boolean, nullable=False, server_default=sa.text("0")),
    sa.Column("write_approved_at", TS, nullable=True),
    sa.Column("write_approved_by_user_id", sa.Integer, nullable=True),
    sa.Column("write_approved_fingerprint", sa.String(64), nullable=True),
    sa.Column("last_dry_run_at", TS, nullable=True),
    sa.Column("last_dry_run_fingerprint", sa.String(64), nullable=True),
    sa.Column("last_sync_at", TS, nullable=True),
    sa.Column("next_sync_at", TS, nullable=True),
    sa.Column("last_sync_status", sa.String(16), nullable=True),
    sa.Column("last_sync_error", sa.Text, nullable=True),
    sa.Column("sync_settings_updated_at", TS, nullable=True),
    sa.Column("sync_settings_updated_by_user_id", sa.Integer, nullable=True),
    sa.Column("sync_lock_holder", sa.String(64), nullable=True),
    sa.Column("sync_lock_until", TS, nullable=True),
]


def upgrade():
    for col in SOURCE_COLUMNS:
        op.add_column("sheet_sources", col)
    op.add_column("instagram_accounts", sa.Column("last_discovery_at", TS, nullable=True))
    op.create_table(
        "sheet_sync_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Integer, sa.ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("initiated_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=True),
        sa.Column("header_fingerprint", sa.String(64), nullable=True),
        sa.Column("counts", sa.JSON, nullable=False),
        sa.Column("blocked_reasons", sa.JSON, nullable=False),
        sa.Column("error_summary", sa.Text, nullable=True),
    )
    op.create_index("ix_sheet_sync_runs_source_id", "sheet_sync_runs", ["source_id"])
    op.create_table(
        "sheet_sync_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("sheet_sync_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("row_number", sa.Integer, nullable=False),
        sa.Column("link_status", sa.String(32), nullable=False),
        sa.Column("shortcode", sa.String(64), nullable=True),
        sa.Column("media_id", sa.Integer, nullable=True),
        sa.Column("account_id", sa.Integer, nullable=True),
        sa.Column("field", sa.String(32), nullable=True),
        sa.Column("cell", sa.String(16), nullable=True),
        sa.Column("value_before", sa.Text, nullable=True),
        sa.Column("proposed_value", sa.Text, nullable=True),
        sa.Column("read_back", sa.Text, nullable=True),
        sa.Column("value_captured_at", TS, nullable=True),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
    )
    op.create_index("ix_sheet_sync_items_run_id", "sheet_sync_items", ["run_id"])


def downgrade():
    op.drop_index("ix_sheet_sync_items_run_id", table_name="sheet_sync_items")
    op.drop_table("sheet_sync_items")
    op.drop_index("ix_sheet_sync_runs_source_id", table_name="sheet_sync_runs")
    op.drop_table("sheet_sync_runs")
    sqlite = op.get_bind().dialect.name == "sqlite"
    # Native DROP COLUMN (SQLite 3.35+), as in 0008/0009: no table copy under FK enforcement.
    if sqlite:
        op.execute("ALTER TABLE instagram_accounts DROP COLUMN last_discovery_at")
        for col in reversed(SOURCE_COLUMNS):
            op.execute(f"ALTER TABLE sheet_sources DROP COLUMN {col.name}")
    else:
        op.drop_column("instagram_accounts", "last_discovery_at")
        for col in reversed(SOURCE_COLUMNS):
            op.drop_column("sheet_sources", col.name)
