import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from packages.database.base import Base
from packages.database.mixins import TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin


class PhoneNumber(Base, UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin):
    """A tenant's ExoPhone, (optionally) routed to one of that tenant's AI
    agents. Inbound-call routing looks a number up here to find the agent.
    Rows from before the move to Exotel may still carry another provider; they
    are listed but no call is placed or answered through them."""

    __tablename__ = "phone_numbers"

    e164_number: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(20), default="exotel", nullable=False)
    provider_sid: Mapped[str | None] = mapped_column(String(64))
    # True for an ExoPhone on the platform's own Exotel account that a super admin assigned to
    # this workspace (app/services/platform_numbers.py). Calls on it use the platform's account.
    platform_owned: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    ai_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ai_agents.id", ondelete="SET NULL")
    )

    __table_args__ = (UniqueConstraint("tenant_id", "e164_number", name="uq_phone_tenant_number"),)


class NumberRequest(Base, UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin):
    """A workspace asking for one of the platform's ExoPhones. A super admin assigns one (which
    creates a platform-owned PhoneNumber) or declines; the workspace may cancel while pending."""

    __tablename__ = "number_requests"

    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    note: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    admin_note: Mapped[str | None] = mapped_column(String(500))
    phone_number_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("phone_numbers.id", ondelete="SET NULL")
    )
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_number_requests_status_created", "status", "created_at"),
        # At most one open request per workspace.
        Index(
            "uq_number_requests_one_pending",
            "tenant_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )


class CallEvent(Base, UUIDPrimaryKeyMixin, TenantScopedMixin):
    """Append-only event stream for a call (CALL_CREATED, TRANSCRIPT_FINAL,
    TOOL_STARTED, ...). High-volume/ephemeral events (audio-level VAD, partial
    transcripts) belong in Redis during the call, not here — this table is for
    events worth keeping after the call ends, for debugging/observability."""

    __tablename__ = "call_events"

    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
