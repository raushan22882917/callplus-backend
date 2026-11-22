"""A workspace asking CallPlus for a phone number from the platform's Exotel account.

See app/services/platform_numbers.py. Paid plans only; one pending request at a time.
"""

import uuid
from datetime import UTC, datetime

from app.core.audit import log_audit_event
from app.core.deps import RequestContext, get_db, require_permission
from app.core.permissions import Permissions
from app.schemas.number_request import NumberRequestCreate, NumberRequestRead
from app.services import plans, platform_numbers
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import NumberRequest, Tenant, User

router = APIRouter(prefix="/phone-numbers/requests", tags=["ai-agents"])


def _read(request: NumberRequest, numbers: dict[uuid.UUID, str]) -> NumberRequestRead:
    return NumberRequestRead(
        id=request.id,
        status=request.status,
        note=request.note,
        admin_note=request.admin_note,
        phone_number=numbers.get(request.phone_number_id) if request.phone_number_id else None,
        created_at=request.created_at,
        resolved_at=request.resolved_at,
    )


async def _has_pending(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    row = await db.execute(
        select(NumberRequest.id).where(
            NumberRequest.tenant_id == tenant_id, NumberRequest.status == platform_numbers.PENDING
        )
    )
    return row.first() is not None


@router.post("", response_model=NumberRequestRead, status_code=status.HTTP_201_CREATED)
async def request_number(
    payload: NumberRequestCreate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> NumberRequestRead:
    """Asks CallPlus for a phone number. Super admins are emailed and see it in the admin area."""
    tenant = await db.get(Tenant, ctx.tenant_id)
    tier = plans.effective(tenant)
    if tier.code == plans.FREE.code:
        raise plans.PlanLimitError(
            "plan_platform_number_unavailable",
            "A phone number from CallPlus comes with a paid plan. "
            "Upgrade your plan under Billing to request one.",
            tier=tier.code,
            http_status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    if (await plans.remaining(db, ctx.tenant_id, "phone_numbers")) == 0:
        raise plans.PlanLimitError(
            "plan_phone_numbers_limit",
            f"Your {tier.name} plan includes {tier.phone_numbers} phone numbers and you have "
            f"reached it. {plans.UPGRADE_HINT}",
            tier=tier.code,
            http_status=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    if await _has_pending(db, ctx.tenant_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "You already have a phone number request waiting."
        )
    note = (payload.note or "").strip() or None
    request = NumberRequest(
        tenant_id=ctx.tenant_id,
        requested_by_user_id=ctx.user_id,
        note=note,
        status=platform_numbers.PENDING,
    )
    db.add(request)
    try:
        await db.flush()
    except IntegrityError as exc:  # a second request raced this one
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "You already have a phone number request waiting."
        ) from exc
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action="phone_number.requested",
        resource_type="number_request",
        resource_id=request.id,
    )
    await db.commit()
    await db.refresh(request)
    requester = await db.get(User, ctx.user_id)
    await platform_numbers.notify_admins_of_request(tenant, requester, note)
    return _read(request, {})


@router.get("", response_model=list[NumberRequestRead])
async def list_requests(
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[NumberRequestRead]:
    rows = (
        (
            await db.execute(
                select(NumberRequest)
                .where(NumberRequest.tenant_id == ctx.tenant_id)
                .order_by(NumberRequest.created_at.desc(), NumberRequest.id.desc())
            )
        )
        .scalars()
        .all()
    )
    numbers = await platform_numbers.numbers_by_id(db, [r.phone_number_id for r in rows])
    return [_read(r, numbers) for r in rows]


@router.post("/{request_id}/cancel", response_model=NumberRequestRead)
async def cancel_request(
    request_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> NumberRequestRead:
    request = (
        await db.execute(
            select(NumberRequest)
            .where(NumberRequest.id == request_id, NumberRequest.tenant_id == ctx.tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if request is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if request.status != platform_numbers.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This request is already {request.status}.")
    request.status = platform_numbers.CANCELLED
    request.resolved_by_user_id = ctx.user_id
    request.resolved_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(request)
    numbers = await platform_numbers.numbers_by_id(db, [request.phone_number_id])
    return _read(request, numbers)
