"""SMS through Vobiz: sending, setup, test SMS and the signed inbound webhook.
Every Vobiz HTTP call is mocked through the shared outbound transport; no network."""

import hashlib
import hmac
import json

import pytest
from app.core.config import get_settings
from app.integrations.channel_senders import ChannelSendError, send_sms_message
from app.services import vobiz
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import ChannelSettings, Conversation, Message, UsageEvent
from tests.test_call_control import _auth, _signup
from tests.test_oauth import MockProviders, providers, tenant_id_of  # noqa: F401  (fixtures)

API = "https://api.vobiz.test"
SEND = f"{API}/api/v1/Account/MA_OWN/Sms/Message/"
HOOK = f"{API}/api/v1/Account/MA_OWN/Sms/Webhook/"
PUBLIC = "https://api.test"


@pytest.fixture
def vobiz_env(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "vobiz_api_base_url", API)
    monkeypatch.setattr(s, "public_base_url", PUBLIC)
    for attr in ("vobiz_platform_auth_id", "vobiz_platform_auth_token", "vobiz_platform_stream_key"):
        monkeypatch.setattr(s, attr, "")
    return s


async def _workspace_with_vobiz(client: AsyncClient, db: AsyncSession, slug: str) -> tuple[dict, object]:
    tokens = await _signup(client, slug=slug, email=f"o@{slug}.com")
    tenant_id = await tenant_id_of(db, slug)
    await vobiz.connect(db, tenant_id, auth_id="MA_OWN", auth_token="tok-own")
    await db.commit()
    return tokens, tenant_id


def _sent(mock: MockProviders) -> list[dict]:
    return [json.loads(r.content) for r in mock.calls_to("POST", SEND)]


# ---------------------------------------------------------------- setup


async def test_sms_setup_needs_vobiz_first(client: AsyncClient, vobiz_env, providers) -> None:
    tokens = await _signup(client, slug="sms-none", email="o@sms-none.com")
    got = (await client.get("/api/v1/integrations/sms", headers=_auth(tokens))).json()
    assert got["account"] is None and "Connect your Vobiz account" in got["message"]
    put = await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+14155550100"})
    assert put.status_code == 409
    test = await client.post("/api/v1/integrations/sms/test", headers=_auth(tokens), json={"to": "+919811112222"})
    assert test.status_code == 422 and "Vobiz" in test.json()["detail"]
    assert not providers.calls


async def test_save_number_sender_registers_a_signed_reply_webhook(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, "sms-num")
    providers.add("POST", HOOK, {"id": "wh-1"}, status=201)
    resp = await client.put(
        "/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+1 (415) 555-0100"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["account"] == "own" and body["sender"] == "+14155550100" and body["enabled"] is True
    assert body["replies"] is True and body["message"] is None

    hook = providers.calls_to("POST", HOOK)
    assert len(hook) == 1
    assert hook[0].headers["x-auth-id"] == "MA_OWN" and hook[0].headers["x-auth-token"] == "tok-own"
    sent = json.loads(hook[0].content)
    row = (
        await db_session.execute(
            select(ChannelSettings).where(ChannelSettings.tenant_id == tenant_id, ChannelSettings.channel == "sms")
        )
    ).scalar_one()
    assert sent["url"] == f"{PUBLIC}/api/v1/webhooks/vobiz/sms/{row.public_key}"
    assert "message.received" in sent["events"] and len(sent["secret"]) >= 32
    assert sent["secret"] not in json.dumps(row.config)  # the secret is stored encrypted only

    # saving again does not subscribe twice
    again = await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+14155550100"})
    assert again.status_code == 200 and len(providers.calls_to("POST", HOOK)) == 1


async def test_dlt_header_needs_its_ids_and_they_are_validated(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens, _ = await _workspace_with_vobiz(client, db_session, "sms-dlt")
    missing = await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "acmein"})
    assert missing.status_code == 422 and "DLT entity ID" in missing.json()["detail"]
    bad = await client.put(
        "/api/v1/integrations/sms",
        headers=_auth(tokens),
        json={"sender": "ACMEIN", "dlt_entity_id": "abc", "dlt_template_id": "1107160000000000001"},
    )
    assert bad.status_code == 422
    ok = await client.put(
        "/api/v1/integrations/sms",
        headers=_auth(tokens),
        json={"sender": "acmein", "dlt_entity_id": "1101000000000000001", "dlt_template_id": "1107160000000000001"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["sender"] == "ACMEIN" and ok.json()["sender_is_header"] is True
    assert ok.json()["replies"] is False  # DLT headers are one-way: no webhook
    assert not providers.calls_to("POST", HOOK)


# ---------------------------------------------------------------- sending


async def test_test_sms_goes_through_vobiz_with_dlt_ids_and_is_metered(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, "sms-send")
    await client.put(
        "/api/v1/integrations/sms",
        headers=_auth(tokens),
        json={"sender": "ACMEIN", "dlt_entity_id": "1101000000000000001", "dlt_header_id": "1105000000000000009", "dlt_template_id": "1107160000000000001"},
    )
    providers.add("POST", SEND, {"id": "msg-123", "status": "sent"}, status=201)
    resp = await client.post(
        "/api/v1/integrations/sms/test",
        headers=_auth(tokens),
        json={"to": "98111 12222", "text": "Your booking is confirmed - Acme"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"sent": True, "message_id": "msg-123"}
    [body] = _sent(providers)
    assert body["from"] == "ACMEIN" and body["to"] == ["+919811112222"]
    assert body["text"] == "Your booking is confirmed - Acme"
    assert body["dltEntityId"] == "1101000000000000001" and body["dltHeaderId"] == "1105000000000000009"
    assert body["dltTemplateId"] == "1107160000000000001" and body["idempotencyKey"]
    call = providers.calls_to("POST", SEND)[0]
    assert call.headers["x-auth-id"] == "MA_OWN" and call.headers["x-auth-token"] == "tok-own"
    usage = (
        await db_session.execute(select(UsageEvent).where(UsageEvent.tenant_id == tenant_id, UsageEvent.metric == "sms"))
    ).scalars().all()
    assert [u.quantity for u in usage] == [1]


async def test_vobiz_refusal_is_explained_and_not_charged(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, "sms-refuse")
    await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+14155550100"})
    providers.add("POST", SEND, {"error": "kyc_required", "message": "Complete KYC first"}, status=403)
    with pytest.raises(ChannelSendError, match="KYC"):
        await send_sms_message(db_session, tenant_id, to="+14155550111", from_=None, body="hi")
    await db_session.commit()
    usage = (
        await db_session.execute(select(UsageEvent).where(UsageEvent.tenant_id == tenant_id, UsageEvent.metric == "sms"))
    ).scalars().all()
    assert usage == []


async def test_indian_recipient_without_dlt_is_refused_before_calling_vobiz(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, "sms-india")
    row = ChannelSettings(tenant_id=tenant_id, channel="sms", enabled=True, config={"from_number": "ACMEIN"})
    db_session.add(row)
    await db_session.commit()
    with pytest.raises(ChannelSendError, match="DLT"):
        await send_sms_message(db_session, tenant_id, to="+919811112222", from_=None, body="hi")
    assert not providers.calls_to("POST", SEND)


# ---------------------------------------------------------------- inbound


async def _setup_replies(client, db_session, providers, slug):
    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, slug)
    providers.add("POST", HOOK, {"id": "wh-1"}, status=201)
    await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+14155550100"})
    secret = json.loads(providers.calls_to("POST", HOOK)[0].content)["secret"]
    row = (
        await db_session.execute(
            select(ChannelSettings).where(ChannelSettings.tenant_id == tenant_id, ChannelSettings.channel == "sms")
        )
    ).scalar_one()
    return tenant_id, row.public_key, secret


def _signed(secret: str, payload: dict) -> tuple[bytes, dict]:
    raw = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Webhook-Signature": sig, "X-Webhook-Event": payload["event"], "Content-Type": "application/json"}


async def test_inbound_sms_lands_in_the_inbox_and_bad_signatures_are_refused(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    tenant_id, key, secret = await _setup_replies(client, db_session, providers, "sms-in")
    payload = {
        "event": "message.received",
        "timestamp": "2026-12-05T10:00:00Z",
        "data": {"id": "in-1", "from": "+14155550111", "to": "+14155550100", "text": "Is the shop open today?"},
    }
    raw, headers = _signed(secret, payload)
    url = f"/api/v1/webhooks/vobiz/sms/{key}"

    forged = await client.post(url, content=raw, headers={**headers, "X-Webhook-Signature": "0" * 64})
    assert forged.status_code == 403
    unknown = await client.post("/api/v1/webhooks/vobiz/sms/nope", content=raw, headers=headers)
    assert unknown.status_code == 404

    ok = await client.post(url, content=raw, headers=headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "ok"
    conv = (
        await db_session.execute(select(Conversation).where(Conversation.tenant_id == tenant_id))
    ).scalars().all()
    assert len(conv) == 1 and conv[0].channel.value == "sms"
    texts = (
        await db_session.execute(select(Message.text).where(Message.conversation_id == conv[0].id))
    ).scalars().all()
    assert "Is the shop open today?" in texts

    dup = await client.post(url, content=raw, headers=headers)
    assert dup.json()["status"] == "duplicate"


async def test_delivery_reports_are_acknowledged(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    _, key, secret = await _setup_replies(client, db_session, providers, "sms-dlr")
    raw, headers = _signed(
        secret,
        {"event": "message.delivered", "timestamp": "t", "data": {"messageId": "m1", "data": {"status": "delivered"}}},
    )
    out = await client.post(f"/api/v1/webhooks/vobiz/sms/{key}", content=raw, headers=headers)
    assert out.status_code == 200 and out.json() == {"status": "ok", "event": "message.delivered"}


async def test_follow_ups_use_the_chosen_sms_sender(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession
) -> None:
    from app.services.follow_up import _sms_from

    tokens, tenant_id = await _workspace_with_vobiz(client, db_session, "sms-fu")
    assert (await _sms_from(db_session, tenant_id))[0] is None  # no sender chosen yet
    await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "ACMEIN", "dlt_entity_id": "1101", "dlt_template_id": "1107"})
    # DLT ids must be real ids (digits, 6+); the save above is refused and nothing is chosen
    assert (await _sms_from(db_session, tenant_id))[0] is None
    providers.add("POST", HOOK, {"id": "wh"}, status=201)
    await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+14155550100"})
    db_session.expire_all()
    assert (await _sms_from(db_session, tenant_id)) == ("+14155550100", None)



async def test_callplus_number_texts_through_the_platform_account_only_for_that_workspace(
    client: AsyncClient, vobiz_env, providers: MockProviders, db_session: AsyncSession, monkeypatch
) -> None:
    from packages.database.models import PhoneNumber

    monkeypatch.setattr(vobiz_env, "vobiz_platform_auth_id", "MA_PLATFORM")
    monkeypatch.setattr(vobiz_env, "vobiz_platform_auth_token", "tok-platform")
    monkeypatch.setattr(vobiz_env, "vobiz_platform_stream_key", "stream")
    tokens = await _signup(client, slug="sms-plat", email="o@sms-plat.com")
    other = await _signup(client, slug="sms-plat2", email="o@sms-plat2.com")
    tenant_id = await tenant_id_of(db_session, "sms-plat")
    db_session.add(PhoneNumber(tenant_id=tenant_id, e164_number="+918069000001", provider="vobiz", platform_owned=True))
    await db_session.commit()

    mine = (await client.get("/api/v1/integrations/sms", headers=_auth(tokens))).json()
    assert mine["account"] == "platform" and mine["numbers"] == ["+918069000001"]
    # a workspace without a CallPlus number does not get CallPlus's account
    assert (await client.get("/api/v1/integrations/sms", headers=_auth(other))).json()["account"] is None

    send = f"{API}/api/v1/Account/MA_PLATFORM/Sms/Message/"
    providers.add("POST", send, {"id": "plat-1"}, status=201)
    saved = await client.put("/api/v1/integrations/sms", headers=_auth(tokens), json={"sender": "+918069000001"})
    assert saved.status_code == 200 and saved.json()["replies"] is False  # no webhook on CallPlus's account
    out = await client.post("/api/v1/integrations/sms/test", headers=_auth(tokens), json={"to": "+14155550111"})
    assert out.status_code == 200, out.text
    call = providers.calls_to("POST", send)[0]
    assert call.headers["x-auth-id"] == "MA_PLATFORM"
    assert json.loads(call.content)["from"] == "+918069000001"
    assert not providers.calls_to("POST", f"{API}/api/v1/Account/MA_PLATFORM/Sms/Webhook/")
