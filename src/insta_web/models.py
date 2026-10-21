"""Minimal models for the first vertical slice. Types are portable to Postgres."""
from datetime import datetime

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary,
                        String, Text, UniqueConstraint, text)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow

ROLES = ("ADMIN", "STUDIO_MANAGER", "CREATOR")
DEFAULT_CLIENT_TZ = "Asia/Kolkata"

# Connection / account statuses
ACTIVE = "active"
NEEDS_REAUTH = "needs_reauth"
MISSING_PERMISSIONS = "missing_permissions"
ERROR = "error"

# Meta connection providers
PROVIDER_FACEBOOK = "facebook"
PROVIDER_INSTAGRAM = "instagram"


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="CREATOR")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # ---- email + password sign-in (migration 0011); None = Google sign-in only
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                       server_default=text("0"))
    password_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Client(Base):
    __tablename__ = "clients"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # IANA timezone used to assign posts to weekly/monthly reporting periods (migration 0008).
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default=DEFAULT_CLIENT_TZ,
                                          server_default=DEFAULT_CLIENT_TZ)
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
    # "facebook": Facebook Login (fb_user_id = app-scoped Facebook user, graph.facebook.com).
    # "instagram": Instagram Login (fb_user_id = the Instagram professional account ID,
    # graph.instagram.com, refreshable token). Added in migration 0009.
    provider: Mapped[str] = mapped_column(String(16), nullable=False, default=PROVIDER_FACEBOOK,
                                          server_default=PROVIDER_FACEBOOK)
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
    # Bounded recent-media discovery for newly pasted sheet links (cooldown; migration 0010).
    last_discovery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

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
    # At most one run per account may be 'running' (DB-enforced; migration 0004). Makes
    # starting a run atomic even when a worker and a manual request race.
    __table_args__ = (Index("uq_sync_runs_one_running_per_account", "account_id", unique=True,
                            sqlite_where=text("status = 'running'"),
                            postgresql_where=text("status = 'running'")),)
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


# ---------------------------------------------------------------- milestones, worker, audit (migration 0003)
MILESTONE_7D = "7d"


class Milestone(Base):
    """A post's 7-day value for one metric, linked to the real source observation.
    At most one per (media, milestone, metric). The value lives in the linked snapshot,
    so a missing/unsupported source metric can never become a fabricated number."""
    __tablename__ = "milestones"
    __table_args__ = (UniqueConstraint("media_id", "milestone", "metric", name="uq_milestone_media_metric"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media.id", ondelete="CASCADE"), nullable=False, index=True)
    milestone: Mapped[str] = mapped_column(String(16), nullable=False)
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("metric_snapshots.id", ondelete="CASCADE"), nullable=False)
    run_id: Mapped[int] = mapped_column(ForeignKey("sync_runs.id", ondelete="CASCADE"), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    age_hours: Mapped[float] = mapped_column(Float, nullable=False)
    is_late: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    snapshot: Mapped[MetricSnapshot] = relationship()


class WorkerLock(Base):
    """Single-row lease preventing overlapping worker cycles (atomic conditional UPDATE)."""
    __tablename__ = "worker_lock"
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    holder: Mapped[str | None] = mapped_column(String(128), nullable=True)
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkerCycle(Base):
    """One worker pass over all accounts, with a per-account outcome list."""
    __tablename__ = "worker_cycles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    holder: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # running | completed | failed | interrupted
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accounts_considered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accounts_processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accounts_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accounts_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outcomes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(Base):
    """Security/workflow events. Metadata is redacted; never tokens, secrets or codes."""
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_label: Mapped[str] = mapped_column(String(64), nullable=False, default="user")  # user | worker | meta
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    actor: Mapped[User | None] = relationship()


class MetaDeletionRequest(Base):
    """Meta data-deletion callback record. Stores a hash of the app-scoped user id only."""
    __tablename__ = "meta_deletion_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    confirmation_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    fb_user_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    connections_affected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# ---------------------------------------------------------------- identities, callback receipts (migration 0004)
class UserIdentity(Base):
    """External login identity bound to a user by the provider's stable subject id
    (Google OIDC `sub`). Email is informational only after linking."""
    __tablename__ = "user_identities"
    __table_args__ = (UniqueConstraint("provider", "subject", name="uq_identity_provider_subject"),
                      UniqueConstraint("provider", "user_id", name="uq_identity_provider_user"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    email_at_link: Mapped[str] = mapped_column(String(320), nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MetaCallbackReceipt(Base):
    """One processed Meta callback, keyed by a hash of the exact signed_request. A replay
    of the same request returns the stored result without reprocessing."""
    __tablename__ = "meta_callback_receipts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # deauthorize | data_deletion
    request_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    fb_user_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    issued_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confirmation_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# ---------------------------------------------------------------- sheet sources, mappings, link scans (migration 0005)
class SheetSource(Base):
    """One tab of a client's Google Sheet. Read-only by default: the tool writes only when a
    manager has turned on "Allow writes to this sheet" (stored as `protected = False`), the
    sheet's writes are approved for the current header layout, and SHEETS_WRITE_ENABLED is on.
    `is_test_copy` is a legacy label from earlier phases and no longer controls writes."""
    __tablename__ = "sheet_sources"
    __table_args__ = (UniqueConstraint("spreadsheet_id", "tab_name", name="uq_source_sheet_tab"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    spreadsheet_id: Mapped[str] = mapped_column(String(128), nullable=False)
    spreadsheet_title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    tab_name: Mapped[str] = mapped_column(String(200), nullable=False)
    header_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    header_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    inspection: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="unmapped")  # unmapped|mapped|drifted|error
    protected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_test_copy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    inspected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    # Phase 7 per-sheet planning settings (provisional business definitions); None = defaults.
    plan_settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # ---- automatic sheet sync (migration 0010). Defaults: off, every 6 h, dry run.
    sync_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=360, server_default="360")
    sync_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="dry_run", server_default="dry_run")
    lifetime_policy: Mapped[str] = mapped_column(String(16), nullable=False, default="refresh", server_default="refresh")
    auto_write_7d: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))
    write_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    write_approved_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    write_approved_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_dry_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_dry_run_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sync_settings_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_settings_updated_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sync_lock_holder: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_lock_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    client: Mapped[Client] = relationship()

    @property
    def writes_allowed(self) -> bool:
        """The per-sheet "Allow writes to this sheet" setting (off by default)."""
        return not self.protected


class ColumnMapping(Base):
    """A confirmed column -> field mapping for a source (only confirmed rows exist)."""
    __tablename__ = "column_mappings"
    __table_args__ = (UniqueConstraint("source_id", "column_index", name="uq_mapping_source_column"),
                      UniqueConstraint("source_id", "field", name="uq_mapping_source_field"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False, index=True)
    column_index: Mapped[int] = mapped_column(Integer, nullable=False)   # 0-based
    column_letter: Mapped[str] = mapped_column(String(8), nullable=False)
    header: Mapped[str] = mapped_column(String(500), nullable=False)
    field: Mapped[str] = mapped_column(String(32), nullable=False)
    write_policy: Mapped[str] = mapped_column(String(16), nullable=False, default="never")  # never|fill_if_empty|managed
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    confirmed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class LinkScan(Base):
    """One read-only scan of a source's link column, matched against indexed media."""
    __tablename__ = "link_scans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    header_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class PostLink(Base):
    """One sheet row's link and its single match status in a scan."""
    __tablename__ = "post_links"
    __table_args__ = (UniqueConstraint("scan_id", "row_number", name="uq_post_link_scan_row"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scan_id: Mapped[int] = mapped_column(ForeignKey("link_scans.id", ondelete="CASCADE"), nullable=False, index=True)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    normalized_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    shortcode: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    media_id: Mapped[int | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL"), nullable=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="SET NULL"), nullable=True)
    brand_in_sheet: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    brand_mismatch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duplicate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")


# ---------------------------------------------------------------- Phase 7 dry-run plans (migration 0006)
class WritePlan(Base):
    """A reviewable dry-run preview for one source. Nothing is written by creating it."""
    __tablename__ = "write_plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    header_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    settings: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="preview")

    source: Mapped[SheetSource] = relationship()


class WritePlanItem(Base):
    """One planned decision for a sheet row (and destination column, when applicable)."""
    __tablename__ = "write_plan_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("write_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    column_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    column_letter: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    field: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    metric: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    raw_link: Mapped[str] = mapped_column(Text, nullable=False, default="")
    link_status: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    shortcode: Mapped[str | None] = mapped_column(String(64), nullable=True)
    media_id: Mapped[int | None] = mapped_column(ForeignKey("media.id", ondelete="SET NULL"), nullable=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("instagram_accounts.id", ondelete="SET NULL"), nullable=True)
    milestone_captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    milestone_age_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    milestone_late: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    proposed_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    existing_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")


# ---------------------------------------------------------------- Phase 8 guarded apply + ledger (migration 0007)
class ApplyRun(Base):
    """One attempt to apply the 'propose' items of a reviewed plan to a TEST-COPY sheet."""
    __tablename__ = "apply_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("write_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class WriteLedgerEntry(Base):
    """Durable record of one cell decision during an apply. Written as 'planned' BEFORE any
    write call, then updated, so an interrupted apply is always visible and resumable."""
    __tablename__ = "write_ledger"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    apply_run_id: Mapped[int] = mapped_column(ForeignKey("apply_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_item_id: Mapped[int] = mapped_column(ForeignKey("write_plan_items.id", ondelete="CASCADE"), nullable=False,
                                              index=True)
    spreadsheet_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tab_name: Mapped[str] = mapped_column(String(200), nullable=False)
    cell: Mapped[str] = mapped_column(String(16), nullable=False)
    value_before: Mapped[str | None] = mapped_column(Text, nullable=True)   # as re-read just before writing
    new_value: Mapped[str] = mapped_column(Text, nullable=False)
    read_back: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class SheetSyncRun(Base):
    """One automatic (scheduled) or manual ("Sync now") synchronization of one sheet tab.
    mode 'dry_run' never writes; 'write' only when the sheet is approved AND the global
    SHEETS_WRITE_ENABLED switch is on. Items record every proposed/written/skipped cell."""
    __tablename__ = "sheet_sync_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sheet_sources.id", ondelete="CASCADE"), nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)          # scheduled | manual
    initiated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)             # dry_run | write
    status: Mapped[str] = mapped_column(String(16), nullable=False)           # running|completed|partial|failed|blocked
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    header_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    blocked_reasons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class SheetSyncItem(Base):
    """One row-level or cell-level outcome of a sheet sync (safe identifiers only)."""
    __tablename__ = "sheet_sync_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("sheet_sync_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    link_status: Mapped[str] = mapped_column(String(32), nullable=False)
    shortcode: Mapped[str | None] = mapped_column(String(64), nullable=True)
    media_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field: Mapped[str | None] = mapped_column(String(32), nullable=True)      # None = row-level outcome
    cell: Mapped[str | None] = mapped_column(String(16), nullable=True)
    value_before: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposed_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    read_back: Mapped[str | None] = mapped_column(Text, nullable=True)
    value_captured_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
