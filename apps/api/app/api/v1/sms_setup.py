"""Integrations > SMS: one card's worth of setup for texting through Vobiz.

GET shows whether SMS can work and what is saved; PUT saves the sender and the
India DLT ids (and, on the workspace's own Vobiz account, subscribes a webhook so
replies reach the inbox); POST /test sends one real SMS so people see it work.
The inbound webhook is signed by Vobiz with the per-workspace secret."""

import json
import logging
import uuid

from app.core.audit import log_audit_event
from app.core.crypto import encrypt_secret
from app.core.deps import RequestContext, get_db, require_permission
from app.core.permissions import Permissions
from app.core.rate_limit_ip import ip_rate_limit
from app.integrations.channel_senders import ChannelSendError, send_sms_message
from app.services import channels as svc
from app.services import vobiz_sms
from app.services.customer_lookup import find_or_create_customer_by_phone
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import ChannelSettings, ConversationChannel, PhoneNumber, Tenant

logger = logging.getLogger(__name__)
router = APIRouter(tags=["integrations"])


class SmsSetupRead(BaseModel):
    account: str | None  # own | platform | None
    enabled: bool
    sender: str | None
    sender_is_header: bool
    dlt_entity_id: str | None = None
    dlt_header_id: str | None = None
    dlt_template_id: str | None = None
    numbers: list[str]
    replies: bool
    message: str | None


class SmsSetupUpdate(BaseModel):
    enabled: bool = True
    sender: str = Field(min_length=1, max_length=20)
    dlt_entity_id: str | None = Field(default=None, max_length=40)
    dlt_header_id: str | None = Field(default=None, max_length=40)
    dlt_template_id: str | None = Field(default=None, max_length=40)


class SmsTestRequest(BaseModel):
    to: str = Field(min_length=6, max_length=20)
    text: str | None = Field(default=None, max_length=640)


async def _read(db: AsyncSession, tenant_id: uuid.UUID) -> SmsSetupRead:
    account = await vobiz_sms.account_for(db, tenant_id)
    row = await vobiz_sms.sms_settings(db, tenant_id)
    config = dict(row.config or {}) if row is not None else {}
    numbers = list(
        (await db.execute(select(PhoneNumber.e164_number).where(PhoneNumber.tenant_id == tenant_id))).scalars().all()
    )
    sender = config.get("from_number")
    replies = bool(row is not None and row.public_key and config.get("webhook_registered"))
    if account is None:
        message = "Connect your Vobiz account (Phone lines > Vobiz) first. SMS is sent from it."
    elif not sender:
        message = "Choose who your SMS comes from, then send yourself a test."
    elif row is not None and not row.enabled:
        message = "SMS is switched off. Turn it on to send texts."
    else:
        message = None
    return SmsSetupRead(
        account=("own" if account.own else "platform") if account else None,
        enabled=bool(row is not None and row.enabled),
        sender=sender,
        sender_is_header=bool(sender and vobiz_sms.is_header(sender)),
        dlt_entity_id=config.get("dlt_entity_id"),
        dlt_header_id=config.get("dlt_header_id"),
        dlt_template_id=config.get("dlt_template_id"),
        numbers=numbers,
        replies=replies,
        message=message,
    )


@router.get("/integrations/sms", response_model=SmsSetupRead)
async def get_sms_setup(
    ctx: RequestContext = Depends(require_permission(Permissions.INTEGRATIONS_READ)),
    db: AsyncSession = Depends(get_db),
) -> SmsSetupRead:
    return await _read(db, ctx.tenant_id)


@router.put("/integrations/sms", response_model=SmsSetupRead)
async def save_sms_setup(
    payload: SmsSetupUpdate,
    ctx: RequestContext = Depends(require_permission(Permissions.INTEGRATIONS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> SmsSetupRead:
    account = await vobiz_sms.account_for(db, ctx.tenant_id)
    if account is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Connect your Vobiz account under Integrations first.")
    try:
        sender = vobiz_sms.normalize_sender(payload.sender)
        dlt = vobiz_sms.clean_dlt(payload.model_dump())
    except vobiz_sms.SmsError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if vobiz_sms.is_header(sender) and not (dlt.get("dlt_entity_id") and dlt.get("dlt_template_id")):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A DLT sender header needs your DLT entity ID and template ID (from your DLT portal).",
        )

    row = await vobiz_sms.sms_settings(db, ctx.tenant_id)
    if row is None:
        row = ChannelSettings(tenant_id=ctx.tenant_id, channel="sms", enabled=False, config={})
        db.add(row)
    previous = dict(row.config or {})
    config = {"from_number": sender, **dlt}
    row.enabled = payload.enabled

    # Replies only exist for real numbers on the workspace's own account.
    if account.own and not vobiz_sms.is_header(sender):
        if row.public_key is None:
            row.public_key = svc.new_public_key()
        creds = svc.load_credentials(row)
        if not creds.get("webhook_secret"):
            creds["webhook_secret"] = vobiz_sms.new_webhook_secret()
            row.encrypted_credentials = encrypt_secret(json.dumps(creds))
            previous.pop("webhook_registered", None)
        if previous.get("webhook_registered"):
            config["webhook_registered"] = previous["webhook_registered"]
        else:
            registered = await vobiz_sms.register_webhook(
                account, url=vobiz_sms.webhook_url(row.public_key), secret=creds["webhook_secret"]
            )
            if registered:
                config["webhook_registered"] = registered
    row.config = config
    await log_audit_event(
        db,
        tenant_id=ctx.tenant_id,
        actor_user_id=ctx.user_id,
        action="sms.setup_saved",
        resource_type="channel_settings",
        resource_id=None,
        extra={"sender": sender, "enabled": payload.enabled, "dlt": bool(dlt)},
    )
    await db.commit()
    return await _read(db, ctx.tenant_id)


@router.post("/integrations/sms/test")
async def send_test_sms(
    payload: SmsTestRequest,
    ctx: RequestContext = Depends(require_permission(Permissions.INTEGRATIONS_MANAGE)),
    db: AsyncSession = Depends(get_db),
) -> dict:
    tenant = await db.get(Tenant, ctx.tenant_id)
    text = (payload.text or "").strip() or f"Test SMS from {tenant.name if tenant else 'CallPlus'}. Your SMS is set up."
    try:
        message_id = await send_sms_message(db, ctx.tenant_id, to=payload.to, from_=None, body=text)
    except ChannelSendError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    await db.commit()
    return {"sent": True, "message_id": message_id}


# ---------------------------------------------------------------- Vobiz -> us


@router.post(
    "/webhooks/vobiz/sms/{public_key}",
    dependencies=[Depends(ip_rate_limit("vobiz-sms-webhook", limit=600))],
)
async def vobiz_sms_webhook(public_key: str, request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    row = (
        await db.execute(
            select(ChannelSettings).where(ChannelSettings.public_key == public_key, ChannelSettings.channel == "sms")
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown SMS webhook")
    raw = await request.body()
    secret = svc.load_credentials(row).get("webhook_secret") or ""
    if not vobiz_sms.signature_ok(secret, raw, request.headers.get("X-Webhook-Signature")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid signature")
    try:
        envelope = json.loads(raw or b"{}")
    except ValueError:
        return {"status": "ignored", "reason": "not json"}
    event = str(envelope.get("event") or request.headers.get("X-Webhook-Event") or "")
    data = envelope.get("data") or {}
    if event != "message.received":
        # Delivery reports: acknowledged so Vobiz stops retrying.
        return {"status": "ok", "event": event}
    if not row.enabled:
        return {"status": "ignored", "reason": "sms switched off"}

    sender = str(data.get("from") or "").strip()
    to = data.get("to")
    to = (to[0] if isinstance(to, list) and to else to) or (row.config or {}).get("from_number") or ""
    text = str(data.get("text") or data.get("body") or "").strip()
    message_id = str(data.get("id") or data.get("messageId") or request.headers.get("X-Webhook-ID") or "") or None
    if not sender or not text:
        return {"status": "ignored", "reason": "no sender or text"}
    tenant_id = row.tenant_id
    if message_id and await svc.message_already_seen(db, tenant_id, message_id):
        return {"status": "duplicate"}

    customer, created = await find_or_create_customer_by_phone(db, tenant_id, sender)
    conversation, _, _ = await svc.ensure_thread(
        db,
        tenant_id,
        ConversationChannel.SMS,
        f"{customer.phone}|{to}",
        customer_id=customer.id,
        contact_address=customer.phone,
        via_address=str(to),
    )
    agent = None if svc.ai_paused(conversation) else await svc.resolve_agent(db, tenant_id, row.ai_agent_id)
    outcome = await svc.process_inbound_text(
        db,
        tenant_id=tenant_id,
        agent=agent,
        conversation=conversation,
        text=text[:4000],
        provider_message_id=message_id,
        customer_created=created,
        source="sms",
    )
    return {"status": "ok", "conversation_id": str(conversation.id), **await svc.send_ai_reply(db, outcome)}
