"""Human agent workspace: agent presence/profiles, routing configuration
(business hours, holidays), the call handoff package and the supervisor live
board."""

import logging
import uuid
from datetime import UTC, datetime

from app.core.deps import RequestContext, get_db, require_permission
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.permissions import Permissions
from app.schemas.workspace import (
    AgentProfileRead,
    AgentProfileUpdate,
    AgentWithUser,
    BusinessHoursPayload,
    HandoffPackage,
    HolidayCreate,
    HolidayRead,
    LiveBoard,
    RoutingPreview,
    RoutingTargetRead,
    StatusUpdate,
)
from app.services.call_analysis import analyze_call
from app.services.routing import active_call_counts, pick_targets
from app.services.workspace import (
    build_handoff_package,
    build_live_board,
)
from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    Call,
    MembershipStatus,
    TenantUser,
    User,
)
from packages.database.models.workspace import (
    AgentProfile,
    BusinessHours,
    Holiday,
    HumanAgentStatus,
)

router = APIRouter(prefix="/workspace", tags=["workspace"])
logger = logging.getLogger(__name__)


class BadRequestError(AppError):
    status_code = 400
    detail = "Bad request"


class SummaryUnavailableError(AppError):
    status_code = 503
    detail = "The AI summary could not be generated right now; try again shortly"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


async def _load_call(db: AsyncSession, ctx: RequestContext, call_id: uuid.UUID) -> Call:
    call = (
        await db.execute(select(Call).where(Call.id == call_id, Call.tenant_id == ctx.tenant_id))
    ).scalar_one_or_none()
    if call is None:
        raise NotFoundError("Call not found")
    return call


async def _get_or_create_profile(
    db: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> AgentProfile:
    profile = (
        await db.execute(
            select(AgentProfile).where(
                AgentProfile.tenant_id == tenant_id, AgentProfile.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if profile is None:
        profile = AgentProfile(
            tenant_id=tenant_id,
            user_id=user_id,
            status=HumanAgentStatus.OFFLINE,
            skills=[],
            languages=[],
            departments=[],
            is_vip_handler=False,
            max_concurrent=1,
        )
        db.add(profile)
        await db.flush()
    return profile


# --------------------------------------------------------------------------
# agent profiles and presence
# --------------------------------------------------------------------------


@router.get("/me", response_model=AgentProfileRead)
async def get_my_profile(
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> AgentProfile:
    profile = await _get_or_create_profile(db, ctx.tenant_id, ctx.user_id)
    await db.commit()
    await db.refresh(profile)
    return profile


@router.put("/me/status", response_model=AgentProfileRead)
async def set_my_status(
    payload: StatusUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.CONVERSATIONS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AgentProfile:
    profile = await _get_or_create_profile(db, ctx.tenant_id, ctx.user_id)
    if payload.phone_number:
        profile.phone_number = payload.phone_number
    if payload.status == HumanAgentStatus.AVAILABLE and not profile.phone_number:
        raise BadRequestError("Add a phone number before going available — calls ring that number")
    if profile.status != payload.status:
        profile.status = payload.status
        profile.status_changed_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(profile)
    return profile


@router.get("/agents", response_model=list[AgentWithUser])
async def list_agents(
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[AgentWithUser]:
    members = (
        await db.execute(
            select(User)
            .join(TenantUser, TenantUser.user_id == User.id)
            .where(
                TenantUser.tenant_id == ctx.tenant_id,
                TenantUser.status == MembershipStatus.ACTIVE,
            )
            .order_by(User.full_name)
        )
    ).scalars().all()
    profiles = {
        p.user_id: p
        for p in (
            await db.execute(select(AgentProfile).where(AgentProfile.tenant_id == ctx.tenant_id))
        ).scalars()
    }
    counts = await active_call_counts(db, ctx.tenant_id)
    out: list[AgentWithUser] = []
    for user in members:
        p = profiles.get(user.id)
        out.append(
            AgentWithUser(
                user_id=user.id,
                full_name=user.full_name,
                email=user.email,
                status=p.status if p else HumanAgentStatus.OFFLINE,
                phone_number=p.phone_number if p else None,
                skills=list(p.skills) if p else [],
                languages=list(p.languages) if p else [],
                departments=list(p.departments) if p else [],
                is_vip_handler=p.is_vip_handler if p else False,
                max_concurrent=p.max_concurrent if p else 1,
                status_changed_at=p.status_changed_at if p else None,
                active_calls=counts.get(user.id, 0),
            )
        )
    return out


@router.put("/agents/{user_id}", response_model=AgentProfileRead)
async def update_agent_profile(
    user_id: uuid.UUID,
    payload: AgentProfileUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.AGENTS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> AgentProfile:
    member = (
        await db.execute(
            select(TenantUser).where(
                TenantUser.tenant_id == ctx.tenant_id, TenantUser.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise NotFoundError("Team member not found")
    profile = await _get_or_create_profile(db, ctx.tenant_id, user_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(profile, field, value)
    await db.commit()
    await db.refresh(profile)
    return profile


# --------------------------------------------------------------------------
# routing configuration
# --------------------------------------------------------------------------


@router.get("/business-hours", response_model=BusinessHoursPayload)
async def get_business_hours(
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> BusinessHoursPayload:
    row = (
        await db.execute(select(BusinessHours).where(BusinessHours.tenant_id == ctx.tenant_id))
    ).scalar_one_or_none()
    if row is None:
        return BusinessHoursPayload()
    return BusinessHoursPayload(
        timezone=row.timezone,
        windows=row.windows,
        fallback_action=row.fallback_action,
        fallback_message=row.fallback_message,
    )


@router.put("/business-hours", response_model=BusinessHoursPayload)
async def put_business_hours(
    payload: BusinessHoursPayload,
    ctx: RequestContext = Depends(require_permission(Permissions.SETTINGS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> BusinessHoursPayload:
    row = (
        await db.execute(select(BusinessHours).where(BusinessHours.tenant_id == ctx.tenant_id))
    ).scalar_one_or_none()
    if row is None:
        row = BusinessHours(tenant_id=ctx.tenant_id)
        db.add(row)
    row.timezone = payload.timezone
    row.windows = [w.model_dump() for w in payload.windows]
    row.fallback_action = payload.fallback_action
    row.fallback_message = payload.fallback_message
    await db.commit()
    return payload


@router.get("/holidays", response_model=list[HolidayRead])
async def list_holidays(
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> list[Holiday]:
    return list(
        (
            await db.execute(
                select(Holiday).where(Holiday.tenant_id == ctx.tenant_id).order_by(Holiday.day)
            )
        ).scalars()
    )


@router.post("/holidays", response_model=HolidayRead, status_code=status.HTTP_201_CREATED)
async def create_holiday(
    payload: HolidayCreate,
    ctx: RequestContext = Depends(require_permission(Permissions.SETTINGS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> Holiday:
    existing = (
        await db.execute(
            select(Holiday).where(Holiday.tenant_id == ctx.tenant_id, Holiday.day == payload.day)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("That date is already a holiday")
    holiday = Holiday(tenant_id=ctx.tenant_id, day=payload.day, name=payload.name)
    db.add(holiday)
    await db.commit()
    await db.refresh(holiday)
    return holiday


@router.delete("/holidays/{holiday_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_holiday(
    holiday_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.SETTINGS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> None:
    holiday = (
        await db.execute(
            select(Holiday).where(Holiday.id == holiday_id, Holiday.tenant_id == ctx.tenant_id)
        )
    ).scalar_one_or_none()
    if holiday is None:
        raise NotFoundError("Holiday not found")
    await db.delete(holiday)
    await db.commit()


@router.get("/routing/preview", response_model=RoutingPreview)
async def preview_routing(
    language: str | None = Query(default=None, max_length=20),
    department: str | None = Query(default=None, max_length=60),
    vip: bool = False,
    issue_type: str | None = Query(default=None, max_length=60),
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> RoutingPreview:
    decision = await pick_targets(
        db, ctx.tenant_id, language=language, department=department, vip=vip, issue_type=issue_type
    )
    names = {
        u.id: u.full_name
        for u in (
            await db.execute(select(User).where(User.id.in_([t.user_id for t in decision.targets])))
        ).scalars()
    }
    return RoutingPreview(
        action=decision.action,
        reason=decision.reason,
        message=decision.message,
        targets=[
            RoutingTargetRead(
                user_id=t.user_id,
                phone_number=t.phone_number,
                score=t.score,
                full_name=names.get(t.user_id),
            )
            for t in decision.targets
        ],
    )


# --------------------------------------------------------------------------
# live board and handoff package
# --------------------------------------------------------------------------


@router.get("/live", response_model=LiveBoard)
async def live_board(
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> LiveBoard:
    return await build_live_board(db, ctx.tenant_id)


@router.get("/calls/{call_id}/handoff", response_model=HandoffPackage)
async def get_handoff_package(
    call_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> HandoffPackage:
    call = await _load_call(db, ctx, call_id)
    return await build_handoff_package(db, ctx.tenant_id, call)


@router.post("/calls/{call_id}/handoff/summarize", response_model=HandoffPackage)
async def summarize_for_handoff(
    call_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CONVERSATIONS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> HandoffPackage:
    """Generates (or refreshes) the AI summary/sentiment/intent for the call so
    far, reusing the post-call analysis pass."""
    call = await _load_call(db, ctx, call_id)
    if not await analyze_call(db, call.id):
        raise SummaryUnavailableError()
    await db.refresh(call)
    return await build_handoff_package(db, ctx.tenant_id, call)
