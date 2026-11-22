"""Call recordings: Exotel reports the recording link with its status callback; we keep it only
for workspaces that turned recording on, and play it back through the API with the workspace's
own Exotel key, audit-logged."""

import pytest
from app.api.v1 import calls as calls_module
from app.services import exotel
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_call_control import _auth, _make_in_progress_call, _signup

EXOTEL_URL = "https://recordings.exotel.com/exotelrecordings/acme1/abc123.mp3"


async def _setup_call(client, db_session, slug: str, *, recording: bool):
    tokens = await _signup(client, slug=slug, email=f"owner@{slug}.com")
    if recording:
        resp = await client.patch(
            "/api/v1/tenants/me", headers=_auth(tokens), json={"call_recording_enabled": True}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["call_recording_enabled"] is True
    agent = await client.post("/api/v1/ai-agents", headers=_auth(tokens), json={"name": "Bot"})
    call = await _make_in_progress_call(
        db_session, tenant_slug=slug, agent_id=agent.json()["id"], started_seconds_ago=5
    )
    call.provider_call_sid = f"ex-{slug}"
    await db_session.commit()
    return tokens, call


async def _report(client: AsyncClient, call, url: str = EXOTEL_URL):
    path = exotel.status_callback_url(call.id).split("/api/v1", 1)[1]
    resp = await client.post(
        f"/api/v1{path}", json={"Status": "completed", "Duration": "30", "RecordingUrl": url}
    )
    assert resp.status_code == 200, resp.text


async def test_recording_is_not_kept_when_the_workspace_has_it_off(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    _, call = await _setup_call(client, db_session, "rec-off", recording=False)
    await _report(client, call)
    await db_session.refresh(call)
    assert call.recording_url is None


async def test_exotel_recording_is_kept_and_playback_is_audited(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens, call = await _setup_call(client, db_session, "rec-play", recording=True)

    no_recording = await client.get(f"/api/v1/calls/{call.id}/recording", headers=_auth(tokens))
    assert no_recording.status_code == 404

    await _report(client, call)
    await db_session.refresh(call)
    assert call.recording_url == EXOTEL_URL

    async def creds(db, tenant_id):
        return {"api_key": "key", "api_token": "token"}

    monkeypatch.setattr(calls_module.exotel, "get_credentials", creds)

    class FakeResponse:
        status_code = 200
        content = b"ID3-fake-mp3"

    class FakeClient:
        def __init__(self, **kwargs): ...
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc): ...
        async def get(self, requested_url, auth):
            assert requested_url == EXOTEL_URL and auth == ("key", "token")
            return FakeResponse()

    monkeypatch.setattr(calls_module.httpx, "AsyncClient", FakeClient)
    resp = await client.get(f"/api/v1/calls/{call.id}/recording", headers=_auth(tokens))
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mpeg"
    assert resp.content == b"ID3-fake-mp3"

    audit = await client.get("/api/v1/audit-logs", headers=_auth(tokens))
    assert any(e["action"] == "call.recording_accessed" for e in audit.json())


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1",
        "https://exotel.com.evil.example/x.mp3",
    ],
)
async def test_playback_refuses_anything_not_hosted_by_exotel(
    client: AsyncClient, db_session: AsyncSession, url: str
) -> None:
    tokens, call = await _setup_call(client, db_session, "rec-ssrf", recording=True)
    call.recording_url = url
    await db_session.commit()
    resp = await client.get(f"/api/v1/calls/{call.id}/recording", headers=_auth(tokens))
    assert resp.status_code == 404
