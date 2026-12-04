"""Vobiz webhooks:
- `POST /webhooks/telephony/vobiz/answer`: returns VobizXML `<Stream>` for outbound or inbound calls.
- `POST /webhooks/telephony/vobiz/status`: hangup/status callback for outbound calls.
"""

import json
import uuid

from app.core.deps import get_db
from app.services import vobiz
from app.services.call_finalize import TERMINAL_CALL_STATUSES, finalize_call
from app.services.channels_voice import record_missed_call
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import PlainTextResponse

from packages.database.models import Call, CallStatus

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
