"""send_email: the AI agent emails someone from the workspace's own mailbox.

Mail goes out through the mailbox the workspace connected (Gmail over the Gmail
API with the gmail.send grant, or Microsoft / its own SMTP), via the same
sender every other customer email uses (app/integrations/channel_senders.py),
so it is metered against the plan and honours the suppression list. There is no
fallback to the platform's own address: without a connected mailbox the tool
says so and the agent tells the caller.

Merged into TOOL_REGISTRY by app/tools/registry.py (plain dicts here, so this
module never imports the registry)."""

import re
import uuid
from typing import Any

from app.integrations.channel_senders import ChannelSendError, send_email_message
from app.services.email_compliance import get_suppression, normalize_email
from app.services.mailbox import connected_mailbox
from app.tools.context import ToolContext
from sqlalchemy import func, select

from packages.database.models import Customer, CustomerActivity

# One conversation (a call, a chat) may send at most this many. Stops a looping
# model, or a caller talking it into spamming someone, from burning the mailbox.
MAX_EMAILS_PER_CONVERSATION = 3
MAX_SUBJECT = 200
MAX_BODY = 5000
ACTIVITY_TYPE = "EMAIL_SENT"
_ADDRESS = re.compile(r"^[^@\s<>,;\"']+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")


def _target_customer(ctx: ToolContext, customer_id: str | None) -> uuid.UUID | None:
    if customer_id:
        try:
            return uuid.UUID(str(customer_id))
        except ValueError:
            pass
    return ctx.customer_id


async def _sent_in_this_conversation(ctx: ToolContext) -> int:
    key = ctx.conversation_id or ctx.call_id
    if key is None:
        return 0
    return (
        await ctx.db.execute(
            select(func.count())
            .select_from(CustomerActivity)
            .where(
                CustomerActivity.tenant_id == ctx.tenant_id,
                CustomerActivity.type == ACTIVITY_TYPE,
                CustomerActivity.extra["conversation_key"].astext == str(key),
            )
        )
    ).scalar_one()


async def send_email(
    ctx: ToolContext,
    *,
    subject: str,
    body: str,
    to: str | None = None,
    customer_id: str | None = None,
) -> dict[str, Any]:
    box = await connected_mailbox(ctx.db, ctx.tenant_id)
    if box is None:
        return {
            "error": "No email account is connected for this business, so email can't be sent. "
            "Tell the customer you can't email right now and offer another way (WhatsApp, SMS or a callback)."
        }

    customer = None
    target_id = _target_customer(ctx, customer_id)
    if target_id is not None:
        customer = await ctx.db.get(Customer, target_id)
        if customer is None or customer.tenant_id != ctx.tenant_id:
            customer = None

    address = normalize_email(to) if to else normalize_email(customer.email if customer else None)
    if address is None:
        return {"error": "No email address. Ask the customer for theirs, spell it back to confirm, then try again."}
    if not _ADDRESS.match(address):
        return {"error": f"'{address}' is not a valid email address. Ask the customer to spell it again."}

    subject = " ".join((subject or "").split())[:MAX_SUBJECT]
    body = (body or "").strip()
    if not subject or not body:
        return {"error": "Both a subject and a message body are needed."}
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY].rstrip() + "\n..."

    if await get_suppression(ctx.db, ctx.tenant_id, address) is not None:
        return {"error": "That address has unsubscribed or bounced before, so no email was sent. Offer another way to reach them."}
    if await _sent_in_this_conversation(ctx) >= MAX_EMAILS_PER_CONVERSATION:
        return {"error": f"Already sent {MAX_EMAILS_PER_CONVERSATION} emails in this conversation; no more can be sent."}

    try:
        message_id = await send_email_message(
            to_email=address,
            subject=subject,
            body=body,
            in_reply_to=None,
            references=[],
            reply_to=None,
            db=ctx.db,
            tenant_id=ctx.tenant_id,
        )
    except ChannelSendError as exc:
        return {"error": f"The email was not sent: {exc}"}

    if customer is not None:
        ctx.db.add(
            CustomerActivity(
                tenant_id=ctx.tenant_id,
                customer_id=customer.id,
                type=ACTIVITY_TYPE,
                source="ai_agent",
                reference_id=ctx.call_id or ctx.conversation_id,
                extra={
                    "to": address,
                    "subject": subject,
                    "from": box.from_email,
                    "provider": box.mode,
                    "message_id": message_id,
                    "conversation_key": str(ctx.conversation_id or ctx.call_id or ""),
                },
            )
        )
        await ctx.db.flush()
    return {"sent": True, "to": address, "from": box.from_email}


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "send_email": {
        "name": "send_email",
        "description": "Email someone from the business's own email account. Use it when the customer asks "
        "you to email them something ('email me the details', 'send that to my email'). Write the body as "
        "a short, friendly plain-text email with the details they asked for, signed with the business name. "
        "On a phone call, email addresses are easy to mishear: before sending, spell the address back letter "
        "by letter and wait for a yes. Only send to an address the customer gave you or the one on their "
        "record; never to anyone else. Omit `to` to use the email saved on the customer's record. After it "
        "sends, tell them in one short sentence.",
        "parameters": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "description": "Recipient email address, confirmed with the customer. Omit to use the one on their record.",
                },
                "subject": {"type": "string", "description": "Short subject line"},
                "body": {"type": "string", "description": "The email text, plain text, no HTML"},
                "customer_id": {"type": "string"},
            },
            "required": ["subject", "body"],
        },
        "handler": send_email,
    },
}
