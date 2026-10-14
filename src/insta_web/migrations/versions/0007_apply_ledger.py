"""Phase 8 guarded apply: apply_runs and the durable write_ledger.

Additive only: two new tables. Downgrade drops exactly these.

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "apply_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("plan_id", sa.Integer, sa.ForeignKey("write_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer, sa.ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("reviewed_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("finished_at", TS, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("counts", sa.JSON, nullable=False),
        sa.Column("error_summary", sa.Text, nullable=True),
    )
    op.create_index("ix_apply_runs_plan_id", "apply_runs", ["plan_id"])

    op.create_table(
        "write_ledger",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("apply_run_id", sa.Integer, sa.ForeignKey("apply_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan_item_id", sa.Integer, sa.ForeignKey("write_plan_items.id", ondelete="CASCADE"), nullable=False),
        sa.Column("spreadsheet_id", sa.String(128), nullable=False),
        sa.Column("tab_name", sa.String(200), nullable=False),
        sa.Column("cell", sa.String(16), nullable=False),
        sa.Column("value_before", sa.Text, nullable=True),
        sa.Column("new_value", sa.Text, nullable=False),
        sa.Column("read_back", sa.Text, nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_write_ledger_apply_run_id", "write_ledger", ["apply_run_id"])
    op.create_index("ix_write_ledger_plan_item_id", "write_ledger", ["plan_item_id"])


def downgrade():
    op.drop_index("ix_write_ledger_plan_item_id", table_name="write_ledger")
    op.drop_index("ix_write_ledger_apply_run_id", table_name="write_ledger")
    op.drop_table("write_ledger")
    op.drop_index("ix_apply_runs_plan_id", table_name="apply_runs")
    op.drop_table("apply_runs")
