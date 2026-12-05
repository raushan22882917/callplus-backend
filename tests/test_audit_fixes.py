"""Regression tests for the critical findings of the December 2026 audit (docs/AUDIT-2026-12-04.md)."""

import uuid
from datetime import UTC, datetime

import pytest
from app.core.config import get_settings
from app.services import wallet
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, Call, CallDirection, CallStatus, PhoneNumber, Wallet, WalletTopup
from packages.database.rls import _enable
from tests.test_call_control import _auth, _signup


async def _tenant_id(client: AsyncClient, tokens: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/api/v1/tenants/me", headers=_auth(tokens))).json()["id"])


# ---- 1. invoice numbers are one series across every workspace ---------------------------


@pytest.mark.asyncio
async def test_invoice_numbers_do_not_collide_under_row_level_security(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    first = await _tenant_id(client, await _signup(client, slug="inv-a", email="o@inva.com"))
    second = await _tenant_id(client, await _signup(client, slug="inv-b", email="o@invb.com"))
    prefix = f"CP/{wallet.financial_year(datetime.now(UTC))}/"
    db_session.add(
        WalletTopup(
            tenant_id=first,
            provider="razorpay",
            provider_order_id=f"order_{uuid.uuid4().hex[:12]}",
            status="paid",
            amount_paise=10000,
            total_paise=11800,
            inbound_rate_paise=500,
            outbound_rate_paise=900,
            invoice_number=f"{prefix}000001",
        )
    )
    await db_session.commit()

    # Run as production does: a normal role (row-level security applies), scoped to the
    # second workspace, which cannot see the first workspace's invoice.
    await db_session.execute(
        text(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rls_probe') "
            "THEN CREATE ROLE rls_probe NOLOGIN; END IF; END $$"
        )
    )
    await db_session.execute(text("GRANT SELECT ON wallet_topups TO rls_probe"))
    # The suite may run without row-level security; switch it on for this table, in this
    # transaction only (the rollback at the end undoes it).
    await db_session.run_sync(
        lambda session: _enable(session.connection(), "wallet_topups", "tenant_id", nullable_rows_readable=True)
    )
    await db_session.execute(text("SET LOCAL ROLE rls_probe"))
    await db_session.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(second)}
    )
    seen = (await db_session.execute(select(WalletTopup.id))).scalars().all()
    assert seen == []  # row-level security is really on for this query

    number = await wallet.next_in_series(db_session, WalletTopup.invoice_number, prefix)
    assert number == f"{prefix}000002"
    scope = (await db_session.execute(text("SELECT current_setting('app.tenant_id', true)"))).scalar_one()
    assert scope == str(second)  # the workspace scope is put back afterwards
    await db_session.rollback()


# ---- 2. an admin cannot make themselves owner ---------------------------------------------


@pytest.mark.asyncio
async def test_admin_cannot_become_owner_or_touch_the_owner(client: AsyncClient) -> None:
    owner = await _signup(client, slug="esc-own", email="owner@escown.com")
    invited = await client.post(
        "/api/v1/users/invite",
        headers=_auth(owner),
        json={"email": "admin@escown.com", "full_name": "Admin", "role_name": "ADMIN"},
    )
    assert invited.status_code == 201, invited.text
    admin = (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "admin@escown.com", "password": invited.json()["temporary_password"]},
        )
    ).json()["tokens"]

    members = (await client.get("/api/v1/users", headers=_auth(owner))).json()
    mine = next(m for m in members if m["email"] == "admin@escown.com")["membership_id"]
    owners = next(m for m in members if m["email"] == "owner@escown.com")["membership_id"]

    promote = await client.patch(f"/api/v1/users/{mine}", headers=_auth(admin), json={"role_name": "OWNER"})
    assert promote.status_code == 403
    invite_owner = await client.post(
        "/api/v1/users/invite",
        headers=_auth(admin),
        json={"email": "friend@escown.com", "full_name": "Friend", "role_name": "OWNER"},
    )
    assert invite_owner.status_code == 403
    suspend = await client.patch(f"/api/v1/users/{owners}", headers=_auth(admin), json={"status": "disabled"})
    assert suspend.status_code == 403

    # The owner still can.
    ok = await client.patch(f"/api/v1/users/{mine}", headers=_auth(owner), json={"role_name": "OWNER"})
    assert ok.status_code == 200, ok.text


# ---- 3. the Vobiz answer webhook never hands out a key ------------------------------------


@pytest.mark.asyncio
async def test_unsigned_vobiz_answer_hangs_up_without_a_key(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "vobiz_platform_stream_key", "platform-key-for-tests-123456")
    tenant = await _tenant_id(client, await _signup(client, slug="vb-leak", email="o@vbleak.com"))
    db_session.add(PhoneNumber(tenant_id=tenant, e164_number="+918072222222", provider="vobiz", platform_owned=True))
    await db_session.commit()

    resp = await client.post(
        "/api/v1/webhooks/telephony/vobiz/answer",
        data={"From": "+919000000000", "To": "+918072222222"},
    )
    assert resp.status_code == 200
    assert "<Hangup/>" in resp.text
    assert "platform-key-for-tests-123456" not in resp.text
    assert "<Stream" not in resp.text


# ---- 4. Vobiz calls are billed from when they connect ------------------------------------


@pytest.mark.asyncio
async def test_vobiz_calls_get_a_start_time_and_finished_calls_stay_finished(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    tokens = await _signup(client, slug="vb-bill", email="o@vbbill.com")
    connected = await client.post(
        "/api/v1/integrations/vobiz",
        headers=_auth(tokens),
        json={"auth_id": "MA_TEST123", "auth_token": "tok_secret"},
    )
    assert connected.status_code == 201, connected.text
    key = connected.json()["answer_url"].split("k=")[1]
    tenant = await _tenant_id(client, tokens)
    db_session.add(Wallet(tenant_id=tenant, balance_paise=100000, inbound_rate_paise=500, outbound_rate_paise=900))
    agent = AIAgent(tenant_id=tenant, name="Biller", system_prompt="Hi")
    db_session.add(agent)
    await db_session.flush()
    db_session.add(PhoneNumber(tenant_id=tenant, e164_number="+918073333333", provider="vobiz", ai_agent_id=agent.id))
    outbound = Call(
        tenant_id=tenant,
        ai_agent_id=agent.id,
        direction=CallDirection.OUTBOUND,
        status=CallStatus.RINGING,
        from_number="+918073333333",
        to_number="+919811111111",
        provider_call_sid="vb-out-1",
    )
    db_session.add(outbound)
    await db_session.commit()
    headers = {"X-Internal-Token": get_settings().internal_service_token}

    inbound = await client.post(
        "/api/v1/internal/vobiz/start",
        headers=headers,
        json={"stream_key": key, "call_id": "vb-in-1", "from": "+919822222222", "to": "+918073333333"},
    )
    assert inbound.status_code == 200, inbound.text
    answered = await client.post(
        "/api/v1/internal/vobiz/start",
        headers=headers,
        json={"stream_key": key, "call_id": "vb-out-1", "from": "+918073333333", "to": "+919811111111"},
    )
    assert answered.status_code == 200, answered.text

    db_session.expire_all()
    for call_id in (inbound.json()["call_id"], answered.json()["call_id"]):
        call = await db_session.get(Call, uuid.UUID(call_id))
        assert call is not None and call.started_at is not None
        assert call.status == CallStatus.IN_PROGRESS

    call = await db_session.get(Call, uuid.UUID(answered.json()["call_id"]))
    call.status = CallStatus.COMPLETED
    await db_session.commit()
    replay = await client.post(
        "/api/v1/internal/vobiz/start",
        headers=headers,
        json={"stream_key": key, "call_id": "vb-out-1", "from": "+918073333333", "to": "+919811111111"},
    )
    assert replay.status_code == 409


# ---- demo-number caps can be switched off while testing --------------------------------


def test_demo_caps_follow_the_setting(monkeypatch) -> None:
    from app.services import vobiz

    settings = get_settings()
    demo = settings.demo_test_number
    monkeypatch.setattr(settings, "demo_test_limits_enabled", True)
    assert vobiz.is_demo_number("+919000000000", demo)
    monkeypatch.setattr(settings, "demo_test_limits_enabled", False)
    assert not vobiz.is_demo_number("+919000000000", demo)
