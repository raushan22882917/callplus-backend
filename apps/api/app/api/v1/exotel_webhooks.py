"""Exotel's status callback for outbound calls we placed through it (app/services/exotel.py).

It only finalizes calls that never reached the realtime gateway (no answer, busy, failed); a call
that connected is ended by the gateway's /end. An unanswered inbound call is kept as a missed
call. Exotel does not sign callbacks, so the URL carries a token issued for that one call.
"""

import json
import uuid

from app.core.deps import get_db
from app.services import exotel
from app.services.call_finalize import TERMINAL_CALL_STATUSES, finalize_call
from app.services.channels_voice import record_missed_call
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import PlainTextResponse

from packages.database.models import Call, CallStatus, Tenant

router = APIRouter(prefix="/webhooks/telephony/exotel", tags=["telephony-webhooks"])

_EXOTEL_STATUS_MAP = {
    "completed": CallStatus.COMPLETED,
    "busy": CallStatus.FAILED,
    "failed": CallStatus.FAILED,
    "no-answer": CallStatus.NO_ANSWER,
    "canceled": CallStatus.FAILED,
}


async def _payload(request: Request) -> dict:
    """We ask for JSON, but accept a form too: Exotel's older callbacks post one."""
    body = await request.body()
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return dict((await request.form()).items())


@router.post("/status")
async def status_callback(
    request: Request,
    call_id: uuid.UUID = Query(...),
    t: str = Query(""),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    if not exotel.status_token_ok(call_id, t):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid callback")
    call = await db.get(Call, call_id)
    if call is None:
        return PlainTextResponse("")
    data = await _payload(request)
    reported = str(data.get("Status") or data.get("CallStatus") or "")
    recording = str(data.get("RecordingUrl") or "")
    if recording and not call.recording_url and exotel.is_recording_url(recording):
        tenant = await db.get(Tenant, call.tenant_id)
        if tenant is not None and tenant.call_recording_enabled:
            call.recording_url = recording[:512]
            await db.commit()
    new_status = _EXOTEL_STATUS_MAP.get(reported)
    if new_status is not None and call.status not in TERMINAL_CALL_STATUSES:
        duration = str(data.get("ConversationDuration") or data.get("Duration") or "")
        finalized = await finalize_call(
            db,
            call,
            status=new_status,
            reason=f"exotel_reported_{reported}",
            duration_seconds=int(duration) if duration.isdigit() else None,
        )
        if finalized:
            await record_missed_call(db, call, reported)
    return PlainTextResponse("")
