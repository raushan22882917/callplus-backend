"""Gateway-facing endpoint for Vobiz calls (see app/services/vobiz.py).

When Vobiz connects a call to the realtime gateway (/ws/vobiz), the gateway asks here
who owns it. Protected by X-Internal-Token.
"""

import logging
import uuid
from datetime import UTC, datetime

from app.core.deps import get_db
from app.core.exceptions import AppError
from app.core.internal_auth import require_internal_service
from app.services import plans, vobiz
from app.services import vobiz_conference as conference
from app.services.call_finalize import TERMINAL_CALL_STATUSES
from app.services.call_screening import is_blocked
from app.services.wallet import ensure_call_balance
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, Call, CallDirection, CallStatus, PhoneNumber

logger = logging.getLogger(__name__)


def _answered(call: Call) -> None:
    """Marks an outbound call as connected. Its start time is what the call is billed
    from (call_finalize works the duration out of it), so it is set once and kept.
    A finished call is never reopened by a reconnect or a replayed start."""
    if call.status in TERMINAL_CALL_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, "Call already ended")
    call.status = CallStatus.IN_PROGRESS
    call.started_at = call.started_at or datetime.now(UTC)

router = APIRouter(
    prefix="/internal/vobiz", tags=["internal"], dependencies=[Depends(require_internal_service)]
)


class VobizStart(BaseModel):
    stream_key: str = Field(..., min_length=1)
    call_id: str = Field(..., min_length=1, max_length=128)
    from_number: str = Field("", alias="from")
    to_number: str = Field("", alias="to")

    model_config = {"populate_by_name": True}


class VobizStartResponse(BaseModel):
    call_id: uuid.UUID
    tenant_id: uuid.UUID


async def _find_outbound(
    db: AsyncSession, tenant_id: uuid.UUID, call_uuid: str, from_num: str, to_num: str
) -> Call | None:
    by_sid = (
        await db.execute(
            select(Call).where(Call.tenant_id == tenant_id, Call.provider_call_sid == call_uuid)
        )
    ).scalar_one_or_none()
    if by_sid is not None:
        return by_sid
    numbers = {n for n in (from_num, to_num) if n}
    if len(numbers) < 2:
        return None
    return (
        (
            await db.execute(
                select(Call)
                .where(
                    Call.tenant_id == tenant_id,
                    Call.direction == CallDirection.OUTBOUND,
                    Call.status == CallStatus.QUEUED,
                    Call.from_number.in_(numbers),
                    Call.to_number.in_(numbers),
                )
                .order_by(Call.created_at.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def _find_platform_outbound(
    db: AsyncSession, call_uuid: str, *numbers: str
) -> tuple[Call, uuid.UUID] | None:
    call = (
        await db.execute(
            select(Call)
            .join(
                PhoneNumber,
                and_(
                    PhoneNumber.tenant_id == Call.tenant_id,
                    PhoneNumber.e164_number == Call.from_number,
                    PhoneNumber.platform_owned.is_(True),
                    PhoneNumber.provider == vobiz.PROVIDER,
                ),
            )
            .where(Call.provider_call_sid == call_uuid)
        )
    ).scalar_one_or_none()
    if call is None:
        return None
    return call, call.tenant_id


@router.post("/start", response_model=VobizStartResponse)
async def start_vobiz_call(
    payload: VobizStart, db: AsyncSession = Depends(get_db)
) -> VobizStartResponse:
    to_number = vobiz.to_e164(payload.to_number)
    from_number = vobiz.to_e164(payload.from_number)
    platform = vobiz.is_platform_stream_key(payload.stream_key)
    if platform:
        assigned = await vobiz.platform_number(db, to_number)
        if assigned is not None:
            tenant_id = assigned.tenant_id
        else:
            hit = await _find_platform_outbound(db, payload.call_id, to_number, from_number)
            if hit is None:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Unassigned number")
            outbound, tenant_id = hit
            _answered(outbound)
            await conference.remember_leg(db, outbound, payload.call_id)
            await db.commit()
            return VobizStartResponse(call_id=outbound.id, tenant_id=tenant_id)
    else:
        tenant_id = await vobiz.tenant_for_stream_key(db, payload.stream_key)
        if tenant_id is None:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown stream key")

    outbound = await _find_outbound(db, tenant_id, payload.call_id, from_number, to_number)
    if outbound is not None:
        if not outbound.provider_call_sid:
            outbound.provider_call_sid = payload.call_id
        _answered(outbound)
        await conference.remember_leg(db, outbound, payload.call_id)
        await db.commit()
        return VobizStartResponse(call_id=outbound.id, tenant_id=tenant_id)

    number = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.tenant_id == tenant_id,
                PhoneNumber.e164_number == to_number,
                PhoneNumber.provider == vobiz.PROVIDER,
            )
        )
    ).scalar_one_or_none()
    if number is None or number.ai_agent_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No AI agent is set for that number")

    if await is_blocked(db, tenant_id, from_number):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Number is blocked")

    try:
        await vobiz.ensure_demo_call_allowed(db, tenant_id, from_number, to_number)
    except vobiz.VobizError as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, str(exc)) from exc

    try:
        await plans.ensure_inbound_allowed(db, tenant_id)
        await ensure_call_balance(db, tenant_id)
    except (AppError, plans.PlanLimitError) as exc:
        logger.warning("vobiz call refused for tenant %s: %s", tenant_id, exc.code)
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, exc.message) from exc

    # A reconnect of the same call (the gateway retried) must not create a second call.
    again = (
        await db.execute(
            select(Call).where(Call.tenant_id == tenant_id, Call.provider_call_sid == payload.call_id)
        )
    ).scalar_one_or_none()
    if again is not None:
        if again.status in TERMINAL_CALL_STATUSES:
            raise HTTPException(status.HTTP_409_CONFLICT, "Call already ended")
        return VobizStartResponse(call_id=again.id, tenant_id=tenant_id)

    agent = await db.get(AIAgent, number.ai_agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "AI agent no longer exists")

    call = Call(
        tenant_id=tenant_id,
        ai_agent_id=agent.id,
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        from_number=from_number or None,
        to_number=to_number or None,
        provider_call_sid=payload.call_id,
        started_at=datetime.now(UTC),
    )
    db.add(call)
    await db.commit()
    await db.refresh(call)
    return VobizStartResponse(call_id=call.id, tenant_id=tenant_id)
