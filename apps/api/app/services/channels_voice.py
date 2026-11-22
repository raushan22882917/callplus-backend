"""Missed calls (the voice side of the omnichannel module). An unanswered
inbound call ends with status no-answer/busy/failed/canceled on Exotel's
status callback (app/api/v1/exotel_webhooks.py)."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Call, CallDirection
from packages.database.models.channels import MissedCall, Voicemail

MISSED_STATUSES = {
    "no-answer": "no-answer",
    "busy": "busy",
    "failed": "failed",
    "canceled": "no-answer",
}


async def record_missed_call(
    db: AsyncSession, call: Call, provider_status: str | None
) -> MissedCall | None:
    """Called from the carrier status callback once an inbound call has been
    finalized. Only unanswered inbound statuses count; idempotent per call."""
    reason = MISSED_STATUSES.get(provider_status or "")
    if call.direction != CallDirection.INBOUND or reason is None:
        return None
    existing = (
        await db.execute(select(MissedCall).where(MissedCall.call_id == call.id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    missed = MissedCall(
        tenant_id=call.tenant_id,
        call_id=call.id,
        provider_call_sid=call.provider_call_sid,
        customer_id=call.customer_id,
        from_number=call.from_number,
        to_number=call.to_number,
        reason=reason,
    )
    db.add(missed)
    await db.commit()
    return missed


def mark_handled(row: MissedCall | Voicemail, user_id: uuid.UUID, handled: bool) -> None:
    row.handled = handled
    row.handled_at = datetime.now(UTC) if handled else None
    row.handled_by_user_id = user_id if handled else None
