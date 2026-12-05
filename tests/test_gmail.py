"""Gmail connection (OAuth, gmail.send) and the AI agent's send_email tool.
Every Google HTTP call is mocked through the shared OAuth transport; no network."""

import base64
import email
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
from app.core.crypto import decrypt_secret
from app.integrations.oauth.tokens import get_connection
from app.services.agent_engine import _enabled_tools_for_agent
from app.services.mailbox import get_mailbox
from app.tools.context import ToolContext
from app.tools.registry import TOOL_REGISTRY, execute_tool
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import AIAgent, AIAgentTool, Customer, CustomerActivity
from packages.database.models.email_suppression import EmailSuppression
from tests.test_call_control import _auth, _signup
from tests.test_oauth import (  # noqa: F401  (fixtures)
    FRONT,
    PUBLIC,
    MockProviders,
    authorize,
    callback,
    creds,
    providers,
    redirect_query,
    state_of,
    tenant_id_of,
)

GMAIL_SEND = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


def gmail_mocks(mock: MockProviders) -> None:
    mock.add(
        "POST",
        "https://oauth2.googleapis.com/token",
        {
            "access_token": "gm-access-1",
            "refresh_token": "gm-refresh-1",
            "expires_in": 3600,
            "scope": "openid email https://www.googleapis.com/auth/gmail.send",
        },
    )
    mock.add(
        "GET",
        "https://openidconnect.googleapis.com/v1/userinfo",
        {"email": "sales@shop.test", "sub": "g-55", "name": "Shop Sales"},
    )


async def connect_gmail(client: AsyncClient, tokens: dict, mock: MockProviders) -> httpx.Response:
    gmail_mocks(mock)
    url = await authorize(client, tokens, "gmail")
    return await callback(client, "gmail", code="gm-code", state=state_of(url))


# ---------------------------------------------------------------- connect / disconnect


async def test_gmail_authorize_asks_for_gmail_send_offline(client: AsyncClient, creds, providers) -> None:
    tokens = await _signup(client, slug="gm-auth", email="o@gmauth.com")
    url = await authorize(client, tokens, "gmail")
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "https://www.googleapis.com/auth/gmail.send" in q["scope"][0].split()
    assert q["redirect_uri"] == [f"{PUBLIC}/api/v1/oauth/gmail/callback"]
    # offline + consent is what makes Google hand back a refresh token
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["code_challenge_method"] == ["S256"]


async def test_gmail_callback_stores_encrypted_refresh_token_and_becomes_the_mailbox(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens = await _signup(client, slug="gm-cb", email="o@gmcb.com")
    resp = await connect_gmail(client, tokens, providers)
    assert resp.headers["location"] == f"{FRONT}/integrations/hub?connected=gmail"

    sent = parse_qs(providers.calls_to("POST", "https://oauth2.googleapis.com/token")[0].content.decode())
    assert sent["redirect_uri"] == [f"{PUBLIC}/api/v1/oauth/gmail/callback"] and sent["code"] == ["gm-code"]

    tenant_id = await tenant_id_of(db_session, "gm-cb")
    conn = await get_connection(db_session, tenant_id, "gmail")
    assert conn.status == "connected" and conn.account_email == "sales@shop.test"
    assert "gm-refresh-1" not in conn.encrypted_refresh_token  # encrypted at rest
    assert decrypt_secret(conn.encrypted_refresh_token) == "gm-refresh-1"
    assert decrypt_secret(conn.encrypted_access_token) == "gm-access-1"

    box = await get_mailbox(db_session, tenant_id)
    assert box is not None and box.mode == "gmail" and box.status == "connected"
    assert box.from_email == "sales@shop.test"

    listing = {p["provider"]: p for p in (await client.get("/api/v1/oauth/providers", headers=_auth(tokens))).json()}
    assert listing["gmail"]["connected"] and "gm-refresh-1" not in str(listing)


async def test_gmail_callback_with_a_forged_state_connects_nothing(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    await _signup(client, slug="gm-forge", email="o@gmforge.com")
    gmail_mocks(providers)
    resp = await callback(client, "gmail", code="gm-code", state="not-a-real-state")
    assert redirect_query(resp)["error"] == "invalid_state"
    assert not providers.calls_to("POST", "https://oauth2.googleapis.com/token")
    assert await get_mailbox(db_session, await tenant_id_of(db_session, "gm-forge")) is None


async def test_gmail_disconnect_revokes_and_removes_the_mailbox(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens = await _signup(client, slug="gm-dc", email="o@gmdc.com")
    await connect_gmail(client, tokens, providers)
    providers.add("POST", "https://oauth2.googleapis.com/revoke", {})
    out = await client.delete("/api/v1/oauth/gmail", headers=_auth(tokens))
    assert out.status_code in (200, 204), out.text
    revoke = providers.calls_to("POST", "https://oauth2.googleapis.com/revoke")
    assert revoke and parse_qs(revoke[0].content.decode())["token"] == ["gm-refresh-1"]
    tenant_id = await tenant_id_of(db_session, "gm-dc")
    db_session.expire_all()
    assert await get_connection(db_session, tenant_id, "gmail") is None
    assert await get_mailbox(db_session, tenant_id) is None


# ---------------------------------------------------------------- send_email tool


async def _workspace_with_gmail(client, providers, db_session, slug: str) -> tuple[uuid.UUID, Customer]:
    tokens = await _signup(client, slug=slug, email=f"o@{slug}.com")
    await connect_gmail(client, tokens, providers)
    tenant_id = await tenant_id_of(db_session, slug)
    customer = Customer(tenant_id=tenant_id, name="Asha", phone="+919811112222", email="asha@example.com")
    db_session.add(customer)
    await db_session.commit()
    return tenant_id, customer


def _ctx(db, tenant_id, customer_id, conversation_id=None) -> ToolContext:
    return ToolContext(
        db=db, tenant_id=tenant_id, agent_id=None, call_id=None,
        conversation_id=conversation_id or uuid.uuid4(), customer_id=customer_id,
    )


def _sent_message(request: httpx.Request) -> email.message.Message:
    raw = httpx.Response(200, content=request.content).json()["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw.encode()))


async def test_send_email_tool_sends_through_the_connected_gmail(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tenant_id, customer = await _workspace_with_gmail(client, providers, db_session, "gm-send")
    providers.add("POST", GMAIL_SEND, {"id": "gmail-msg-1"})
    assert "send_email" in TOOL_REGISTRY

    result = await execute_tool(
        "send_email",
        _ctx(db_session, tenant_id, customer.id),
        {"to": "Ravi@Example.com", "subject": "Your booking details", "body": "Hi Ravi,\nSee you at 4pm.\n- Shop"},
    )
    assert result == {"sent": True, "to": "ravi@example.com", "from": "sales@shop.test"}

    call = providers.calls_to("POST", GMAIL_SEND)[0]
    assert call.headers["authorization"] == "Bearer gm-access-1"
    mime = _sent_message(call)
    assert mime["To"] == "ravi@example.com" and mime["Subject"] == "Your booking details"
    assert "sales@shop.test" in mime["From"]
    plain = next(p for p in mime.walk() if p.get_content_type() == "text/plain")
    assert "See you at 4pm." in plain.get_payload(decode=True).decode()

    activity = (
        await db_session.execute(select(CustomerActivity).where(CustomerActivity.customer_id == customer.id))
    ).scalar_one()
    assert activity.type == "EMAIL_SENT" and activity.extra["to"] == "ravi@example.com"
    assert activity.extra["provider"] == "gmail"


async def test_send_email_defaults_to_the_address_on_the_customer_record(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tenant_id, customer = await _workspace_with_gmail(client, providers, db_session, "gm-default")
    providers.add("POST", GMAIL_SEND, {"id": "gmail-msg-2"})
    result = await execute_tool(
        "send_email", _ctx(db_session, tenant_id, customer.id), {"subject": "Details", "body": "Here you go."}
    )
    assert result["sent"] is True and result["to"] == "asha@example.com"


async def test_send_email_without_a_connected_mailbox_never_falls_back(
    db_session: AsyncSession, providers: MockProviders
) -> None:
    from packages.database.models import Tenant

    tenant = Tenant(name="NoMail", slug=f"nomail-{uuid.uuid4().hex[:6]}")
    db_session.add(tenant)
    await db_session.commit()
    result = await execute_tool(
        "send_email", _ctx(db_session, tenant.id, None), {"to": "a@b.com", "subject": "x", "body": "y"}
    )
    assert "No email account is connected" in result["error"]
    assert not providers.calls


async def test_send_email_refuses_bad_or_suppressed_addresses_and_caps_a_conversation(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tenant_id, customer = await _workspace_with_gmail(client, providers, db_session, "gm-guard")
    providers.add("POST", GMAIL_SEND, {"id": "gmail-msg-3"})
    ctx = _ctx(db_session, tenant_id, customer.id)

    bad = await execute_tool("send_email", ctx, {"to": "ravi at example dot com", "subject": "s", "body": "b"})
    assert "error" in bad
    injected = await execute_tool("send_email", ctx, {"to": "a@b.com, c@d.com", "subject": "s", "body": "b"})
    assert "error" in injected

    db_session.add(EmailSuppression(tenant_id=tenant_id, email="gone@example.com", reason="unsubscribed", source="staff"))
    await db_session.commit()
    suppressed = await execute_tool("send_email", ctx, {"to": "gone@example.com", "subject": "s", "body": "b"})
    assert "unsubscribed" in suppressed["error"]
    assert not providers.calls_to("POST", GMAIL_SEND)

    for _ in range(3):
        assert (await execute_tool("send_email", ctx, {"to": "ok@example.com", "subject": "s", "body": "b"}))["sent"]
    capped = await execute_tool("send_email", ctx, {"to": "ok@example.com", "subject": "s", "body": "b"})
    assert "Already sent 3" in capped["error"]
    assert len(providers.calls_to("POST", GMAIL_SEND)) == 3
    # a new conversation starts fresh
    other = _ctx(db_session, tenant_id, customer.id)
    assert (await execute_tool("send_email", other, {"to": "ok@example.com", "subject": "s", "body": "b"}))["sent"]


async def test_gmail_refusing_the_message_is_reported_and_not_counted(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tenant_id, customer = await _workspace_with_gmail(client, providers, db_session, "gm-refuse")
    providers.add("POST", GMAIL_SEND, {"error": {"message": "nope"}}, status=403)
    result = await execute_tool(
        "send_email", _ctx(db_session, tenant_id, customer.id), {"to": "x@example.com", "subject": "s", "body": "b"}
    )
    assert "not sent" in result["error"] and "403" in result["error"]
    count = (
        await db_session.execute(select(CustomerActivity).where(CustomerActivity.customer_id == customer.id))
    ).scalars().all()
    assert count == []


async def test_agents_get_send_email_only_when_a_mailbox_is_connected(
    client: AsyncClient, creds, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens = await _signup(client, slug="gm-agent", email="o@gm-agent.com")
    tenant_id = await tenant_id_of(db_session, "gm-agent")
    agent = (await db_session.execute(select(AIAgent).where(AIAgent.tenant_id == tenant_id))).scalars().first()
    if agent is None:
        agent = AIAgent(tenant_id=tenant_id, name="Ritu")
        db_session.add(agent)
        await db_session.commit()

    agent_id = agent.id

    def names(tools):
        return {t["function"]["name"] for t in tools}

    assert "send_email" not in names(await _enabled_tools_for_agent(db_session, agent_id))
    await connect_gmail(client, tokens, providers)
    db_session.expire_all()
    assert "send_email" in names(await _enabled_tools_for_agent(db_session, agent_id))

    # switched off for this agent: stays off even with Gmail connected
    db_session.add(AIAgentTool(tenant_id=tenant_id, agent_id=agent_id, tool_name="send_email", enabled=False))
    await db_session.commit()
    assert "send_email" not in names(await _enabled_tools_for_agent(db_session, agent_id))
