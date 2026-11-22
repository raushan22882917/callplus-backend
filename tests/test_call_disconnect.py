"""A caller hanging up must end the call exactly once, and a call nobody ended must not stay live."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from app.services import call_finalize, call_reaper
from httpx import AsyncClient
from sqlalchemy import func, select

from packages.database.models import Call, CallDirection, CallEvent, CallStatus, Tenant
from packages.database.session import session_scope


async def _tenant(client: AsyncClient, slug: str) -> uuid.UUID:
    resp = await client.post(
        "/api/v1/auth/signup",
        json={"company_name": f"{slug} co", "tenant_slug": slug, "full_name": "Owner", "email": f"o@{slug}.com", "password": "supersecret1"},
    )
    assert resp.status_code == 201, resp.text
    async with session_scope() as db:
        return (await db.execute(select(Tenant.id).where(Tenant.slug == slug))).scalar_one()


async def _call(tenant_id, *, status, age_minutes, sid="CA123", started=True) -> Call:
    created = datetime.now(UTC) - timedelta(minutes=age_minutes)
    async with session_scope() as db:
        call = Call(
            tenant_id=tenant_id,
            direction=CallDirection.INBOUND,
            status=status,
            provider_call_sid=sid,
            created_at=created,
            started_at=created if started else None,
        )
        db.add(call)
        await db.commit()
        return call


async def _ended_events(call_id) -> int:
    async with session_scope() as db:
        return (
            await db.execute(select(func.count()).select_from(CallEvent).where(CallEvent.call_id == call_id, CallEvent.type == "CALL_ENDED"))
        ).scalar_one()


async def test_two_hangup_signals_at_once_finalize_the_call_only_once(client: AsyncClient):
    tenant_id = await _tenant(client, "hangup-race")
    call = await _call(tenant_id, status=CallStatus.IN_PROGRESS, age_minutes=2)

    both_loaded = asyncio.Barrier(2)  # both requests have read the call as live before either finishes it

    async def signal() -> bool:
        async with session_scope() as db:  # each signal arrives in its own request/session
            live = await db.get(Call, call.id)
            await both_loaded.wait()
            return await call_finalize.finalize_call(db, live, status=CallStatus.COMPLETED)

    results = await asyncio.gather(signal(), signal())
    assert sorted(results) == [False, True]
    assert await _ended_events(call.id) == 1


async def _reap():
    async with session_scope() as db:
        return await call_reaper.reap_stuck_calls(db)


async def _status(call_id) -> Call:
    async with session_scope() as db:
        return await db.get(Call, call_id)


async def test_an_overdue_call_is_closed_by_age(client: AsyncClient):
    tenant_id = await _tenant(client, "reap-done")
    call = await _call(tenant_id, status=CallStatus.IN_PROGRESS, age_minutes=60, sid="ex-done")
    result = await _reap()
    assert (result.checked, result.finalized, result.still_live) == (1, 1, 1)
    row = await _status(call.id)
    assert row.status == CallStatus.COMPLETED and row.ended_at is not None


def test_exotel_callback_token_does_not_follow_the_login_key(monkeypatch):
    from app.core.config import get_settings
    from app.services import exotel

    monkeypatch.setattr(get_settings(), "exotel_webhook_secret", "exotel-callback-secret-value")
    monkeypatch.setattr(get_settings(), "jwt_secret_key", "a-different-login-secret-value-32")
    call_id = uuid.uuid4()
    token = exotel._status_token(call_id)
    monkeypatch.setattr(get_settings(), "jwt_secret_key", "changed-login-secret-value-here")
    assert exotel.status_token_ok(call_id, token)
    monkeypatch.setattr(get_settings(), "exotel_webhook_secret", "other-exotel-secret-value-xx")
    assert exotel.status_token_ok(call_id, token) is False


async def test_recent_calls_are_left_alone(client: AsyncClient):
    tenant_id = await _tenant(client, "reap-recent")
    live = await _call(tenant_id, status=CallStatus.IN_PROGRESS, age_minutes=4, sid="ex-live")
    ringing = await _call(tenant_id, status=CallStatus.RINGING, age_minutes=1, sid="ex-ring", started=False)
    assert (await _reap()).checked == 0
    assert (await _status(live.id)).status == CallStatus.IN_PROGRESS
    assert (await _status(ringing.id)).status == CallStatus.RINGING


async def test_a_call_within_its_agent_limit_is_left_alone(client: AsyncClient):
    tenant_id = await _tenant(client, "reap-within")
    call = await _call(tenant_id, status=CallStatus.IN_PROGRESS, age_minutes=20, sid="ex-within")
    assert (await _reap()).finalized == 0
    assert (await _status(call.id)).status == CallStatus.IN_PROGRESS


async def test_an_overdue_call_is_closed_by_whether_it_ever_started(client: AsyncClient):
    tenant_id = await _tenant(client, "reap-unknown")
    talked = await _call(tenant_id, status=CallStatus.IN_PROGRESS, age_minutes=90, sid="ex-a")
    never = await _call(tenant_id, status=CallStatus.RINGING, age_minutes=20, sid="ex-b", started=False)
    await _reap()
    assert (await _status(talked.id)).status == CallStatus.COMPLETED
    assert (await _status(never.id)).status == CallStatus.FAILED
