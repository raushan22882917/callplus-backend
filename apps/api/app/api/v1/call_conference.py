"""A call's conference room, for the dashboard: who is in it, and the supervisor's
controls (mute, hold, remove, listen in, join, end). See app/services/vobiz_conference.py."""

import uuid
from typing import Literal

from app.core.audit import log_audit_event
from app.core.deps import RequestContext, get_db, require_permission
from app.core.permissions import Permissions
from app.core.repository import TenantScopedRepository
from app.services import vobiz
from app.services import vobiz_conference as conference
from app.services.call_finalize import TERMINAL_CALL_STATUSES
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Call, CallEvent

router = APIRouter(prefix="/calls", tags=["calls"])


class _Calls(TenantScopedRepository[Call]):
    model = Call


class RoomMember(BaseModel):
    member_id: str
    role: str  # caller | agent | listen | join | "" (unknown)
    number: str
    muted: bool
    on_hold: bool
    seconds_in_call: int | None = None


class Room(BaseModel):
    active: bool
    members: list[RoomMember] = Field(default_factory=list)
    seconds_running: int | None = None


class JoinRequest(BaseModel):
    phone_number: str = Field(..., min_length=6, max_length=32)
    # listen: hear everything, nobody hears you. join: talk to everyone.
    mode: Literal["listen", "join"] = "listen"


MemberAction = Literal["mute", "unmute", "hold", "unhold", "remove"]


async def _call_and_creds(db: AsyncSession, ctx: RequestContext, call_id: uuid.UUID) -> tuple[Call, dict]:
    call = await _Calls(db, ctx.tenant_id).get(call_id)
    creds = await conference.credentials_for_call(db, call)
    if creds is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Conference controls work on calls made through Vobiz.",
        )
    return call, creds


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _bool(value) -> bool:
    return value is True or str(value).lower() == "true"


@router.get("/{call_id}/conference", response_model=Room)
async def get_room(
    call_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_READ)),
    db: AsyncSession = Depends(get_db),
) -> Room:
    call = await _Calls(db, ctx.tenant_id).get(call_id)
    creds = await conference.credentials_for_call(db, call)
    if creds is None or call.status in TERMINAL_CALL_STATUSES:
        return Room(active=False)
    try:
        live = await conference.room(creds, call.id)
    except conference.ConferenceError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    if live is None:
        return Room(active=False)
    roles = await conference.member_roles(db, call)
    members = [
        RoomMember(
            member_id=str(m.get("member_id") or ""),
            role=roles.get(str(m.get("member_id") or ""), ""),
            number=vobiz.to_e164(str(m.get("from") or "")),
            muted=_bool(m.get("muted")),
            on_hold=_bool(m.get("deaf")),
            seconds_in_call=_int(m.get("join_time")),
        )
        for m in live.get("members") or []
        if isinstance(m, dict)
    ]
    return Room(active=True, members=members, seconds_running=_int(live.get("conference_run_time")))


@router.post("/{call_id}/conference/members/{member_id}/{action}", status_code=status.HTTP_204_NO_CONTENT)
async def act_on_member(
    call_id: uuid.UUID,
    member_id: str,
    action: MemberAction,
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> None:
    if not member_id.isdigit():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown member")
    call, creds = await _call_and_creds(db, ctx, call_id)
    try:
        await conference.member_action(creds, call.id, member_id, action)
    except conference.ConferenceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action=f"call.conference.{action}",
        resource_type="call",
        resource_id=call.id,
        extra={"member_id": member_id},
    )
    await db.commit()


@router.post("/{call_id}/conference/join", status_code=status.HTTP_202_ACCEPTED)
async def join_room(
    call_id: uuid.UUID,
    payload: JoinRequest,
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Rings the supervisor's phone; answering puts them in the room, muted or not."""
    call, creds = await _call_and_creds(db, ctx, call_id)
    if call.status in TERMINAL_CALL_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, "This call has already ended.")
    number = vobiz.to_e164(payload.phone_number)
    if not number:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter a phone number to ring.")
    role = conference.LISTEN if payload.mode == "listen" else conference.JOIN
    try:
        request_id = await conference.dial_into_room(creds, call, number, role)
    except conference.ConferenceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    db.add(
        CallEvent(
            tenant_id=call.tenant_id,
            call_id=call.id,
            type=conference.DIAL_EVENT,
            payload={"to": number, "role": role, "request_uuid": request_id, "by": str(ctx.user_id)},
        )
    )
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action=f"call.conference.{payload.mode}",
        resource_type="call",
        resource_id=call.id,
        extra={"phone_number": number},
    )
    await db.commit()
    return {"ringing": number, "mode": payload.mode}


@router.delete("/{call_id}/conference", status_code=status.HTTP_204_NO_CONTENT)
async def end_room(
    call_id: uuid.UUID,
    ctx: RequestContext = Depends(require_permission(Permissions.CALLS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Ends the call for everyone in the room."""
    call, creds = await _call_and_creds(db, ctx, call_id)
    try:
        await conference.end_room(creds, call.id)
    except conference.ConferenceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action="call.conference.end",
        resource_type="call",
        resource_id=call.id,
    )
    await db.commit()
