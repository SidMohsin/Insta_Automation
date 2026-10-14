"""Phase 7 dry-run plans: per-sheet plan settings, write_plans, write_plan_items.

Additive only: one nullable column on sheet_sources and two new tables.
Downgrade removes exactly these.

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    with op.batch_alter_table("sheet_sources") as b:
        b.add_column(sa.Column("plan_settings", sa.JSON, nullable=True))

    op.create_table(
        "write_plans",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Integer, sa.ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("header_fingerprint", sa.String(64), nullable=False),
        sa.Column("settings", sa.JSON, nullable=False),
        sa.Column("counts", sa.JSON, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
    )
    op.create_index("ix_write_plans_source_id", "write_plans", ["source_id"])

    op.create_table(
        "write_plan_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("plan_id", sa.Integer, sa.ForeignKey("write_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("row_number", sa.Integer, nullable=False),
        sa.Column("column_index", sa.Integer, nullable=True),
        sa.Column("column_letter", sa.String(8), nullable=False),
        sa.Column("field", sa.String(32), nullable=False),
        sa.Column("metric", sa.String(128), nullable=False),
        sa.Column("raw_link", sa.Text, nullable=False),
        sa.Column("link_status", sa.String(32), nullable=False),
        sa.Column("shortcode", sa.String(64), nullable=True),
        sa.Column("media_id", sa.Integer, sa.ForeignKey("media.id", ondelete="SET NULL"), nullable=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("milestone_captured_at", TS, nullable=True),
        sa.Column("milestone_age_hours", sa.Float, nullable=True),
        sa.Column("milestone_late", sa.Boolean, nullable=True),
        sa.Column("proposed_value", sa.Text, nullable=True),
        sa.Column("existing_value", sa.Text, nullable=True),
        sa.Column("decision", sa.String(40), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
    )
    op.create_index("ix_write_plan_items_plan_id", "write_plan_items", ["plan_id"])


def downgrade():
    op.drop_index("ix_write_plan_items_plan_id", table_name="write_plan_items")
    op.drop_table("write_plan_items")
    op.drop_index("ix_write_plans_source_id", table_name="write_plans")
    op.drop_table("write_plans")
    with op.batch_alter_table("sheet_sources") as b:
        b.drop_column("plan_settings")
