import pytest
from app.core.config import get_settings
from app.services import exotel
from httpx import AsyncClient

CREDS = {
    "account_sid": "acme1",
    "api_key": "key-abc",
    "api_token": "token-xyz",
    "subdomain": "api.exotel.com",
}


def _internal() -> dict:
    return {"X-Internal-Token": get_settings().internal_service_token}


@pytest.fixture(autouse=True)
def _exotel_accepts_details(monkeypatch):
    async def ok(**_kw):
        return None

    monkeypatch.setattr(exotel, "check_credentials", ok)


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


async def _setup_agent_and_number(client: AsyncClient, tokens: dict, number: str) -> str:
    """Connects Exotel and registers the ExoPhone; returns the stream key calls arrive with."""
    agent_resp = await client.post(
        "/api/v1/ai-agents", headers=_auth(tokens), json={"name": "Receptionist"}
    )
    agent_id = agent_resp.json()["id"]
    setup = await client.post("/api/v1/integrations/exotel", headers=_auth(tokens), json=CREDS)
    assert setup.status_code == 201, setup.text
    resp = await client.post(
        "/api/v1/phone-numbers",
        headers=_auth(tokens),
        json={"e164_number": number, "ai_agent_id": agent_id},
    )
    assert resp.status_code == 201, resp.text
    return setup.json()["stream_url"].split("k=")[1]


async def _ring(client: AsyncClient, key: str, sid: str, *, to: str, from_: str):
    return await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json={"stream_key": key, "call_sid": sid, "from": from_, "to": to},
    )


async def test_spam_protection_auto_blocks_after_threshold(client: AsyncClient) -> None:
    tokens = await _signup(client, slug="spam-co", email="owner@spamco.com")
    patch_resp = await client.patch(
        "/api/v1/tenants/me",
        headers=_auth(tokens),
        json={"spam_call_threshold": 2, "spam_call_window_minutes": 60},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    key = await _setup_agent_and_number(client, tokens, "+918000099990")
    call = {"to": "+918000099990", "from_": "+919812300000"}

    # First two calls (== threshold) go through normally.
    for i in range(2):
        resp = await _ring(client, key, f"exspam{i}", **call)
        assert resp.status_code == 200, resp.text

    # The third call from the same number crosses the threshold: rejected
    # and the caller is auto-added to the blocklist.
    resp = await _ring(client, key, "exspam2", **call)
    assert resp.status_code == 403

    blocked_resp = await client.get("/api/v1/blocked-callers", headers=_auth(tokens))
    blocked = blocked_resp.json()
    assert len(blocked) == 1
    assert blocked[0]["e164_number"] == "+919812300000"
    assert "auto" in blocked[0]["reason"]

    # A subsequent call is rejected via the blocklist, not the threshold check.
    resp = await _ring(client, key, "exspam3", **call)
    assert resp.status_code == 403


async def test_spam_protection_disabled_never_blocks(client: AsyncClient) -> None:
    tokens = await _signup(client, slug="no-spam-co", email="owner@nospamco.com")
    await client.patch(
        "/api/v1/tenants/me",
        headers=_auth(tokens),
        json={"spam_protection_enabled": False, "spam_call_threshold": 1},
    )
    key = await _setup_agent_and_number(client, tokens, "+918000099993")

    for i in range(3):
        resp = await _ring(client, key, f"exns{i}", to="+918000099993", from_="+919812399999")
        assert resp.status_code == 200, resp.text

    blocked_resp = await client.get("/api/v1/blocked-callers", headers=_auth(tokens))
    assert blocked_resp.json() == []


async def test_manual_block_and_unblock(client: AsyncClient) -> None:
    tokens = await _signup(client, slug="manual-block-co", email="owner@manualblock.com")
    key = await _setup_agent_and_number(client, tokens, "+918000099991")

    block_resp = await client.post(
        "/api/v1/blocked-callers", headers=_auth(tokens), json={"e164_number": "+919812392222"}
    )
    assert block_resp.status_code == 201, block_resp.text
    blocked_id = block_resp.json()["id"]

    rejected_resp = await _ring(client, key, "exblocked1", to="+918000099991", from_="+919812392222")
    assert rejected_resp.status_code == 403

    unblock_resp = await client.delete(
        f"/api/v1/blocked-callers/{blocked_id}", headers=_auth(tokens)
    )
    assert unblock_resp.status_code == 204

    allowed_resp = await _ring(client, key, "exblocked2", to="+918000099991", from_="+919812392222")
    assert allowed_resp.status_code == 200, allowed_resp.text


async def test_another_tenant_cannot_see_or_remove_blocked_callers(client: AsyncClient) -> None:
    tokens_a = await _signup(client, slug="block-tenant-a", email="owner@blocktenanta.com")
    tokens_b = await _signup(client, slug="block-tenant-b", email="owner@blocktenantb.com")

    block_resp = await client.post(
        "/api/v1/blocked-callers", headers=_auth(tokens_a), json={"e164_number": "+15551110000"}
    )
    blocked_id = block_resp.json()["id"]

    list_as_b = await client.get("/api/v1/blocked-callers", headers=_auth(tokens_b))
    assert list_as_b.json() == []

    delete_as_b = await client.delete(
        f"/api/v1/blocked-callers/{blocked_id}", headers=_auth(tokens_b)
    )
    assert delete_as_b.status_code == 404
