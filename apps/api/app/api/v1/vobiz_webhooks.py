"""Vobiz webhooks:
- `POST /webhooks/telephony/vobiz/answer`: returns VobizXML `<Stream>` for outbound or inbound calls.
- `POST /webhooks/telephony/vobiz/status`: hangup/status callback for outbound calls.
- `POST /webhooks/telephony/vobiz/conference/{call_id}/join|hold|events`: the call's conference
  room (see app/services/vobiz_conference.py).
"""

import json
import uuid

from app.core.deps import get_db
from app.services import vobiz
from app.services import vobiz_conference as conference
from app.services.call_finalize import TERMINAL_CALL_STATUSES, finalize_call
from app.services.channels_voice import record_missed_call
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import PlainTextResponse

from packages.database.models import Call, CallEvent, CallStatus

router = APIRouter(prefix="/webhooks/telephony/vobiz", tags=["telephony-webhooks"])

_HANGUP = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'

_VOBIZ_STATUS_MAP = {
    "completed": CallStatus.COMPLETED,
    "normal_clearing": CallStatus.COMPLETED,
    "busy": CallStatus.FAILED,
    "user_busy": CallStatus.FAILED,
    "failed": CallStatus.FAILED,
    "no-answer": CallStatus.NO_ANSWER,
    "no_answer": CallStatus.NO_ANSWER,
    "cancel": CallStatus.FAILED,
    "canceled": CallStatus.FAILED,
}


async def _payload(request: Request) -> dict:
    body = await request.body()
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return dict((await request.form()).items())


@router.post("/answer")
async def answer_webhook(
    request: Request,
    call_id: uuid.UUID | None = Query(None),
    t: str = Query(""),
    k: str = Query(""),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Returns VobizXML <Stream> connecting the call to our realtime gateway (/ws/vobiz)."""
    data = await _payload(request)
    from_num = vobiz.to_e164(str(data.get("From") or data.get("from") or ""))
    to_num = vobiz.to_e164(str(data.get("To") or data.get("to") or ""))

    stream_key = k
    if call_id is not None:
        if not vobiz.status_token_ok(call_id, t):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid callback")
        call = await db.get(Call, call_id)
        if call is None:
            return Response(content=_HANGUP, media_type="application/xml")
        from_num = from_num or (call.from_number or "")
        to_num = to_num or (call.to_number or "")
        if not stream_key:
            # Use platform stream key if platform-owned; otherwise require ?k= on inbound.
            stream_key = (vobiz.platform_credentials() or {}).get("stream_key", "")
    elif not stream_key:
        # An inbound call must come through an Answer URL that carries its stream key
        # (?k=...): the workspace's own, or the platform's for platform numbers. Without one
        # the caller has not shown it knows any key, so it gets a hang-up, never a key.
        return Response(content=_HANGUP, media_type="application/xml")

    if not stream_key:
        return Response(content=_HANGUP, media_type="application/xml")

    ws_url = vobiz.stream_url(stream_key, from_number=from_num, to_number=to_num)
    return Response(content=vobiz.answer_xml(ws_url), media_type="application/xml")


@router.post("/status")
async def status_callback(
    request: Request,
    call_id: uuid.UUID = Query(...),
    t: str = Query(""),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    if not vobiz.status_token_ok(call_id, t):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid callback")
    call = await db.get(Call, call_id)
    if call is None:
        return PlainTextResponse("")
    data = await _payload(request)
    reported = str(
        data.get("CallStatus")
        or data.get("Status")
        or data.get("HangupCause")
        or ""
    ).lower()
    new_status = _VOBIZ_STATUS_MAP.get(reported)
    if new_status is not None and call.status not in TERMINAL_CALL_STATUSES:
        duration = str(data.get("Duration") or data.get("BillDuration") or "")
        finalized = await finalize_call(
            db,
            call,
            status=new_status,
            reason=f"vobiz_reported_{reported}",
            duration_seconds=int(duration) if duration.isdigit() else None,
        )
        if finalized:
            await record_missed_call(db, call, reported)
    return PlainTextResponse("")


# ------------------------------------------------------------------ conference rooms


def _xml(body: str) -> Response:
    return Response(content=body, media_type="application/xml")


async def _room_call(db: AsyncSession, call_id: uuid.UUID, t: str) -> Call | None:
    if not vobiz.status_token_ok(call_id, t):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid callback")
    return await db.get(Call, call_id)


@router.post("/conference/{call_id}/join")
async def conference_join(
    call_id: uuid.UUID,
    role: str = Query(...),
    t: str = Query(""),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """XML that puts the answering leg into the call's room in its role."""
    call = await _room_call(db, call_id, t)
    if call is None or role not in conference.ROLES:
        return _xml(conference.hangup_xml())
    if role != conference.CALLER:
        if call.status in TERMINAL_CALL_STATUSES or await conference.caller_left(db, call):
            return _xml(conference.hangup_xml("Sorry, the caller has already hung up."))
        if role == conference.AGENT and await conference.agent_answered(db, call):
            return _xml(conference.hangup_xml("Thanks, a colleague has already taken this call."))
    return _xml(conference.conference_xml(call_id, role))


@router.post("/conference/{call_id}/hold")
async def conference_hold(
    call_id: uuid.UUID, t: str = Query(""), db: AsyncSession = Depends(get_db)
) -> Response:
    """What a caller hears while waiting in the room for a person."""
    await _room_call(db, call_id, t)
    return _xml(conference.hold_xml())


@router.post("/conference/{call_id}/events")
async def conference_events(
    request: Request,
    call_id: uuid.UUID,
    role: str = Query(""),
    t: str = Query(""),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    """Someone entered or left the room. Kept as call events: they say who each room member
    is, and the call ends when the caller leaves."""
    call = await _room_call(db, call_id, t)
    if call is None:
        return PlainTextResponse("")
    data = await _payload(request)
    action = str(data.get("ConferenceAction") or "").lower()
    if action not in ("enter", "exit"):
        return PlainTextResponse("")
    db.add(
        CallEvent(
            tenant_id=call.tenant_id,
            call_id=call.id,
            type=conference.ENTER_EVENT if action == "enter" else conference.EXIT_EVENT,
            payload={
                "role": role if role in conference.ROLES else "",
                "member_id": str(data.get("ConferenceMemberID") or ""),
                "call_uuid": str(data.get("CallUUID") or ""),
                "from": vobiz.to_e164(str(data.get("From") or "")),
            },
        )
    )
    await db.commit()
    if action == "exit" and role == conference.CALLER and call.status not in TERMINAL_CALL_STATUSES:
        await finalize_call(db, call, status=CallStatus.COMPLETED, reason="caller_left_conference")
    return PlainTextResponse("")
