"""Minimal models for the first vertical slice. Types are portable to Postgres."""
from datetime import datetime

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary,
                        String, Text, UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow

ROLES = ("ADMIN", "STUDIO_MANAGER", "CREATOR")

# Connection / account statuses
ACTIVE = "active"
NEEDS_REAUTH = "needs_reauth"
MISSING_PERMISSIONS = "missing_permissions"
ERROR = "error"


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATOR")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Client(Base):
    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    brands: Mapped[list["Brand"]] = relationship(back_populates="client", order_by="Brand.name")


class Brand(Base):
    __tablename__ = "brands"
    __table_args__ = (UniqueConstraint("client_id", "name", name="uq_brand_client_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    client: Mapped[Client] = relationship(back_populates="brands")


class ClientMembership(Base):
    __tablename__ = "client_memberships"
    __table_args__ = (UniqueConstraint("user_id", "client_id", name="uq_membership"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=False)


class OAuthState(Base):
    """Single-use, short-lived OAuth state. Only a hash of the state is stored."""
    __tablename__ = "oauth_states"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MetaConnection(Base):
    """One completed Facebook Login consent. The token is stored encrypted only."""
    __tablename__ = "meta_connections"
    __table_args__ = (UniqueConstraint("owner_user_id", "fb_user_id", name="uq_connection_owner_fb"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    fb_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    fb_user_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    granted_permissions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    missing_permissions: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=ACTIVE)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    def __repr__(self):  # never include the ciphertext
        return f"MetaConnection(id={self.id}, fb_user_id={self.fb_user_id}, status={self.status})"


class DiscoveredAccount(Base):
    """IG accounts reachable through a connection, pending the user's explicit selection."""
    __tablename__ = "discovered_accounts"
    __table_args__ = (UniqueConstraint("connection_id", "ig_user_id", name="uq_discovered"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    connection_id: Mapped[int] = mapped_column(ForeignKey("meta_connections.id", ondelete="CASCADE"), nullable=False)
    ig_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ig_username: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    page_id: Mapped[str] = mapped_column(String(64), nullable=False)
    page_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InstagramAccount(Base):
    __tablename__ = "instagram_accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ig_user_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    ig_username: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    page_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    connection_id: Mapped[int] = mapped_column(ForeignKey("meta_connections.id"), nullable=False)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), nullable=False)
    brand_id: Mapped[int] = mapped_column(ForeignKey("brands.id"), nullable=False)
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=ACTIVE)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    connection: Mapped[MetaConnection] = relationship()
    client: Mapped[Client] = relationship()
    brand: Mapped[Brand] = relationship()
    assigned_user: Mapped[User | None] = relationship()


class AccountTestResult(Base):
    """Result of a read-only test fetch. Contains metrics/metadata only, never tokens."""
    __tablename__ = "account_test_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


# ---------------------------------------------------------------- ingestion (migration 0002)
# Sync run statuses
RUN_RUNNING = "running"
RUN_SUCCESS = "success"
RUN_PARTIAL = "partial"
RUN_FAILED = "failed"

# Snapshot statuses (value is NULL unless status == ok; a genuine 0 is ok + 0)
SNAP_OK = "ok"
SNAP_MISSING = "missing"          # requested, but Meta returned no value for it
SNAP_UNSUPPORTED = "unsupported"  # Meta rejected the metric for this media
SNAP_ERROR = "error"              # the insights request for this media failed


class SyncRun(Base):
    """One ingestion run for one Instagram account."""
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"),
                                            nullable=False, index=True)
    initiated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"),
                                                            nullable=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)  # e.g. manual_ingest
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=RUN_RUNNING)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_media: Mapped[int] = mapped_column(Integer, nullable=False)
    pagination_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    limit_reached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    media_discovered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    media_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    media_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    media_processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    media_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots_ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots_missing: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots_unsupported: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots_error: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    account: Mapped["InstagramAccount"] = relationship()


class Media(Base):
    """An Instagram media item owned by a connected account (client/brand via the account)."""
    __tablename__ = "media"
    __table_args__ = (UniqueConstraint("account_id", "ig_media_id", name="uq_media_account_media"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"),
                                            nullable=False, index=True)
    ig_media_id: Mapped[str] = mapped_column(String(64), nullable=False)
    shortcode: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    media_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    media_product_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    permalink: Mapped[str | None] = mapped_column(Text, nullable=True)
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    # False once a COMPLETE scan no longer lists the item (deleted/unavailable). Never deleted here.
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class MetricSnapshot(Base):
    """One observed metric value. Rows are append-only history: a new run adds rows,
    it never overwrites earlier runs. Unique per (run, subject, metric) so retries in
    the same run cannot duplicate observations."""
    __tablename__ = "metric_snapshots"
    __table_args__ = (UniqueConstraint("run_id", "subject_type", "media_id", "metric",
                                       name="uq_snapshot_run_subject_metric"),
                      Index("ix_snapshots_media_metric_time", "media_id", "metric", "captured_at"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[int] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="CASCADE"),
                                            nullable=False, index=True)
    subject_type: Mapped[str] = mapped_column(String(16), nullable=False, default="media")
    media_id: Mapped[int | None] = mapped_column(ForeignKey("media.id", ondelete="CASCADE"), nullable=True)
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    period: Mapped[str | None] = mapped_column(String(32), nullable=True)   # as returned by Meta
    window_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="lifetime")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    age_hours: Mapped[float | None] = mapped_column(Float, nullable=True)  # captured_at - published_at


class RunError(Base):
    """Error records for a run (redacted; no tokens or raw response bodies)."""
    __tablename__ = "run_errors"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    media_id: Mapped[int | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL"), nullable=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)  # list_media | insights | account
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
