"""Speech is platform Sarvam only: CallPlus's Sarvam key runs every call and reply, a workspace's own keys and
Deepgram are ignored, and every call minute comes out of the plan or wallet."""

import uuid
from datetime import UTC, datetime

import pytest
from app.core.config import get_settings
from app.integrations import managed
from app.integrations.credentials import get_llm_key, resolve_key, speech_settings
from app.integrations.llm import LlmEndpoint
from app.services import plans
from app.services.plans import PlanLimitError
from sqlalchemy import select
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    AIAgent,
    Call,
    CallDirection,
    CallStatus,
    Tenant,
    User,
)

from .test_channels import _signup


@pytest.fixture
def platform_accounts(monkeypatch: pytest.MonkeyPatch):
    """The platform owner has set its own keys and switched every provider on."""
    for name, value in {
        "SARVAM_API_KEY": "platform-sarvam",
        "DEEPGRAM_API_KEY": "platform-deepgram",
        "MANAGED_PROVIDERS": "sarvam,deepgram,llm",
        "MANAGED_MINUTE_EXTRAS": "deepgram:0.2,llm:0",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def _async_ok(*_a, **_k):
    return None


async def _tenant_id(client: AsyncClient, auth: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/api/v1/tenants/me", headers=auth)).json()["id"])


async def _connect(client: AsyncClient, auth: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(*_a, **_k):
        return None

    monkeypatch.setattr("app.api.v1.integrations.check_deepgram_key", ok)
    await client.post("/api/v1/integrations/deepgram", headers=auth, json={"api_key": "own-deepgram"})


def test_only_sarvam_is_offered_whatever_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k")
    monkeypatch.setenv("MANAGED_LLM_API_KEY", "k")
    monkeypatch.setenv("MANAGED_PROVIDERS", "deepgram,llm,elevenlabs")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    get_settings.cache_clear()
    try:
        assert managed.PROVIDERS == ("sarvam",)
        for provider in ("deepgram", "llm", "elevenlabs"):
            assert not managed.available(provider)
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_sarvam_is_offered_from_the_platform_key_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SARVAM_API_KEY", "platform-sarvam")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k")
    monkeypatch.setenv("MANAGED_PROVIDERS", "")
    get_settings.cache_clear()
    try:
        assert managed.available("sarvam")
        assert not managed.available("deepgram")
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_extra_minutes_are_read_from_settings(platform_accounts) -> None:
    assert managed.extra_minutes("deepgram") == 0.2 and managed.extra_minutes("llm") == 0.0
    assert managed.extra_minutes("sarvam") == 0.0 and managed.extra_minutes("unknown") == 0.0


async def test_without_the_platform_switch_a_workspace_uses_only_its_own(client: AsyncClient, db_session: AsyncSession) -> None:
    auth = await _signup(client, slug="byo-only")
    tenant = await _tenant_id(client, auth)
    assert await resolve_key(db_session, tenant, "sarvam") == ("", "")
    modes = (await client.get("/api/v1/integrations/modes", headers=auth)).json()
    assert all(not m["managed_available"] for m in modes)
    refused = await client.put("/api/v1/integrations/modes", headers=auth, json={"provider": "deepgram", "mode": "managed"})
    assert refused.status_code == 422


async def test_own_keys_and_deepgram_are_ignored(
    client: AsyncClient, db_session: AsyncSession, platform_accounts, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def ok(*_a, **_k):
        return None

    monkeypatch.setattr("app.api.v1.integrations.check_api_key", ok)
    auth = await _signup(client, slug="choice-co")
    tenant = await _tenant_id(client, auth)
    await _connect(client, auth, monkeypatch)
    saved = await client.post("/api/v1/integrations/sarvam", headers=auth, json={"api_key": "own-sarvam"})
    assert saved.status_code == 201, saved.text
    db_session.expire_all()

    assert await resolve_key(db_session, tenant, "sarvam") == ("platform-sarvam", "managed")
    assert await resolve_key(db_session, tenant, "deepgram") == ("", "")

    modes = (await client.get("/api/v1/integrations/modes", headers=auth)).json()
    assert [m["provider"] for m in modes] == ["sarvam"]
    assert modes[0]["using"] == "managed" and modes[0]["own_connected"] is True
    own = await client.put("/api/v1/integrations/modes", headers=auth, json={"provider": "sarvam", "mode": "own"})
    assert own.status_code == 422
    other = await client.put("/api/v1/integrations/modes", headers=auth, json={"provider": "deepgram", "mode": "managed"})
    assert other.status_code == 422

    catalogue = (await client.get("/api/v1/integrations/providers", headers=auth)).json()
    assert [p["id"] for p in catalogue["stt"]] == ["sarvam"]
    assert [p["id"] for p in catalogue["tts"]] == ["sarvam"]
    assert [m["provider"] for m in catalogue["modes"]] == ["sarvam"]


async def test_replies_always_use_sarvam_on_the_platform_key(
    client: AsyncClient, db_session: AsyncSession, platform_accounts, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = await _signup(client, slug="llm-managed")
    tenant = await _tenant_id(client, auth)
    assert await get_llm_key(db_session, tenant) == "platform-sarvam"

    # A separate CallPlus model, or the workspace's own model, is not used any more.
    monkeypatch.setenv("MANAGED_LLM_API_KEY", "k-llm")
    monkeypatch.setenv("MANAGED_LLM_URL", "https://llm.example.com/v1/chat/completions")
    monkeypatch.setenv("MANAGED_LLM_MODEL", "fast-1")
    get_settings.cache_clear()
    monkeypatch.setattr("app.api.v1.integrations.check_endpoint", _async_ok)
    own = await client.post(
        "/api/v1/integrations/llm", headers=auth, json={"preset": "openai", "api_key": "sk-own"}
    )
    assert own.status_code == 201, own.text
    db_session.expire_all()
    key = await get_llm_key(db_session, tenant)
    assert key == "platform-sarvam" and not isinstance(key, LlmEndpoint)


async def test_deepgram_cannot_be_chosen_and_an_old_deepgram_agent_hears_with_sarvam(
    client: AsyncClient, db_session: AsyncSession, platform_accounts, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = await _signup(client, slug="premium-co")
    tenant = await _tenant_id(client, auth)
    await _connect(client, auth, monkeypatch)
    refused = await client.post(
        "/api/v1/ai-agents", headers=auth,
        json={"name": "Line", "language": "hi-IN", "stt_provider": "deepgram", "voice": "priya"},
    )
    assert refused.status_code == 422
    made = await client.post("/api/v1/ai-agents", headers=auth, json={"name": "Line", "language": "hi-IN"})
    assert made.status_code == 201, made.text
    patched = await client.patch(
        f"/api/v1/ai-agents/{made.json()['id']}", headers=auth, json={"stt_provider": "deepgram"}
    )
    assert patched.status_code == 422

    # A row saved before the change still loads and runs on Sarvam.
    agent = await db_session.get(AIAgent, uuid.UUID(made.json()["id"]))
    agent.stt_provider = "deepgram"
    await db_session.commit()
    listed = await client.get(f"/api/v1/ai-agents/{agent.id}", headers=auth)
    assert listed.status_code == 200 and listed.json()["stt_provider"] == "deepgram"
    speech = await speech_settings(db_session, tenant, agent)
    assert speech["stt_provider"] == "sarvam" and speech["tts_provider"] == "sarvam"
    assert (speech["stt_api_key"], speech["tts_api_key"]) == ("platform-sarvam", "platform-sarvam")
    assert speech["cost_multiplier"] == 1.0

    call = Call(
        tenant_id=tenant, ai_agent_id=agent.id, direction=CallDirection.INBOUND, status=CallStatus.RINGING,
        from_number="web", to_number="web", started_at=datetime.now(UTC),
    )
    db_session.add(call)
    await db_session.commit()
    cfg = (await client.get(f"/api/v1/internal/calls/{call.id}/config", headers={"X-Internal-Token": get_settings().internal_service_token})).json()
    assert cfg["stt_provider"] == "sarvam" and cfg["stt_api_key"] == "platform-sarvam"
    assert "cost_multiplier" not in cfg
    await db_session.refresh(call)
    assert float(call.cost_multiplier) == 1.0


async def test_the_plan_counts_a_premium_call_at_its_multiplier(client: AsyncClient, db_session: AsyncSession) -> None:
    auth = await _signup(client, slug="count-co")
    tenant = await _tenant_id(client, auth)
    agent = (await client.post("/api/v1/ai-agents", headers=auth, json={"name": "A"})).json()["id"]
    for seconds, mult in ((61, 1), (61, 2.5)):  # 2 minutes plain, then 2 minutes x 2.5
        db_session.add(Call(
            tenant_id=tenant, ai_agent_id=uuid.UUID(agent), direction=CallDirection.INBOUND, status=CallStatus.COMPLETED,
            duration_seconds=seconds, started_at=datetime.now(UTC), cost_multiplier=mult,
        ))
    await db_session.commit()
    assert await plans.billable_minutes_used(db_session, tenant, "lifetime") == 2 + 5


async def test_every_call_uses_a_plan_minute_even_with_an_own_sarvam_key(
    client: AsyncClient,
    db_session: AsyncSession,
    platform_accounts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.v1.integrations.check_api_key", _async_ok)
    auth = await _signup(client, slug="two-prices")
    tenant = await _tenant_id(client, auth)
    made = await client.post("/api/v1/ai-agents", headers=auth, json={"name": "Desk"})
    assert made.status_code == 201, made.text
    agent_id = uuid.UUID(made.json()["id"])

    saved = await client.post("/api/v1/integrations/sarvam", headers=auth, json={"api_key": "own-sarvam"})
    assert saved.status_code == 201, saved.text
    db_session.expire_all()
    agent = await db_session.get(AIAgent, agent_id)
    speech = await speech_settings(db_session, tenant, agent)
    assert speech["stt_api_key"] == "platform-sarvam" and speech["cost_multiplier"] == 1.0

    row = await db_session.get(Tenant, tenant)
    row.plan_tier = "free"
    owner = (
        await db_session.execute(select(User).where(User.email == "owner@two-prices.co"))
    ).scalar_one()
    owner.email_verified_at = datetime.now(UTC)
    db_session.add(Call(
        tenant_id=tenant, ai_agent_id=agent_id, direction=CallDirection.INBOUND, status=CallStatus.COMPLETED,
        duration_seconds=600, started_at=datetime.now(UTC), cost_multiplier=1,
    ))
    await db_session.commit()
    # The own key does not lift the allowance.
    with pytest.raises(PlanLimitError):
        await plans.ensure_minutes_available(db_session, tenant)
    await db_session.rollback()