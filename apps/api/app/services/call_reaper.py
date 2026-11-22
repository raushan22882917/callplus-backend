"""Ends calls that nobody told us had ended.

A call is normally closed by Exotel's status callback or by the realtime gateway's own "stop"
handling. If both miss (the gateway restarted mid-call, the webhook endpoint was down during a
deploy), the call stays "in progress" forever: it never gets a duration (so its minutes are never
billed or counted against a free plan), never produces a summary, survey or CALL_ENDED automation,
and shows as live in the dashboard. This sweep closes calls by age, once they are far past anything
a real call could last, through the same `finalize_call` as every other path, so a call is still
ended exactly once."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.services.call_finalize import finalize_call
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, Call, CallStatus

logger = logging.getLogger(__name__)

# A call that never connected (queued/ringing) is given a few minutes; one that connected is given the
# agent's own time limit plus a margin before we step in.
UNANSWERED_AFTER = timedelta(minutes=5)
CONNECTED_GRACE = timedelta(minutes=3)
DEFAULT_MAX_CALL = timedelta(minutes=30)
BATCH = 50

@dataclass
class ReapResult:
    checked: int = 0
    finalized: int = 0
    still_live: int = 0


def _due(call: Call, agent_cap_seconds: int | None, now: datetime) -> bool:
    if call.status == CallStatus.IN_PROGRESS:
        began = call.started_at or call.created_at
        cap = timedelta(seconds=agent_cap_seconds) if agent_cap_seconds else DEFAULT_MAX_CALL
        return now - began > cap + CONNECTED_GRACE
    return now - call.created_at > UNANSWERED_AFTER


async def reap_stuck_calls(db: AsyncSession, *, now: datetime | None = None) -> ReapResult:
    now = now or datetime.now(UTC)
    result = ReapResult()
    # Anything older than the unanswered window is a candidate; _due() applies the per-call limit.
    candidates = (
        (
            await db.execute(
                select(Call)
                .where(
                    Call.status.in_([CallStatus.QUEUED, CallStatus.RINGING, CallStatus.IN_PROGRESS]),
                    Call.created_at < now - UNANSWERED_AFTER,
                )
                .order_by(Call.created_at)
                .limit(BATCH * 4)
            )
        )
        .scalars()
        .all()
    )
    for call in candidates:
        if result.checked >= BATCH:
            break
        cap = None
        if call.ai_agent_id:
            agent = await db.get(AIAgent, call.ai_agent_id)
            cap = agent.max_call_duration_seconds if agent else None
        if not _due(call, cap, now):
            continue
        result.checked += 1
        await _settle(db, call, result)
    return result


async def _settle(db: AsyncSession, call: Call, result: ReapResult) -> None:
    """A call that was talking counts as completed, one that never started as failed."""
    outcome = CallStatus.COMPLETED if call.started_at else CallStatus.FAILED
    if call.status == CallStatus.IN_PROGRESS:
        result.still_live += 1
    if await finalize_call(db, call, status=outcome, reason="stale_call_reaped"):
        result.finalized += 1
