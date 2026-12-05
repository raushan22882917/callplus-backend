"""Tests for Vobiz telephony: connecting an account, Answer XML, internal start, and outbound calls."""

import uuid

import pytest
from app.core.config import get_settings
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, PhoneNumber, Wallet


async def _signup(client: AsyncClient, *, slug: str, email: str) -> dict:
    resp = await client.post(
        "/api/v1/auth/signup",
        json={
            "company_name": f"Co {slug}",
            "tenant_slug": slug,
            "email": email,
            "password": "StrongPassword123!",
            "full_name": "Owner",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _auth(tokens: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.mark.asyncio
async def test_vobiz_connect_and_answer_xml(client: AsyncClient, db_session: AsyncSession) -> None:
    tokens = await _signup(client, slug="vb-co", email="o@vbco.com")
    resp = await client.post(
        "/api/v1/integrations/vobiz",
        headers=_auth(tokens),
        json={"auth_id": "MA_TEST123", "auth_token": "tok_secret"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert "/ws/vobiz?k=" in data["stream_url"]
    assert "/api/v1/webhooks/telephony/vobiz/answer?k=" in data["answer_url"]
    stream_key = data["answer_url"].split("k=")[1]

    # Answer webhook returns VobizXML <Stream>
    ans = await client.post(
        f"/api/v1/webhooks/telephony/vobiz/answer?k={stream_key}",
        data={"From": "+919876543210", "To": "+918071111111"},
    )
    assert ans.status_code == 200
    assert ans.headers["content-type"].startswith("application/xml")
    assert "<Stream bidirectional=\"true\" keepCallAlive=\"true\" contentType=\"audio/x-mulaw;rate=8000\">" in ans.text
    assert "/ws/vobiz?" in ans.text

    # Setup an AI agent + Vobiz number and verify /internal/vobiz/start accepts the call
    me = (await client.get("/api/v1/tenants/me", headers=_auth(tokens))).json()
    tenant_id = uuid.UUID(me["id"])
    # Calls need money in the wallet (ensure_call_balance).
    db_session.add(Wallet(tenant_id=tenant_id, balance_paise=100000, inbound_rate_paise=500, outbound_rate_paise=900))
    agent = AIAgent(tenant_id=tenant_id, name="Vobiz Agent", system_prompt="Hello")
    db_session.add(agent)
    await db_session.flush()
    db_session.add(
        PhoneNumber(
            tenant_id=tenant_id,
            e164_number="+918071111111",
            provider="vobiz",
            ai_agent_id=agent.id,
        )
    )
    await db_session.commit()

    internal = await client.post(
        "/api/v1/internal/vobiz/start",
        headers={"X-Internal-Token": get_settings().internal_service_token},
        json={
            "stream_key": stream_key,
            "call_id": "vb-call-uuid-1",
            "from": "+919876543210",
            "to": "+918071111111",
        },
    )
    assert internal.status_code == 200, internal.text
    assert internal.json()["tenant_id"] == str(tenant_id)
