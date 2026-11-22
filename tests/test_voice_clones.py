"""Cloning a voice for an agent with Sarvam: consent, limits, who may use which voice, and deleting. Voices cloned with
ElevenLabs before it was removed still list and delete."""

import uuid
from datetime import UTC, datetime

import pytest
from app.core.config import get_settings
from app.integrations.speech_providers import SpeechProviderError
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, AuditLog, VoiceClone

from .test_channels import _signup

AUDIO = b"RIFF" + b"\x00" * 40_000  # big enough to count as a recording; the provider is faked


def _form(**over) -> dict:
    return {
        "name": "Asha",
        "speaker_name": "Asha Rao",
        "consent": "true",
        "consent_version": "2026-11-v1",
        "duration_seconds": "40",
        **over,
    }


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> dict:
    """A fake Sarvam: records what was asked and hands out voice ids."""
    state: dict = {"fail": None, "sarvam_created": [], "sarvam_deleted": []}

    async def sarvam_create(key, **kw):
        if state["fail"]:
            raise SpeechProviderError(state["fail"])
        voice_id = f"svc-{len(state['sarvam_created']) + 1}"
        state["sarvam_created"].append({"key": key, "voice_id": voice_id, **kw})
        return voice_id

    async def sarvam_delete(key, voice_id):
        state["sarvam_deleted"].append((key, voice_id))

    async def sarvam_preview(key, voice_id, text, language):
        state["sarvam_preview"] = (key, voice_id, text, language)
        return b"ID3-sarvam"

    async def check_sarvam(*_a, **_k):
        return None

    monkeypatch.setattr("app.api.v1.voice_clones.create_sarvam_clone", sarvam_create)
    monkeypatch.setattr("app.api.v1.voice_clones.delete_sarvam_voice", sarvam_delete)
    monkeypatch.setattr("app.api.v1.voice_clones.sarvam_clone_preview", sarvam_preview)
    monkeypatch.setattr("app.api.v1.integrations.check_api_key", check_sarvam)
    return state


@pytest.fixture(autouse=True)
def platform_sarvam(monkeypatch: pytest.MonkeyPatch):
    """Speech is platform Sarvam only: voices are cloned on CallPlus's account."""
    monkeypatch.setenv("SARVAM_API_KEY", "platform-sarvam")
    get_settings.cache_clear()
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


async def _own_sarvam(client: AsyncClient, auth: dict) -> None:
    """A workspace's own Sarvam key: still saved, but never used for cloning or calls."""
    resp = await client.post("/api/v1/integrations/sarvam", headers=auth, json={"api_key": "own-sarvam"})
    assert resp.status_code == 201, resp.text


async def _create(client: AsyncClient, auth: dict, **over):
    return await client.post(
        "/api/v1/voice-clones", headers=auth, data=_form(**{"language": "hi-IN", **over}),
        files={"file": ("voice.wav", AUDIO, "audio/wav")},
    )


async def _create_sarvam(client: AsyncClient, auth: dict, language: str = "hi-IN", **over):
    return await _create(client, auth, provider="sarvam", language=language, **over)


async def _tenant_id(client: AsyncClient, auth: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/api/v1/tenants/me", headers=auth)).json()["id"])


async def test_the_script_shows_the_consent_and_what_is_allowed(client: AsyncClient, provider: dict) -> None:
    auth = await _signup(client, slug="script-co")
    await _own_sarvam(client, auth)  # ignored
    got = (await client.get("/api/v1/voice-clones/script", headers=auth)).json()
    assert got["provider"] == "sarvam" and got["available"] and got["source"] == "managed"
    assert got["limit"] == 2 and got["used"] == 0
    assert "permission" in got["consent_text"] and len(got["reading_passage"]) > 200 and got["version"]
    # ElevenLabs is no longer a voice provider.
    assert (await client.get("/api/v1/voice-clones/script?provider=elevenlabs", headers=auth)).status_code == 422


async def test_a_voice_is_cloned_with_consent_listed_and_audited(
    client: AsyncClient, provider: dict, db_session: AsyncSession
) -> None:
    auth = await _signup(client, slug="clone-co")
    await _own_sarvam(client, auth)

    made = await _create(client, auth)  # no provider field: Sarvam
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["provider"] == "sarvam" and body["status"] == "ready" and body["key_source"] == "managed"
    assert body["speaker_name"] == "Asha Rao" and body["consent_version"] == "2026-11-v1"
    assert not body["requires_verification"]

    row = (await db_session.execute(select(VoiceClone).where(VoiceClone.id == uuid.UUID(body["id"])))).scalar_one()
    assert "permission" in row.consent_text and "Sarvam AI" in row.consent_text and row.consent_at is not None
    audit = (await db_session.execute(select(AuditLog).where(AuditLog.action == "voice_clone.created"))).scalars().all()
    assert audit and audit[0].extra["speaker_name"] == "Asha Rao"
    assert [c["id"] for c in (await client.get("/api/v1/voice-clones", headers=auth)).json()] == [body["id"]]

    # Cloning with ElevenLabs is refused before anything is sent anywhere.
    eleven = await _create(client, auth, provider="elevenlabs", name="Other")
    assert eleven.status_code == 422 and len(provider["sarvam_created"]) == 1


async def test_the_speaker_must_agree_and_the_recording_must_be_usable(client: AsyncClient, provider: dict) -> None:
    auth = await _signup(client, slug="rules-co")
    await _own_sarvam(client, auth)
    assert (await _create(client, auth, consent="false")).status_code == 422
    assert (await _create(client, auth, consent_version="old")).status_code == 422
    assert (await _create(client, auth, duration_seconds="5")).status_code == 422
    assert (await _create(client, auth, duration_seconds="9999")).status_code == 422
    tiny = await client.post(
        "/api/v1/voice-clones", headers=auth, data=_form(language="hi-IN"), files={"file": ("v.wav", b"x" * 100, "audio/wav")}
    )
    assert tiny.status_code == 422
    text = await client.post(
        "/api/v1/voice-clones", headers=auth, data=_form(language="hi-IN"), files={"file": ("notes.txt", AUDIO, "text/plain")}
    )
    assert text.status_code == 422
    assert provider["sarvam_created"] == []  # nothing reached the provider


async def test_needs_a_provider_account_and_reports_provider_problems(
    client: AsyncClient, provider: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SARVAM_API_KEY", "")
    get_settings.cache_clear()
    try:
        auth = await _signup(client, slug="noacct-co")
        await _own_sarvam(client, auth)  # an own key does not make cloning available
        refused = await _create(client, auth)
        assert refused.status_code == 422 and "not set up" in refused.json()["detail"]

        monkeypatch.setenv("SARVAM_API_KEY", "platform-sarvam")
        get_settings.cache_clear()
        provider["fail"] = "This Sarvam account cannot make another cloned voice."
        failed = await _create(client, auth)
        assert failed.status_code == 422 and "cannot make another" in failed.json()["detail"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_the_workspace_limit_on_cloned_voices(client: AsyncClient, provider: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICE_CLONES_MANAGED_CAP", "1")
    get_settings.cache_clear()
    try:
        auth = await _signup(client, slug="cap-co")
        await _own_sarvam(client, auth)
        assert (await _create(client, auth)).status_code == 201
        second = await _create(client, auth, name="Second")
        assert second.status_code == 422 and "1 cloned voice" in second.json()["detail"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_the_shared_account_limit_is_lower(client: AsyncClient, provider: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SARVAM_API_KEY", "platform-sarvam")
    get_settings.cache_clear()
    try:
        auth = await _signup(client, slug="shared-cap")
        assert (await _create(client, auth, name="One")).status_code == 201
        assert (await _create(client, auth, name="Two")).status_code == 201
        third = await _create(client, auth, name="Three")
        assert third.status_code == 422 and "2 cloned voices" in third.json()["detail"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


# ------------------------------------------------------------------ voices cloned with ElevenLabs before its removal


def _legacy_clone(tenant_id: uuid.UUID, voice_id: str = "EXAVITQu4vr4xnSDxMaL") -> VoiceClone:
    return VoiceClone(
        tenant_id=tenant_id, provider="elevenlabs", provider_voice_id=voice_id, name="Old voice", speaker_name="Ravi",
        key_source="own", status="ready", consent_version="2026-11-v1", consent_text="I agree.", consent_at=datetime.now(UTC),
    )


async def test_an_old_elevenlabs_clone_lists_deletes_and_takes_no_slot(
    client: AsyncClient, provider: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VOICE_CLONES_MANAGED_CAP", "1")
    get_settings.cache_clear()
    try:
        auth = await _signup(client, slug="legacy-clone")
        me = await _tenant_id(client, auth)
        old = _legacy_clone(me)
        db_session.add(old)
        # An old agent still pointing at it, and still marked as speaking with ElevenLabs.
        db_session.add(AIAgent(tenant_id=me, name="Old line", language="en-IN", tts_provider="elevenlabs", voice=old.provider_voice_id))
        await db_session.commit()

        listed = (await client.get("/api/v1/voice-clones", headers=auth)).json()
        assert [(c["provider"], c["provider_voice_id"]) for c in listed] == [("elevenlabs", old.provider_voice_id)]
        assert (await client.get("/api/v1/voice-clones/script", headers=auth)).json()["used"] == 0

        # It cannot be heard any more, and it does not use up the workspace's Sarvam voice slot.
        heard = await client.post(f"/api/v1/voice-clones/{old.id}/preview", headers=auth, json={"text": "hi"})
        assert heard.status_code == 422 and "ElevenLabs" in heard.json()["detail"]
        await _own_sarvam(client, auth)
        assert (await _create(client, auth)).status_code == 201

        # Deleting removes the record only: nothing is sent to any provider, and the old agent does not block it.
        gone = await client.delete(f"/api/v1/voice-clones/{old.id}", headers=auth)
        assert gone.status_code == 204, gone.text
        assert provider["sarvam_deleted"] == []
        assert [c["provider"] for c in (await client.get("/api/v1/voice-clones", headers=auth)).json()] == ["sarvam"]
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


# ------------------------------------------------------------------ Sarvam (Indian languages)


async def test_the_sarvam_script_names_sarvam_and_offers_its_languages(client: AsyncClient, provider: dict) -> None:
    auth = await _signup(client, slug="sv-script")
    got = (await client.get("/api/v1/voice-clones/script?provider=sarvam", headers=auth)).json()
    assert got["available"] and got["source"] == "managed" and "Sarvam AI" in got["consent_text"]
    assert "hi-IN" in got["languages"] and "ur-IN" not in got["languages"]
    assert (await client.get("/api/v1/voice-clones/script?provider=nope", headers=auth)).status_code == 422


async def test_a_sarvam_voice_is_cloned_used_by_an_agent_and_reaches_the_gateway(
    client: AsyncClient, provider: dict, db_session: AsyncSession
) -> None:
    from packages.database.models import Call, CallDirection, CallStatus

    auth = await _signup(client, slug="sv-clone")
    await _own_sarvam(client, auth)

    # It needs the language the voice will speak, from Sarvam's list.
    no_lang = await client.post("/api/v1/voice-clones", headers=auth, data=_form(provider="sarvam"), files={"file": ("v.wav", AUDIO, "audio/wav")})
    assert no_lang.status_code == 422
    assert (await _create_sarvam(client, auth, language="ur-IN")).status_code == 422  # Urdu is not offered

    made = await _create_sarvam(client, auth)
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["provider"] == "sarvam" and body["provider_voice_id"] == "svc-1" and body["language"] == "hi-IN"
    sent = provider["sarvam_created"][0]
    assert sent["key"] == "platform-sarvam" and sent["language"] == "hi-IN" and sent["audio"] == AUDIO

    heard = await client.post(f"/api/v1/voice-clones/{body['id']}/preview", headers=auth, json={"text": "Namaste"})
    assert heard.status_code == 200 and heard.content == b"ID3-sarvam"
    assert provider["sarvam_preview"] == ("platform-sarvam", "svc-1", "Namaste", "hi-IN")

    agent = await client.post(
        "/api/v1/ai-agents", headers=auth,
        json={"name": "Hindi line", "language": "hi-IN", "stt_provider": "sarvam", "tts_provider": "sarvam", "voice": "svc-1"},
    )
    assert agent.status_code == 201, agent.text
    me = (await client.get("/api/v1/tenants/me", headers=auth)).json()["id"]
    call = Call(
        tenant_id=me, ai_agent_id=agent.json()["id"], direction=CallDirection.INBOUND, status=CallStatus.RINGING,
        from_number="web", to_number="web", started_at=datetime.now(UTC),
    )
    db_session.add(call)
    await db_session.commit()
    cfg = (await client.get(f"/api/v1/internal/calls/{call.id}/config", headers={"X-Internal-Token": get_settings().internal_service_token})).json()
    assert cfg["voice"] == "svc-1" and cfg["tts_provider"] == "sarvam" and cfg["tts_api_key"] == "platform-sarvam"

    blocked = await client.delete(f"/api/v1/voice-clones/{body['id']}", headers=auth)
    assert blocked.status_code == 409 and "Hindi line" in blocked.json()["detail"]
    await client.patch(f"/api/v1/ai-agents/{agent.json()['id']}", headers=auth, json={"voice": "priya"})
    assert (await client.delete(f"/api/v1/voice-clones/{body['id']}", headers=auth)).status_code == 204
    assert provider["sarvam_deleted"] == [("platform-sarvam", "svc-1")]


async def test_another_workspaces_sarvam_voice_id_is_refused_and_never_spoken(
    client: AsyncClient, provider: dict, db_session: AsyncSession
) -> None:
    a = await _signup(client, slug="sv-a")
    b = await _signup(client, slug="sv-b")
    await _own_sarvam(client, a)
    await _own_sarvam(client, b)
    assert (await _create_sarvam(client, a)).status_code == 201  # svc-1 belongs to A

    wish = {"name": "Line", "language": "hi-IN", "stt_provider": "sarvam", "tts_provider": "sarvam", "voice": "svc-1"}
    refused = await client.post("/api/v1/ai-agents", headers=b, json=wish)
    assert refused.status_code == 422 and "not available" in refused.json()["detail"]

    # Even if it got onto an agent another way, the call would not use it.
    from app.integrations.credentials import speech_settings

    ok = await client.post("/api/v1/ai-agents", headers=b, json={**wish, "voice": "priya"})
    agent = await db_session.get(AIAgent, uuid.UUID(ok.json()["id"]))
    agent.voice = "svc-1"
    await db_session.commit()
    me = uuid.UUID((await client.get("/api/v1/tenants/me", headers=b)).json()["id"])
    assert (await speech_settings(db_session, me, agent))["voice"] == "priya"


async def test_a_voice_made_on_callplus_sarvam_account_still_uses_that_account(
    client: AsyncClient, provider: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.integrations.credentials import speech_settings

    for name, value in {"SARVAM_API_KEY": "platform-sarvam", "MANAGED_PROVIDERS": "sarvam"}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    try:
        auth = await _signup(client, slug="sv-managed")
        made = await _create_sarvam(client, auth)
        assert made.status_code == 201 and made.json()["key_source"] == "managed"
        assert provider["sarvam_created"][0]["key"] == "platform-sarvam"

        # The workspace now connects its own Sarvam account, which does not hold that voice.
        await _own_sarvam(client, auth)
        agent = (await client.post("/api/v1/ai-agents", headers=auth, json={"name": "L", "language": "hi-IN", "voice": "svc-1"})).json()
        row = await db_session.get(AIAgent, uuid.UUID(agent["id"]))
        me = uuid.UUID((await client.get("/api/v1/tenants/me", headers=auth)).json()["id"])
        speech = await speech_settings(db_session, me, row)
        assert speech["voice"] == "svc-1" and speech["tts_api_key"] == "platform-sarvam"  # the account that holds it
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


async def test_a_voice_made_on_the_workspaces_own_sarvam_account_is_not_spoken(
    client: AsyncClient, provider: dict, db_session: AsyncSession
) -> None:
    """Made before speech became platform-only: the platform's account does not hold it, so calls
    use the default voice. It still lists and deletes with the key it was made on."""
    from app.integrations.credentials import speech_settings

    auth = await _signup(client, slug="sv-own-old")
    await _own_sarvam(client, auth)
    me = await _tenant_id(client, auth)
    clone = VoiceClone(
        tenant_id=me, provider="sarvam", provider_voice_id="svc-own-1", name="Mine",
        speaker_name="Ravi", key_source="own", status="ready", consent_version="2026-11-v1",
        consent_text="I agree.", consent_at=datetime.now(UTC), language="hi-IN",
    )
    agent = AIAgent(
        tenant_id=me, name="Old", language="hi-IN", tts_provider="sarvam", voice="svc-own-1"
    )
    db_session.add_all([clone, agent])
    await db_session.commit()
    speech = await speech_settings(db_session, me, agent)
    assert speech["voice"] == "priya" and speech["tts_api_key"] == "platform-sarvam"
    await db_session.delete(agent)
    await db_session.commit()
    gone = await client.delete(f"/api/v1/voice-clones/{clone.id}", headers=auth)
    assert gone.status_code == 204
    assert provider["sarvam_deleted"] == [("own-sarvam", "svc-own-1")]
