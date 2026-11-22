from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import CallEvent
from tests.test_call_control import (
    _auth,
    _internal_headers,
    _make_in_progress_call,
    _signup,
)


async def test_transfer_target_crud_and_validation(client: AsyncClient) -> None:
    tokens = await _signup(client, slug="tt-co", email="owner@ttco.com")
    bad = await client.post(
        "/api/v1/transfer-targets",
        headers=_auth(tokens),
        json={"name": "Rep", "phone_number": "12345"},
    )
    assert bad.status_code == 422

    created = await client.post(
        "/api/v1/transfer-targets",
        headers=_auth(tokens),
        json={"name": "Rep", "phone_number": "+919876543210"},
    )
    assert created.status_code == 201, created.text
    target_id = created.json()["id"]

    patched = await client.patch(
        f"/api/v1/transfer-targets/{target_id}",
        headers=_auth(tokens),
        json={"is_active": False},
    )
    assert patched.json()["is_active"] is False

    listed = await client.get("/api/v1/transfer-targets", headers=_auth(tokens))
    assert [t["id"] for t in listed.json()] == [target_id]

    deleted = await client.delete(f"/api/v1/transfer-targets/{target_id}", headers=_auth(tokens))
    assert deleted.status_code == 204


async def test_transfer_targets_are_tenant_isolated(client: AsyncClient) -> None:
    tokens_a = await _signup(client, slug="tt-a", email="owner@tta.com")
    tokens_b = await _signup(client, slug="tt-b", email="owner@ttb.com")
    created = await client.post(
        "/api/v1/transfer-targets",
        headers=_auth(tokens_a),
        json={"name": "Rep", "phone_number": "+919876543210"},
    )
    target_id = created.json()["id"]
    assert (await client.get("/api/v1/transfer-targets", headers=_auth(tokens_b))).json() == []
    resp = await client.patch(
        f"/api/v1/transfer-targets/{target_id}", headers=_auth(tokens_b), json={"name": "x"}
    )
    assert resp.status_code == 404


async def test_finalize_transfer_records_the_handoff_and_leaves_the_call_to_the_carrier(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Nobody is dialled from CallPlus: the gateway closes the Exotel stream and the
    workspace's Exotel flow takes the caller on. The handoff is still recorded."""
    tokens = await _signup(client, slug="tt-xfer", email="owner@ttxfer.com")
    resp = await client.post(
        "/api/v1/transfer-targets",
        headers=_auth(tokens),
        json={"name": "First", "phone_number": "+911111111111", "priority": 10, "is_active": True},
    )
    assert resp.status_code == 201
    agent = await client.post("/api/v1/ai-agents", headers=_auth(tokens), json={"name": "Bot"})
    call = await _make_in_progress_call(
        db_session, tenant_slug="tt-xfer", agent_id=agent.json()["id"], started_seconds_ago=5
    )
    call.provider_call_sid = "ex-xfer-1"
    await db_session.commit()

    resp = await client.post(
        f"/api/v1/internal/calls/{call.id}/finalize",
        headers=_internal_headers(),
        json={"action": "transfer", "reason": "wants a human"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "in_progress"

    events = (
        await db_session.execute(select(CallEvent).where(CallEvent.type == "TRANSFER_REQUESTED"))
    ).scalars().all()
    assert len(events) == 1 and events[0].payload["reason"] == "wants a human"
