import uuid

from app.core.config import get_settings
from app.integrations.credentials import get_sarvam_api_key
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Tenant


async def _signup(client: AsyncClient, *, slug: str, email: str) -> dict:
    resp = await client.post(
        "/api/v1/auth/signup",
        json={
            "company_name": slug.title(),
            "tenant_slug": slug,
            "full_name": "Owner",
            "email": email,
            "password": "supersecret1",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _auth(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def test_the_platform_sarvam_key_is_used_only_when_the_platform_switches_it_on(
    db_session: AsyncSession, monkeypatch
) -> None:
    tenant = Tenant(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    db_session.add(tenant)
    await db_session.commit()

    # No platform key set and no key of its own: the workspace gets nothing, never a shared account.
    assert await get_sarvam_api_key(db_session, tenant.id) == ""
    # Setting SARVAM_API_KEY is the platform switching CallPlus's Sarvam account on for workspaces.
    monkeypatch.setattr(get_settings(), "sarvam_api_key", "platform-key")
    assert await get_sarvam_api_key(db_session, tenant.id) == "platform-key"


async def test_an_old_twilio_connection_and_number_still_list_and_can_be_removed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Twilio was removed. Workspaces that connected it keep their rows; nothing may crash on them."""
    from app.core.crypto import encrypt_secret
    from sqlalchemy import select

    from packages.database.models import (
        Integration,
        IntegrationCredential,
        IntegrationStatus,
        PhoneNumber,
    )

    tokens = await _signup(client, slug="old-twilio-co", email="owner@oldtwilio.com")
    tenant_id = (
        await db_session.execute(select(Tenant.id).where(Tenant.slug == "old-twilio-co"))
    ).scalar_one()
    integration = Integration(
        tenant_id=tenant_id,
        provider="twilio",
        status=IntegrationStatus.CONNECTED,
        config={"account_sid": "ACold"},
    )
    db_session.add(integration)
    await db_session.flush()
    db_session.add(
        IntegrationCredential(
            tenant_id=tenant_id, integration_id=integration.id, encrypted_secret=encrypt_secret("tok")
        )
    )
    db_session.add(PhoneNumber(tenant_id=tenant_id, e164_number="+15550001111", provider="twilio"))
    await db_session.commit()

    listed = await client.get("/api/v1/integrations", headers=_auth(tokens))
    assert listed.status_code == 200 and [i["provider"] for i in listed.json()] == ["twilio"]
    numbers = await client.get("/api/v1/phone-numbers", headers=_auth(tokens))
    assert numbers.status_code == 200 and numbers.json()[0]["provider"] == "twilio"
    health = await client.get("/api/v1/integrations/health", headers=_auth(tokens))
    assert health.status_code == 200
    setup = await client.get("/api/v1/integrations/setup", headers=_auth(tokens))
    assert setup.status_code == 200 and setup.json()["ready_for_calls"] is False

    assert (await client.delete("/api/v1/integrations/twilio", headers=_auth(tokens))).status_code == 204
    assert (await client.get("/api/v1/integrations", headers=_auth(tokens))).json() == []


async def test_connect_sarvam_key_is_tenant_isolated(client: AsyncClient) -> None:
    tokens_a = await _signup(client, slug="byo-sarvam-a", email="owner@byosarvam-a.com")
    tokens_b = await _signup(client, slug="byo-sarvam-b", email="owner@byosarvam-b.com")

    await client.post(
        "/api/v1/integrations/sarvam", headers=_auth(tokens_a), json={"api_key": "tenant-a-key"}
    )

    # Tenant B never connected anything — must not see tenant A's integration.
    list_as_b = await client.get("/api/v1/integrations", headers=_auth(tokens_b))
    assert list_as_b.json() == []


async def test_numbers_are_registered_from_exotel_and_never_bought_here(client: AsyncClient) -> None:
    tokens = await _signup(client, slug="no-buy-co", email="owner@nobuy.com")
    for method, path in (("GET", "/api/v1/phone-numbers/available"), ("POST", "/api/v1/phone-numbers/provision")):
        resp = await client.request(method, path, headers=_auth(tokens), json={"phone_number": "+15551234567"} if method == "POST" else None)
        assert resp.status_code in (404, 405, 422), (path, resp.status_code)
        assert resp.status_code != 201

    twilio = await client.post(
        "/api/v1/phone-numbers",
        headers=_auth(tokens),
        json={"e164_number": "+15551234567", "provider": "twilio"},
    )
    assert twilio.status_code == 422
    no_exotel = await client.post(
        "/api/v1/phone-numbers", headers=_auth(tokens), json={"e164_number": "+918012345678"}
    )
    assert no_exotel.status_code == 422 and "Exotel" in no_exotel.json()["detail"]


async def test_setup_lists_what_the_workspace_still_has_to_connect(client):
    tokens = await _signup_for_included(client)
    headers = {"Authorization": f"Bearer {tokens}"}
    before = await client.get("/api/v1/integrations/setup", headers=headers)
    assert before.status_code == 200, before.text
    body = before.json()
    assert body["ready_for_calls"] is False
    assert {item["id"]: item["connected"] for item in body["items"]} == {
        "exotel": False,
        "sarvam": False,
        "whatsapp": False,
    }
    await client.post("/api/v1/integrations/sarvam", headers=headers, json={"api_key": "tenant-key"})
    after = (await client.get("/api/v1/integrations/included", headers=headers)).json()
    assert after["sarvam"] is True and after["exotel"] is False and "twilio" not in after


async def test_included_services_need_a_signed_in_user(client):
    assert (await client.get("/api/v1/integrations/included")).status_code in (401, 403)


async def _signup_for_included(client) -> str:
    resp = await client.post(
        "/api/v1/auth/signup",
        json={
            "company_name": "Inc Co",
            "tenant_slug": "inc-co",
            "full_name": "Owner",
            "email": "owner@inc-co.com",
            "password": "supersecret1",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]
