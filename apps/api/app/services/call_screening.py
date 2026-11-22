"""Checks an inbound caller must pass before an AI agent answers: the
workspace's blocklist and its automatic spam protection (repeat callers
within a short window are blocked for good)."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import BlockedCaller, Call, Tenant


async def is_blocked(db: AsyncSession, tenant_id: uuid.UUID, phone: str) -> bool:
    result = await db.execute(
        select(BlockedCaller).where(
            BlockedCaller.tenant_id == tenant_id, BlockedCaller.e164_number == phone
        )
    )
    return result.scalar_one_or_none() is not None


async def check_and_apply_spam_protection(
    db: AsyncSession, tenant: Tenant, from_number: str
) -> bool:
    """Returns True if this call should be rejected. Auto-blocks the caller
    for all future calls once they cross the tenant's own configured
    threshold — owner-configurable via PATCH /api/v1/tenants/me."""
    if not tenant.spam_protection_enabled:
        return False

    window_start = datetime.now(UTC) - timedelta(minutes=tenant.spam_call_window_minutes)
    result = await db.execute(
        select(func.count())
        .select_from(Call)
        .where(
            Call.tenant_id == tenant.id,
            Call.from_number == from_number,
            Call.created_at >= window_start,
        )
    )
    recent_call_count = result.scalar_one()
    if recent_call_count < tenant.spam_call_threshold:
        return False

    db.add(
        BlockedCaller(
            tenant_id=tenant.id,
            e164_number=from_number,
            reason=(
                f"auto: {recent_call_count} calls within {tenant.spam_call_window_minutes} minutes"
            ),
        )
    )
    await db.commit()
    return True
