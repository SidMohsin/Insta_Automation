"""Sheet sources (read-only inspection), confirmed column mappings, link scans.

Additive only: creates four new tables. Downgrade drops exactly these.

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-15
"""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade():
    op.create_table(
        "sheet_sources",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("spreadsheet_id", sa.String(128), nullable=False),
        sa.Column("spreadsheet_title", sa.String(300), nullable=False),
        sa.Column("tab_name", sa.String(200), nullable=False),
        sa.Column("header_row", sa.Integer, nullable=True),
        sa.Column("header_fingerprint", sa.String(64), nullable=True),
        sa.Column("inspection", sa.JSON, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("protected", sa.Boolean, nullable=False),
        sa.Column("is_test_copy", sa.Boolean, nullable=False),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("inspected_at", TS, nullable=True),
        sa.Column("created_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("spreadsheet_id", "tab_name", name="uq_source_sheet_tab"),
    )
    op.create_index("ix_sheet_sources_client_id", "sheet_sources", ["client_id"])

    op.create_table(
        "column_mappings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Integer, sa.ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("column_index", sa.Integer, nullable=False),
        sa.Column("column_letter", sa.String(8), nullable=False),
        sa.Column("header", sa.String(500), nullable=False),
        sa.Column("field", sa.String(32), nullable=False),
        sa.Column("write_policy", sa.String(16), nullable=False),
        sa.Column("confidence", sa.Float, nullable=False),
        sa.Column("confirmed_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("confirmed_at", TS, nullable=False),
        sa.UniqueConstraint("source_id", "column_index", name="uq_mapping_source_column"),
        sa.UniqueConstraint("source_id", "field", name="uq_mapping_source_field"),
    )
    op.create_index("ix_column_mappings_source_id", "column_mappings", ["source_id"])

    op.create_table(
        "link_scans",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Integer, sa.ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("started_at", TS, nullable=False),
        sa.Column("header_fingerprint", sa.String(64), nullable=True),
        sa.Column("counts", sa.JSON, nullable=False),
        sa.Column("created_by_user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_link_scans_source_id", "link_scans", ["source_id"])

    op.create_table(
        "post_links",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("scan_id", sa.Integer, sa.ForeignKey("link_scans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("row_number", sa.Integer, nullable=False),
        sa.Column("raw_url", sa.Text, nullable=False),
        sa.Column("normalized_url", sa.Text, nullable=True),
        sa.Column("shortcode", sa.String(64), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("media_id", sa.Integer, sa.ForeignKey("media.id", ondelete="SET NULL"), nullable=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("instagram_accounts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("brand_in_sheet", sa.String(200), nullable=False),
        sa.Column("brand_mismatch", sa.Boolean, nullable=False),
        sa.Column("duplicate", sa.Boolean, nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.UniqueConstraint("scan_id", "row_number", name="uq_post_link_scan_row"),
    )
    op.create_index("ix_post_links_scan_id", "post_links", ["scan_id"])


def downgrade():
    op.drop_index("ix_post_links_scan_id", table_name="post_links")
    op.drop_table("post_links")
    op.drop_index("ix_link_scans_source_id", table_name="link_scans")
    op.drop_table("link_scans")
    op.drop_index("ix_column_mappings_source_id", table_name="column_mappings")
    op.drop_table("column_mappings")
    op.drop_index("ix_sheet_sources_client_id", table_name="sheet_sources")
    op.drop_table("sheet_sources")
