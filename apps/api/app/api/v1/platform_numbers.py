"""Super-admin side of the phone numbers CallPlus provides (app/services/platform_numbers.py):
the platform's Exotel account, workspaces' requests, assigning and unassigning numbers."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from app.api.v1.platform_admin import require_super_admin
from app.core.audit import log_audit_event
from app.core.deps import RequestContext, get_db
from app.schemas.agent import PhoneNumberRead
from app.schemas.number_request import (
    AdminAssignNumber,
    AdminDeclineRequest,
    AdminNumberRequestRow,
    PlatformExotelNumber,
    PlatformExotelStatus,
)
from app.services import platform_numbers, vobiz
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import NumberRequest, PhoneNumber, Tenant, User

router = APIRouter(prefix="/admin", tags=["platform"])


@router.get("/vobiz", response_model=PlatformExotelStatus)
@router.get("/exotel", response_model=PlatformExotelStatus, include_in_schema=False)
async def platform_vobiz(
    _: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> PlatformExotelStatus:
    """The platform's Vobiz account: whether it is set up, how to set up its Application, and its
    numbers with the workspace each is assigned to. Never returns the secrets."""
    missing = vobiz.platform_missing()
    stream_url = vobiz.platform_stream_url()
    assigned_rows = (
        await db.execute(
            select(PhoneNumber.id, PhoneNumber.e164_number, PhoneNumber.tenant_id, Tenant.name)
            .join(Tenant, Tenant.id == PhoneNumber.tenant_id)
            .where(PhoneNumber.platform_owned.is_(True), PhoneNumber.provider == vobiz.PROVIDER)
            .order_by(PhoneNumber.e164_number)
        )
    ).all()
    assigned = {row.e164_number: row for row in assigned_rows}
    error: str | None = None
    listed: list[str] = []
    if not missing:
        found, error = await platform_numbers.platform_vobiz_numbers()
        listed = found or []
    numbers: list[PlatformExotelNumber] = []
    for e164 in sorted(set(listed) | set(assigned)):
        row = assigned.get(e164)
        numbers.append(
            PlatformExotelNumber(
                e164=e164,
                assigned=row is not None,
                tenant_id=row.tenant_id if row else None,
                tenant_name=row.name if row else None,
                phone_number_id=row.id if row else None,
            )
        )
    return PlatformExotelStatus(
        configured=not missing,
        missing=missing,
        stream_url=stream_url,
        setup_steps=platform_numbers.setup_steps(stream_url, vobiz.platform_answer_url()),
        numbers=numbers,
        error=error,
    )


async def _admin_rows(
    db: AsyncSession, requests: list[NumberRequest]
) -> list[AdminNumberRequestRow]:
    if not requests:
        return []
    tenants = {
        t.id: t
        for t in (
            await db.execute(select(Tenant).where(Tenant.id.in_({r.tenant_id for r in requests})))
        ).scalars()
    }
    user_ids = {r.requested_by_user_id for r in requests if r.requested_by_user_id}
    emails = (
        dict((await db.execute(select(User.id, User.email).where(User.id.in_(user_ids)))).all())
        if user_ids
        else {}
    )
    numbers = await platform_numbers.numbers_by_id(db, [r.phone_number_id for r in requests])
    return [
        AdminNumberRequestRow(
            id=r.id,
            tenant_id=r.tenant_id,
            tenant_name=tenants[r.tenant_id].name,
            tenant_slug=tenants[r.tenant_id].slug,
            plan_tier=tenants[r.tenant_id].plan_tier,
            requested_by_email=emails.get(r.requested_by_user_id),
            note=r.note,
            status=r.status,
            admin_note=r.admin_note,
            phone_number=numbers.get(r.phone_number_id) if r.phone_number_id else None,
            created_at=r.created_at,
            resolved_at=r.resolved_at,
        )
        for r in requests
    ]


@router.get("/number-requests", response_model=list[AdminNumberRequestRow])
async def list_number_requests(
    request_status: Literal["pending", "assigned", "declined", "cancelled", "all"] = Query(
        default="pending", alias="status"
    ),
    _: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> list[AdminNumberRequestRow]:
    query = select(NumberRequest)
    if request_status != "all":
        query = query.where(NumberRequest.status == request_status)
    rows = (
        (await db.execute(query.order_by(NumberRequest.created_at.desc()).limit(500)))
        .scalars()
        .all()
    )
    return await _admin_rows(db, list(rows))


async def _pending_request(db: AsyncSession, request_id: uuid.UUID) -> NumberRequest:
    request = (
        await db.execute(
            select(NumberRequest).where(NumberRequest.id == request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if request is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if request.status != platform_numbers.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This request is already {request.status}.")
    return request


async def _tenant(db: AsyncSession, tenant_id: uuid.UUID) -> Tenant:
    tenant = await db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    return tenant


@router.post("/number-requests/{request_id}/assign", response_model=AdminNumberRequestRow)
async def assign_requested_number(
    request_id: uuid.UUID,
    payload: AdminAssignNumber,
    ctx: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminNumberRequestRow:
    request = await _pending_request(db, request_id)
    tenant = await _tenant(db, request.tenant_id)
    number = await platform_numbers.assign_number(
        db,
        tenant=tenant,
        e164=payload.e164,
        ai_agent_id=payload.ai_agent_id,
        actor_user_id=ctx.user_id,
        request_id=request.id,
    )
    await platform_numbers.resolve_assigned(db, request, number, ctx.user_id)
    e164 = number.e164_number
    await db.commit()
    await db.refresh(request)
    await platform_numbers.email_assigned(db, request, e164)
    return (await _admin_rows(db, [request]))[0]


@router.post("/number-requests/{request_id}/decline", response_model=AdminNumberRequestRow)
async def decline_number_request(
    request_id: uuid.UUID,
    payload: AdminDeclineRequest | None = None,
    ctx: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> AdminNumberRequestRow:
    request = await _pending_request(db, request_id)
    note = ((payload.admin_note if payload else None) or "").strip() or None
    request.status = platform_numbers.DECLINED
    request.admin_note = note
    request.resolved_by_user_id = ctx.user_id
    request.resolved_at = datetime.now(UTC)
    await log_audit_event(
        db,
        tenant_id=request.tenant_id,
        actor_user_id=ctx.user_id,
        action="phone_number.request_declined",
        resource_type="number_request",
        resource_id=request.id,
        extra={"admin_note": note, "by_platform_admin": True},
    )
    await db.commit()
    await db.refresh(request)
    await platform_numbers.email_declined(db, request)
    return (await _admin_rows(db, [request]))[0]


@router.post(
    "/tenants/{tenant_id}/numbers",
    response_model=PhoneNumberRead,
    status_code=status.HTTP_201_CREATED,
)
async def assign_number_to_tenant(
    tenant_id: uuid.UUID,
    payload: AdminAssignNumber,
    ctx: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> PhoneNumber:
    """Assigns one of the platform's ExoPhones to a workspace without a request."""
    tenant = await _tenant(db, tenant_id)
    number = await platform_numbers.assign_number(
        db,
        tenant=tenant,
        e164=payload.e164,
        ai_agent_id=payload.ai_agent_id,
        actor_user_id=ctx.user_id,
    )
    await db.commit()
    await db.refresh(number)
    return number


@router.delete("/numbers/{phone_number_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unassign_number(
    phone_number_id: uuid.UUID,
    ctx: RequestContext = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Takes a platform-owned number back from its workspace; it becomes free to assign again.
    A workspace's own number is not the platform's to remove (404)."""
    number = await db.get(PhoneNumber, phone_number_id)
    if number is None or not number.platform_owned:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No platform number with this id")
    await log_audit_event(
        db,
        tenant_id=number.tenant_id,
        actor_user_id=ctx.user_id,
        action="phone_number.platform_unassigned",
        resource_type="phone_number",
        resource_id=number.id,
        extra={"e164": number.e164_number, "by_platform_admin": True},
    )
    await db.delete(number)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
