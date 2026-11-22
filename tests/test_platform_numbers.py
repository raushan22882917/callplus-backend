"""Phone numbers CallPlus provides from its own Exotel account: requesting one, a super admin
assigning, declining and unassigning, and calls on those numbers (routing, outbound, recordings)."""

import base64
import uuid

import httpx
import pytest
from app.core.config import get_settings
from app.services import exotel, platform_numbers
from httpx import AsyncClient
from sqlalchemy import select, update

from packages.database.models import AuditLog, Call, PhoneNumber, Tenant, User
from packages.database.session import session_scope
from tests.test_exotel import _exotel_dials, _internal, _start, _workspace
from tests.test_whatsapp_pipeline import _auth, _signup

PLATFORM = {
    "exotel_platform_subdomain": "api.in.exotel.com",
    "exotel_platform_account_sid": "callplus1",
    "exotel_platform_api_key": "platform-key",
    "exotel_platform_api_token": "platform-token",
    "exotel_platform_app_id": "999111",
    "exotel_platform_stream_key": "platform-stream-key-0123456789abcdef",
}
FREE_NUMBERS = ["+918000000010", "+918000000011", "+918000000012"]
PLATFORM_KEY = PLATFORM["exotel_platform_stream_key"]


@pytest.fixture
def platform_account(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The platform's Exotel account is configured, and Exotel lists FREE_NUMBERS on it."""
    settings = get_settings()
    for name, value in PLATFORM.items():
        monkeypatch.setattr(settings, name, value)
    state: dict = {"listed": list(FREE_NUMBERS), "down": False, "requests": []}
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        if request.url.host == "recordings.exotel.com":
            return httpx.Response(200, content=b"ID3")
        if state["down"]:
            raise httpx.ConnectError("unreachable", request=request)
        phones = [{"PhoneNumber": "0" + n[3:], "FriendlyName": n} for n in state["listed"]]
        return httpx.Response(200, json={"IncomingPhoneNumbers": {"PhoneNumber": phones}})

    def factory(*a, **k):
        return real(transport=httpx.MockTransport(handler), timeout=k.get("timeout"))

    monkeypatch.setattr(exotel.httpx, "AsyncClient", factory)
    return state


@pytest.fixture
def mails(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    sent: list[dict] = []

    async def send(*, to_email, subject, html_body, **_kw):
        sent.append({"to": to_email, "subject": subject, "body": html_body})

    monkeypatch.setattr(platform_numbers, "send_email", send)
    monkeypatch.setattr(
        get_settings(), "platform_admin_emails", "ops@callplus.example, boss@callplus.example"
    )
    return sent


async def _tenant_id(client: AsyncClient, tokens: dict) -> uuid.UUID:
    return uuid.UUID((await client.get("/api/v1/tenants/me", headers=_auth(tokens))).json()["id"])


async def _make_admin(client: AsyncClient, slug: str = "root-co") -> dict:
    tokens = await _signup(client, slug)
    async with session_scope() as db:
        await db.execute(
            update(User).where(User.email == f"owner@{slug}.com").values(is_platform_admin=True)
        )
        await db.commit()
    return _auth(tokens)


async def _set_plan(tenant_id: uuid.UUID, tier: str, overrides: dict | None = None) -> None:
    async with session_scope() as db:
        tenant = await db.get(Tenant, tenant_id)
        tenant.plan_tier = tier
        tenant.plan_overrides = overrides or {}
        await db.commit()


async def _agent(client: AsyncClient, tokens: dict) -> str:
    made = await client.post("/api/v1/ai-agents", headers=_auth(tokens), json={"name": "Desk"})
    assert made.status_code == 201, made.text
    return made.json()["id"]


# ---- the workspace asks ---------------------------------------------------------------------


async def test_a_workspace_requests_lists_and_cancels(client: AsyncClient, mails):
    tokens = await _signup(client, "asker")
    h = _auth(tokens)
    made = await client.post(
        "/api/v1/phone-numbers/requests", headers=h, json={"note": "Mumbai if possible"}
    )
    assert made.status_code == 201, made.text
    body = made.json()
    assert set(body) == {
        "id",
        "status",
        "note",
        "admin_note",
        "phone_number",
        "created_at",
        "resolved_at",
    }
    assert (
        body["status"] == "pending"
        and body["note"] == "Mumbai if possible"
        and body["phone_number"] is None
    )
    # Every PLATFORM_ADMIN_EMAILS address hears about it.
    assert sorted(m["to"] for m in mails) == ["boss@callplus.example", "ops@callplus.example"]
    assert "Asker" in mails[0]["subject"] and "Mumbai if possible" in mails[0]["body"]

    again = await client.post("/api/v1/phone-numbers/requests", headers=h, json={"note": None})
    assert again.status_code == 409

    cancelled = await client.post(f"/api/v1/phone-numbers/requests/{body['id']}/cancel", headers=h)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["resolved_at"] is not None
    twice = await client.post(f"/api/v1/phone-numbers/requests/{body['id']}/cancel", headers=h)
    assert twice.status_code == 409

    second = await client.post("/api/v1/phone-numbers/requests", headers=h, json={})
    assert second.status_code == 201
    listed = (await client.get("/api/v1/phone-numbers/requests", headers=h)).json()
    assert [r["id"] for r in listed] == [second.json()["id"], body["id"]]  # newest first

    # Another workspace cannot see or cancel it.
    other = _auth(await _signup(client, "nosy"))
    assert (await client.get("/api/v1/phone-numbers/requests", headers=other)).json() == []
    assert (
        await client.post(f"/api/v1/phone-numbers/requests/{body['id']}/cancel", headers=other)
    ).status_code == 404
    assert (
        await client.post("/api/v1/phone-numbers/requests", headers=h, json={"note": "x" * 501})
    ).status_code == 422


async def test_a_request_never_fails_because_email_failed(client: AsyncClient, monkeypatch):
    async def broken(**_kw):
        raise RuntimeError("mail server down")

    monkeypatch.setattr(platform_numbers, "send_email", broken)
    monkeypatch.setattr(get_settings(), "platform_admin_emails", "ops@callplus.example")
    tokens = await _signup(client, "mailfail")
    made = await client.post("/api/v1/phone-numbers/requests", headers=_auth(tokens), json={})
    assert made.status_code == 201


async def test_the_free_plan_and_a_full_plan_cannot_request(client: AsyncClient, mails):
    tokens = await _signup(client, "freebie")
    tenant_id = await _tenant_id(client, tokens)
    await _set_plan(tenant_id, "free")
    refused = await client.post("/api/v1/phone-numbers/requests", headers=_auth(tokens), json={})
    assert refused.status_code == 422
    assert refused.json()["code"] == "plan_platform_number_unavailable"
    assert "paid plan" in refused.json()["detail"]

    await _set_plan(tenant_id, "starter", {"phone_numbers": 1})
    async with session_scope() as db:
        db.add(PhoneNumber(tenant_id=tenant_id, e164_number="+918000000099", provider="exotel"))
        await db.commit()
    full = await client.post("/api/v1/phone-numbers/requests", headers=_auth(tokens), json={})
    assert full.status_code == 422 and full.json()["code"] == "plan_phone_numbers_limit"
    assert mails == []


# ---- the super admin ------------------------------------------------------------------------


async def test_admin_routes_are_for_super_admins_only(client: AsyncClient):
    member = _auth(await _signup(client, "plain"))
    for method, path in (
        ("get", "/api/v1/platform/admin/exotel"),
        ("get", "/api/v1/platform/admin/number-requests"),
        ("post", f"/api/v1/platform/admin/number-requests/{uuid.uuid4()}/assign"),
        ("post", f"/api/v1/platform/admin/number-requests/{uuid.uuid4()}/decline"),
        ("post", f"/api/v1/platform/admin/tenants/{uuid.uuid4()}/numbers"),
        ("delete", f"/api/v1/platform/admin/numbers/{uuid.uuid4()}"),
    ):
        kwargs = {"json": {"e164": "+918000000010"}} if method == "post" else {}
        resp = await getattr(client, method)(path, headers=member, **kwargs)
        assert resp.status_code == 403, (path, resp.text)


async def test_exotel_status_when_unconfigured(client: AsyncClient, monkeypatch):
    admin = await _make_admin(client)
    body = (await client.get("/api/v1/platform/admin/exotel", headers=admin)).json()
    assert body["configured"] is False and body["stream_url"] is None
    assert set(body["missing"]) == {name for name, _ in exotel.PLATFORM_SETTINGS}
    assert body["numbers"] == [] and body["error"] is None and len(body["setup_steps"]) >= 4
    # A region outside the allowed list counts as missing.
    for name, value in PLATFORM.items():
        monkeypatch.setattr(get_settings(), name, value)
    monkeypatch.setattr(get_settings(), "exotel_platform_subdomain", "evil.example.com")
    body = (await client.get("/api/v1/platform/admin/exotel", headers=admin)).json()
    assert body["missing"] == ["EXOTEL_PLATFORM_SUBDOMAIN"] and body["configured"] is False


async def test_exotel_status_lists_numbers_and_survives_exotel_being_down(
    client: AsyncClient, platform_account
):
    admin = await _make_admin(client)
    tokens = await _signup(client, "holder")
    tenant_id = await _tenant_id(client, tokens)
    direct = await client.post(
        f"/api/v1/platform/admin/tenants/{tenant_id}/numbers",
        headers=admin,
        json={"e164": "+918000000010"},
    )
    assert direct.status_code == 201, direct.text

    body = (await client.get("/api/v1/platform/admin/exotel", headers=admin)).json()
    assert body["configured"] is True and body["missing"] == [] and body["error"] is None
    assert body["stream_url"].endswith(f"/ws/exotel?k={PLATFORM_KEY}")
    assert any(body["stream_url"] in step for step in body["setup_steps"])
    assert "platform-token" not in str(body) and "platform-key" not in str(body)
    by_number = {n["e164"]: n for n in body["numbers"]}
    assert set(by_number) == set(FREE_NUMBERS)
    assert (
        by_number["+918000000010"]["assigned"]
        and by_number["+918000000010"]["tenant_name"] == "Holder"
    )
    assert by_number["+918000000010"]["phone_number_id"] == direct.json()["id"]
    assert (
        not by_number["+918000000011"]["assigned"]
        and by_number["+918000000011"]["tenant_id"] is None
    )
    # Exotel's list was read with the platform's credentials.
    request = platform_account["requests"][-1]
    assert request.url.host == "api.in.exotel.com" and "/Accounts/callplus1/" in request.url.path

    platform_account["down"] = True
    down = await client.get("/api/v1/platform/admin/exotel", headers=admin)
    assert down.status_code == 200
    assert [n["e164"] for n in down.json()["numbers"]] == ["+918000000010"]
    assert "reach Exotel" in down.json()["error"]


async def test_admin_assigns_a_requested_number(client: AsyncClient, platform_account, mails):
    admin = await _make_admin(client)
    tokens = await _signup(client, "wanter")
    agent_id = await _agent(client, tokens)
    request_id = (
        await client.post(
            "/api/v1/phone-numbers/requests", headers=_auth(tokens), json={"note": "Pune"}
        )
    ).json()["id"]
    mails.clear()

    pending = (await client.get("/api/v1/platform/admin/number-requests", headers=admin)).json()
    (row,) = pending
    assert (
        row["id"] == request_id
        and row["tenant_slug"] == "wanter"
        and row["tenant_name"] == "Wanter"
    )
    assert row["requested_by_email"] == "owner@wanter.com" and row["note"] == "Pune"
    assert row["plan_tier"] == "legacy" and row["status"] == "pending"

    # A number that is not on the platform's account, or an agent of another workspace: refused.
    stranger = await _signup(client, "stranger")
    their_agent = await _agent(client, stranger)
    url = f"/api/v1/platform/admin/number-requests/{request_id}/assign"
    assert (
        await client.post(url, headers=admin, json={"e164": "+918000000077"})
    ).status_code == 422
    wrong_agent = await client.post(
        url, headers=admin, json={"e164": "+918000000011", "ai_agent_id": their_agent}
    )
    assert (
        wrong_agent.status_code == 422 and "not in this workspace" in wrong_agent.json()["detail"]
    )

    done = await client.post(
        url, headers=admin, json={"e164": "08000000011", "ai_agent_id": agent_id}
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "assigned" and done.json()["phone_number"] == "+918000000011"
    assert done.json()["resolved_at"] is not None
    assert [m["to"] for m in mails] == ["owner@wanter.com"] and "+918000000011" in mails[0]["body"]

    numbers = (await client.get("/api/v1/phone-numbers", headers=_auth(tokens))).json()
    (number,) = numbers
    assert number["e164_number"] == "+918000000011" and number["platform_owned"] is True
    assert number["provider"] == "exotel" and number["ai_agent_id"] == agent_id
    mine = (await client.get("/api/v1/phone-numbers/requests", headers=_auth(tokens))).json()
    assert mine[0]["status"] == "assigned" and mine[0]["phone_number"] == "+918000000011"

    # Not twice, and not the same number to anyone else.
    assert (
        await client.post(url, headers=admin, json={"e164": "+918000000012"})
    ).status_code == 409
    taken = await client.post(
        f"/api/v1/platform/admin/tenants/{await _tenant_id(client, stranger)}/numbers",
        headers=admin,
        json={"e164": "+918000000011"},
    )
    assert taken.status_code == 409
    assigned = (
        await client.get("/api/v1/platform/admin/number-requests?status=assigned", headers=admin)
    ).json()
    assert [r["id"] for r in assigned] == [request_id]
    assert (await client.get("/api/v1/platform/admin/number-requests", headers=admin)).json() == []
    async with session_scope() as db:
        actions = (await db.execute(select(AuditLog.action))).scalars().all()
        assert "phone_number.platform_assigned" in actions


async def test_assigning_respects_the_plan_limit(client: AsyncClient, platform_account):
    admin = await _make_admin(client)
    tokens = await _signup(client, "capped")
    tenant_id = await _tenant_id(client, tokens)
    await _set_plan(tenant_id, "starter", {"phone_numbers": 1})
    url = f"/api/v1/platform/admin/tenants/{tenant_id}/numbers"
    assert (
        await client.post(url, headers=admin, json={"e164": "+918000000010"})
    ).status_code == 201
    over = await client.post(url, headers=admin, json={"e164": "+918000000011"})
    assert over.status_code == 422 and "plan" in over.json()["detail"]


async def test_assigning_needs_the_platform_account(client: AsyncClient):
    admin = await _make_admin(client)
    tokens = await _signup(client, "early")
    url = f"/api/v1/platform/admin/tenants/{await _tenant_id(client, tokens)}/numbers"
    refused = await client.post(url, headers=admin, json={"e164": "+918000000010"})
    assert refused.status_code == 422 and "EXOTEL_PLATFORM_" in refused.json()["detail"]


async def test_when_exotel_is_down_a_well_formed_indian_number_can_still_be_assigned(
    client: AsyncClient, platform_account
):
    platform_account["down"] = True
    admin = await _make_admin(client)
    tokens = await _signup(client, "offline")
    url = f"/api/v1/platform/admin/tenants/{await _tenant_id(client, tokens)}/numbers"
    assert (await client.post(url, headers=admin, json={"e164": "+14155550100"})).status_code == 422
    ok = await client.post(url, headers=admin, json={"e164": "+918000000055"})
    assert ok.status_code == 201 and ok.json()["platform_owned"] is True


async def test_admin_declines_and_the_requester_hears(client: AsyncClient, mails):
    admin = await _make_admin(client)
    tokens = await _signup(client, "declined")
    request_id = (
        await client.post("/api/v1/phone-numbers/requests", headers=_auth(tokens), json={})
    ).json()["id"]
    mails.clear()
    url = f"/api/v1/platform/admin/number-requests/{request_id}/decline"
    resp = await client.post(url, headers=admin, json={"admin_note": "No Delhi numbers left"})
    assert resp.status_code == 200, resp.text
    assert (
        resp.json()["status"] == "declined" and resp.json()["admin_note"] == "No Delhi numbers left"
    )
    assert [m["to"] for m in mails] == ["owner@declined.com"] and "No Delhi numbers left" in mails[
        0
    ]["body"]
    assert (await client.post(url, headers=admin, json={})).status_code == 409
    mine = (await client.get("/api/v1/phone-numbers/requests", headers=_auth(tokens))).json()
    assert mine[0]["status"] == "declined" and mine[0]["admin_note"] == "No Delhi numbers left"


async def test_unassigning_frees_the_number_and_leaves_own_numbers_alone(
    client: AsyncClient, platform_account
):
    admin = await _make_admin(client)
    tokens, _key, _agent_id = await _workspace(client, "both-kinds", number="+918000000002")
    tenant_id = await _tenant_id(client, tokens)
    url = f"/api/v1/platform/admin/tenants/{tenant_id}/numbers"
    given = (await client.post(url, headers=admin, json={"e164": "+918000000010"})).json()
    own = next(
        n
        for n in (await client.get("/api/v1/phone-numbers", headers=_auth(tokens))).json()
        if not n["platform_owned"]
    )
    assert (
        await client.delete(f"/api/v1/platform/admin/numbers/{own['id']}", headers=admin)
    ).status_code == 404
    gone = await client.delete(f"/api/v1/platform/admin/numbers/{given['id']}", headers=admin)
    assert gone.status_code == 204
    left = (await client.get("/api/v1/phone-numbers", headers=_auth(tokens))).json()
    assert [n["e164_number"] for n in left] == ["+918000000002"]

    # Free again: the workspace itself can also hand a platform number back.
    again = await client.post(url, headers=admin, json={"e164": "+918000000010"})
    assert again.status_code == 201
    assert (
        await client.delete(f"/api/v1/phone-numbers/{again.json()['id']}", headers=_auth(tokens))
    ).status_code == 204
    status = (await client.get("/api/v1/platform/admin/exotel", headers=admin)).json()
    assert not {n["e164"]: n for n in status["numbers"]}["+918000000010"]["assigned"]
    async with session_scope() as db:
        actions = (await db.execute(select(AuditLog.action))).scalars().all()
        assert actions.count("phone_number.platform_unassigned") == 2


# ---- calls on a platform number -------------------------------------------------------------


async def _platform_workspace(client: AsyncClient, slug: str, e164: str = "+918000000010"):
    """A workspace with no Exotel account of its own and one number from CallPlus."""
    admin = await _make_admin(client, f"{slug}-root")
    tokens = await _signup(client, slug)
    agent_id = await _agent(client, tokens)
    tenant_id = await _tenant_id(client, tokens)
    resp = await client.post(
        f"/api/v1/platform/admin/tenants/{tenant_id}/numbers",
        headers=admin,
        json={"e164": e164, "ai_agent_id": agent_id},
    )
    assert resp.status_code == 201, resp.text
    return tokens, tenant_id, agent_id


async def test_an_inbound_call_on_the_platform_address_finds_the_workspace_by_the_dialled_number(
    client: AsyncClient, platform_account
):
    tokens, tenant_id, agent_id = await _platform_workspace(client, "inbound-p")
    resp = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start(PLATFORM_KEY, to="08000000010"),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["tenant_id"] == str(tenant_id)
    async with session_scope() as db:
        call = await db.get(Call, uuid.UUID(resp.json()["call_id"]))
        assert str(call.ai_agent_id) == agent_id and call.to_number == "+918000000010"

    # A number the platform has not assigned, or a workspace's own number, is not reached this way.
    free = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start(PLATFORM_KEY, call_sid="c2", to="08000000011"),
    )
    assert free.status_code == 404
    _own_tokens, _own_key, _ = await _workspace(client, "own-line", number="+918000000002")
    own = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start(PLATFORM_KEY, call_sid="c3", to="08000000002"),
    )
    assert own.status_code == 404


async def test_a_workspaces_own_address_never_reaches_a_platform_number(
    client: AsyncClient, platform_account
):
    admin = await _make_admin(client)
    tokens, key, agent_id = await _workspace(client, "mixed", number="+918000000002")
    tenant_id = await _tenant_id(client, tokens)
    given = await client.post(
        f"/api/v1/platform/admin/tenants/{tenant_id}/numbers",
        headers=admin,
        json={"e164": "+918000000010", "ai_agent_id": agent_id},
    )
    assert given.status_code == 201
    resp = await client.post(
        "/api/v1/internal/exotel/start", headers=_internal(), json=_start(key, to="08000000010")
    )
    assert resp.status_code == 404
    # Its own number still works on its own address.
    ok = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start(key, call_sid="c9", to="08000000002"),
    )
    assert ok.status_code == 200


async def test_a_platform_key_that_does_not_match_is_refused(client: AsyncClient, platform_account):
    await _platform_workspace(client, "wrong-key")
    resp = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start("platform-stream-key-0123456789abcdeX", to="08000000010"),
    )
    assert resp.status_code == 403


async def test_an_ai_call_goes_out_from_a_platform_number_on_the_platform_account(
    client: AsyncClient, platform_account, monkeypatch
):
    sent = _exotel_dials(monkeypatch)
    tokens, tenant_id, agent_id = await _platform_workspace(client, "outbound-p")
    resp = await client.post(
        "/api/v1/calls",
        headers=_auth(tokens),
        json={
            "direction": "outbound",
            "to_number": "+919800000001",
            "from_number": "+918000000010",
            "ai_agent_id": agent_id,
        },
    )
    assert resp.status_code == 201, resp.text
    (request,) = sent
    assert request["url"] == "https://api.in.exotel.com/v1/Accounts/callplus1/Calls/connect.json"
    assert request["auth"] == ("platform-key", "platform-token")
    assert request["data"]["CallerId"] == "08000000010"
    assert request["data"]["Url"] == "http://my.exotel.com/callplus1/exoml/start_voice/999111"

    # When answered, the stream on the platform address joins the same call.
    answered = await client.post(
        "/api/v1/internal/exotel/start",
        headers=_internal(),
        json=_start(
            PLATFORM_KEY, call_sid="ex-out-1", **{"from": "09800000001", "to": "08000000010"}
        ),
    )
    assert answered.status_code == 200 and answered.json()["call_id"] == resp.json()["id"]

    # Without the platform account, the owner is told plainly.
    for name in PLATFORM:
        monkeypatch.setattr(get_settings(), name, "")
    refused = await client.post(
        "/api/v1/calls",
        headers=_auth(tokens),
        json={
            "direction": "outbound",
            "to_number": "+919800000002",
            "from_number": "+918000000010",
            "ai_agent_id": agent_id,
        },
    )
    assert refused.status_code == 424 and "platform's Exotel account" in refused.json()["detail"]


async def test_a_platform_call_recording_is_fetched_with_the_platform_account(
    client: AsyncClient, platform_account
):
    tokens, tenant_id, agent_id = await _platform_workspace(client, "rec-p")
    async with session_scope() as db:
        call = Call(
            tenant_id=tenant_id,
            ai_agent_id=uuid.UUID(agent_id),
            direction="inbound",
            status="completed",
            from_number="+919800000001",
            to_number="+918000000010",
            recording_url="https://recordings.exotel.com/callplus1/rec.mp3",
        )
        db.add(call)
        await db.commit()
        call_id = call.id
    resp = await client.get(f"/api/v1/calls/{call_id}/recording", headers=_auth(tokens))
    assert resp.status_code == 200 and resp.content == b"ID3"
    fetched = platform_account["requests"][-1]
    assert fetched.url.host == "recordings.exotel.com"
    expected = "Basic " + base64.b64encode(b"platform-key:platform-token").decode()
    assert fetched.headers["authorization"] == expected


async def test_integrations_setup_counts_a_platform_number_as_ready_for_calls(
    client: AsyncClient, platform_account
):
    tokens, _tenant_id, _agent_id = await _platform_workspace(client, "setup-p")
    body = (await client.get("/api/v1/integrations/setup", headers=_auth(tokens))).json()
    assert body["items"][0]["id"] == "exotel" and body["items"][0]["connected"] is True
