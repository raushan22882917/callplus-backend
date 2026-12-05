"""Vobiz conference rooms: the AI handing a caller to a person, and supervisor controls
(app/services/vobiz_conference.py)."""

import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from app.core.config import get_settings
from app.services import vobiz_conference as conference
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import (
    AIAgent,
    Call,
    CallDirection,
    CallEvent,
    CallStatus,
    PhoneNumber,
    TransferTarget,
)
from tests.test_call_control import _auth, _signup

CALL_ID = uuid.UUID("12345678-1234-5678-1234-567812345678")


# ---- the XML each leg gets (no database needed) -------------------------------------------


def test_the_caller_waits_on_hold_and_hears_an_apology_if_nobody_comes() -> None:
    xml = conference.conference_xml(CALL_ID, conference.CALLER)
    assert f">{conference.room_name(CALL_ID)}</Conference>" in xml
    assert 'startConferenceOnEnter="false"' in xml
    assert 'stayAlone="true"' in xml  # may be alone in the room until someone answers
    assert 'endConferenceOnExit="true"' in xml  # nobody is left in the room after the caller
    assert "/hold?" in xml and "role=caller" in xml
    # The apology runs only after the caller leaves the room.
    assert xml.index("</Conference>") < xml.index("nobody from our team") < xml.index("<Hangup/>")


def test_agents_start_the_conversation_and_listeners_are_muted() -> None:
    agent = conference.conference_xml(CALL_ID, conference.AGENT)
    assert 'startConferenceOnEnter="true"' in agent and 'muted="true"' not in agent
    listen = conference.conference_xml(CALL_ID, conference.LISTEN)
    assert 'muted="true"' in listen and 'startConferenceOnEnter="false"' in listen
    join = conference.conference_xml(CALL_ID, conference.JOIN)
    assert 'muted="true"' not in join
    with pytest.raises(ValueError):
        conference.conference_xml(CALL_ID, "boss")


def test_callback_addresses_are_signed_and_escaped_in_the_xml() -> None:
    xml = conference.conference_xml(CALL_ID, conference.AGENT)
    assert "&amp;t=" in xml  # the & between query parameters is escaped inside an attribute
    assert "role=agent" in conference.events_url(CALL_ID, conference.AGENT)


def test_member_actions_map_to_vobiz_endpoints() -> None:
    assert conference.MEMBER_ACTIONS["mute"] == ("POST", "Mute")
    assert conference.MEMBER_ACTIONS["unmute"] == ("DELETE", "Mute")
    assert conference.MEMBER_ACTIONS["hold"] == ("POST", "Deaf")
    assert conference.MEMBER_ACTIONS["remove"] == ("POST", "Kick")


# ---- the handoff and the room, end to end -------------------------------------------------


class FakeVobiz:
    """Records requests; answers like Vobiz."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict]] = []
        self.room: dict | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        path = request.url.path
        self.requests.append((request.method, path, body))
        if path.endswith("/Call/") and request.method == "POST":
            return httpx.Response(201, json={"request_uuid": f"req-{len(self.requests)}", "api_id": "x"})
        if "/Conference/" in path and request.method == "GET":
            return httpx.Response(200, json=self.room) if self.room else httpx.Response(404, json={})
        return httpx.Response(202, json={"message": "ok"})


@pytest.fixture
def fake_vobiz(monkeypatch) -> FakeVobiz:
    fake = FakeVobiz()
    monkeypatch.setattr(conference, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    monkeypatch.setattr(conference, "_schedule_no_answer_check", lambda call_id: None)
    return fake


async def _live_call(client: AsyncClient, db: AsyncSession, slug: str) -> tuple[dict, Call]:
    tokens = await _signup(client, slug=slug, email=f"o@{slug}.com")
    connected = await client.post(
        "/api/v1/integrations/vobiz", headers=_auth(tokens), json={"auth_id": "MA_CONF1", "auth_token": "tok"}
    )
    assert connected.status_code == 201, connected.text
    tenant = uuid.UUID((await client.get("/api/v1/tenants/me", headers=_auth(tokens))).json()["id"])
    agent = AIAgent(tenant_id=tenant, name="Desk", system_prompt="Hi")
    db.add(agent)
    await db.flush()
    db.add(PhoneNumber(tenant_id=tenant, e164_number="+918074444444", provider="vobiz", ai_agent_id=agent.id))
    db.add(TransferTarget(tenant_id=tenant, name="Asha", phone_number="+919800000001", priority=1))
    db.add(TransferTarget(tenant_id=tenant, name="Ravi", phone_number="+919800000002", priority=2))
    call = Call(
        tenant_id=tenant,
        ai_agent_id=agent.id,
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        from_number="+919811112222",
        to_number="+918074444444",
        provider_call_sid="caller-leg-1",
        started_at=datetime.now(UTC),
    )
    db.add(call)
    await db.commit()
    return tokens, call


def _internal() -> dict[str, str]:
    return {"X-Internal-Token": get_settings().internal_service_token}


@pytest.mark.asyncio
async def test_ai_transfer_moves_the_caller_into_a_room_and_rings_the_team(
    client: AsyncClient, db_session: AsyncSession, fake_vobiz: FakeVobiz
) -> None:
    _, call = await _live_call(client, db_session, "conf-handoff")

    resp = await client.post(
        f"/api/v1/internal/calls/{call.id}/finalize",
        headers=_internal(),
        json={"action": "transfer", "reason": "wants a person"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["transferred"] is True
    assert resp.json()["status"] == "in_progress"  # the call goes on, with a person

    rung = [body for method, path, body in fake_vobiz.requests if path.endswith("/Call/")]
    assert [r["to"] for r in rung] == ["+919800000001", "+919800000002"]
    assert all(r["from"] == "+918074444444" and "role=agent" in r["answer_url"] for r in rung)
    moved = [body for method, path, body in fake_vobiz.requests if path.endswith("/Call/caller-leg-1/")]
    assert moved and moved[0]["legs"] == "aleg" and "role=caller" in moved[0]["aleg_url"]


@pytest.mark.asyncio
async def test_transfer_without_anyone_to_ring_ends_as_before(
    client: AsyncClient, db_session: AsyncSession, fake_vobiz: FakeVobiz
) -> None:
    _, call = await _live_call(client, db_session, "conf-nobody")
    for target in (await db_session.execute(select(TransferTarget))).scalars():
        target.is_active = False
    await db_session.commit()

    resp = await client.post(
        f"/api/v1/internal/calls/{call.id}/finalize", headers=_internal(), json={"action": "transfer"}
    )
    assert resp.status_code == 200
    assert resp.json()["transferred"] is False
    assert fake_vobiz.requests == []


@pytest.mark.asyncio
async def test_the_first_person_to_answer_gets_the_call_and_the_call_ends_with_the_caller(
    client: AsyncClient, db_session: AsyncSession, fake_vobiz: FakeVobiz
) -> None:
    _, call = await _live_call(client, db_session, "conf-answer")
    call_id = call.id
    join = conference.join_url(call.id, conference.AGENT).split("/api/v1", 1)[1]
    caller_events = conference.events_url(call.id, conference.CALLER).split("/api/v1", 1)[1]
    agent_events = conference.events_url(call.id, conference.AGENT).split("/api/v1", 1)[1]

    first = await client.post(f"/api/v1{join}", data={"From": "+919800000001"})
    assert "<Conference" in first.text
    await client.post(
        f"/api/v1{caller_events}",
        data={"ConferenceAction": "enter", "ConferenceMemberID": "7", "CallUUID": "caller-leg-1", "From": "+919811112222"},
    )
    await client.post(
        f"/api/v1{agent_events}",
        data={"ConferenceAction": "enter", "ConferenceMemberID": "8", "CallUUID": "agent-leg", "From": "+919800000001"},
    )
    second = await client.post(f"/api/v1{join}", data={"From": "+919800000002"})
    assert "already taken" in second.text and "<Conference" not in second.text

    # Nobody is released for not answering once a person has picked up.
    assert await conference.release_unanswered_caller(db_session, call_id) is False

    await client.post(
        f"/api/v1{caller_events}", data={"ConferenceAction": "exit", "ConferenceMemberID": "7", "CallUUID": "caller-leg-1"}
    )
    db_session.expire_all()
    ended = await db_session.get(Call, call_id)
    assert ended.status == CallStatus.COMPLETED
    late = await client.post(f"/api/v1{join}", data={"From": "+919800000002"})
    assert "already hung up" in late.text


@pytest.mark.asyncio
async def test_a_caller_nobody_answers_is_released_to_the_apology(
    client: AsyncClient, db_session: AsyncSession, fake_vobiz: FakeVobiz
) -> None:
    _, call = await _live_call(client, db_session, "conf-noanswer")
    caller_events = conference.events_url(call.id, conference.CALLER).split("/api/v1", 1)[1]
    await client.post(
        f"/api/v1{caller_events}", data={"ConferenceAction": "enter", "ConferenceMemberID": "3", "CallUUID": "caller-leg-1"}
    )

    assert await conference.release_unanswered_caller(db_session, call.id) is True
    kicked = [path for method, path, _ in fake_vobiz.requests if path.endswith("/Member/3/Kick/")]
    assert kicked
    assert (await db_session.get(Call, call.id)).outcome == "callback_requested"


@pytest.mark.asyncio
async def test_room_webhooks_need_the_signature(client: AsyncClient, db_session: AsyncSession) -> None:
    _, call = await _live_call(client, db_session, "conf-sig")
    resp = await client.post(f"/api/v1/webhooks/telephony/vobiz/conference/{call.id}/join?role=agent&t=wrong")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_supervisor_sees_the_room_and_can_listen_in_or_mute(
    client: AsyncClient, db_session: AsyncSession, fake_vobiz: FakeVobiz
) -> None:
    tokens, call = await _live_call(client, db_session, "conf-super")
    db_session.add(
        CallEvent(
            tenant_id=call.tenant_id,
            call_id=call.id,
            type=conference.ENTER_EVENT,
            payload={"role": conference.CALLER, "member_id": "7", "call_uuid": "caller-leg-1"},
        )
    )
    await db_session.commit()
    fake_vobiz.room = {
        "conference_name": conference.room_name(call.id),
        "conference_run_time": "42",
        "members": [{"member_id": "7", "muted": False, "deaf": True, "from": "+919811112222", "join_time": "40"}],
    }

    room = await client.get(f"/api/v1/calls/{call.id}/conference", headers=_auth(tokens))
    assert room.status_code == 200, room.text
    assert room.json()["active"] is True
    member = room.json()["members"][0]
    assert member["role"] == "caller" and member["on_hold"] is True and member["seconds_in_call"] == 40

    muted = await client.post(f"/api/v1/calls/{call.id}/conference/members/7/mute", headers=_auth(tokens))
    assert muted.status_code == 204, muted.text
    assert any(m == "POST" and p.endswith("/Member/7/Mute/") for m, p, _ in fake_vobiz.requests)

    listen = await client.post(
        f"/api/v1/calls/{call.id}/conference/join",
        headers=_auth(tokens),
        json={"phone_number": "9822233344", "mode": "listen"},
    )
    assert listen.status_code == 202, listen.text
    dialled = [b for m, p, b in fake_vobiz.requests if p.endswith("/Call/")][-1]
    assert dialled["to"] == "+919822233344" and "role=listen" in dialled["answer_url"]

    bad = await client.post(f"/api/v1/calls/{call.id}/conference/members/7/explode", headers=_auth(tokens))
    assert bad.status_code == 422
