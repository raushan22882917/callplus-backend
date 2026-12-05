"""Vobiz conference rooms: handing a caller from the AI to a person, and letting a
supervisor listen in or join (https://www.vobiz.ai/docs/conference/conference-object).

Every call has one room, named after the call. A room exists only while someone is in
it: Vobiz creates it when the first leg runs `<Conference>`; there is no create call.

Handoff: when the AI transfers, the caller's leg is moved (Transfer API) from the AI's
audio stream to the room, where they hear a hold message. The team's phones are rung
into the same room, and the first person to answer starts the conversation; anyone who
answers after that is told the call was taken. If nobody answers in time, the caller is
taken out of the room, hears an apology, and the call ends as a callback.

Each leg's `<Conference>` reports enter/exit events to us, tagged with its role, so the
dashboard can say who is who and the call ends when the caller leaves.
"""

import logging
import uuid
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr

import httpx
from app.core.config import get_settings
from app.services import vobiz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Call, CallDirection, CallEvent, TransferTarget

logger = logging.getLogger(__name__)

# Who a leg in the room is. Callers wait for a person; agents start the conversation;
# supervisors join muted (listen) or able to speak (join).
CALLER, AGENT, LISTEN, JOIN = "caller", "agent", "listen", "join"
ROLES = (CALLER, AGENT, LISTEN, JOIN)

# The event the gateway's /start records with the carrier's id for the caller's leg.
LEG_EVENT = "VOBIZ_LEG"
ENTER_EVENT = "CONFERENCE_ENTER"
EXIT_EVENT = "CONFERENCE_EXIT"
DIAL_EVENT = "CONFERENCE_DIAL"

MAX_AGENTS_RUNG = 3
RING_SECONDS = 30
# How long a caller waits in the room for a person before we apologise and end the call.
NO_ANSWER_SECONDS = 60
ROOM_TIME_LIMIT = 3600

# Member actions the dashboard can take, mapped to Vobiz's endpoint and method.
MEMBER_ACTIONS: dict[str, tuple[str, str]] = {
    "mute": ("POST", "Mute"),
    "unmute": ("DELETE", "Mute"),
    "hold": ("POST", "Deaf"),
    "unhold": ("DELETE", "Deaf"),
    "remove": ("POST", "Kick"),
}

NOBODY_FREE = (
    "Sorry, nobody from our team could take your call right now. "
    "We have noted your request and will call you back soon. Thank you for calling."
)


class ConferenceError(Exception):
    """A plain-words reason a conference action could not be done."""


def room_name(call_id: uuid.UUID) -> str:
    return f"cp-{call_id.hex}"


def _signed(path: str, call_id: uuid.UUID, **params: str) -> str:
    base = get_settings().public_base_url
    query = urlencode({**params, "t": vobiz._status_token(call_id)})
    return f"{base}/api/v1/webhooks/telephony/vobiz/conference/{call_id}/{path}?{query}"


def join_url(call_id: uuid.UUID, role: str) -> str:
    return _signed("join", call_id, role=role)


def events_url(call_id: uuid.UUID, role: str) -> str:
    return _signed("events", call_id, role=role)


def hold_url(call_id: uuid.UUID) -> str:
    return _signed("hold", call_id)


def _xml(*parts: str) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response>' + "".join(parts) + "</Response>"


def speak(text: str) -> str:
    return f"<Speak>{xml_escape(text)}</Speak>"


def hangup_xml(message: str | None = None) -> str:
    return _xml(speak(message) if message else "", "<Hangup/>")


def conference_xml(call_id: uuid.UUID, role: str) -> str:
    """The XML that puts one leg into the call's room, set up for its role."""
    attrs: dict[str, str] = {
        "callbackUrl": events_url(call_id, role),
        "callbackMethod": "POST",
        "timeLimit": str(ROOM_TIME_LIMIT),
    }
    before, after = "", ""
    if role == CALLER:
        # Waits on hold for a person; the room survives being alone until then. When the
        # caller leaves, everyone else is let go too. If we take the caller out because
        # nobody answered, the XML after <Conference> runs: the apology.
        attrs |= {
            "startConferenceOnEnter": "false",
            "stayAlone": "true",
            "endConferenceOnExit": "true",
            "waitSound": hold_url(call_id),
            "beep": "false",
        }
        after = speak(NOBODY_FREE) + "<Hangup/>"
    elif role == AGENT:
        attrs |= {"startConferenceOnEnter": "true", "stayAlone": "false", "beep": "true"}
        before = speak("A caller is being handed to you by the AI assistant. Connecting you now.")
    elif role == LISTEN:
        attrs |= {
            "muted": "true",
            "beep": "false",
            "startConferenceOnEnter": "false",
            "stayAlone": "false",
        }
        before = speak("You are listening in. Nobody on the call can hear you.")
    elif role == JOIN:
        attrs |= {"startConferenceOnEnter": "true", "stayAlone": "false", "beep": "true"}
        before = speak("You are joining the call now.")
    else:
        raise ValueError(f"unknown conference role {role!r}")
    rendered = " ".join(f"{name}={quoteattr(value)}" for name, value in attrs.items())
    room = f"<Conference {rendered}>{xml_escape(room_name(call_id))}</Conference>"
    return _xml(before, room, after)


def hold_xml() -> str:
    return _xml(speak("Please stay on the line. We are connecting you to our team."), '<Wait length="20"/>')


# ------------------------------------------------------------------ whose account, which leg


def business_number(call: Call) -> str | None:
    return call.from_number if call.direction == CallDirection.OUTBOUND else call.to_number


async def credentials_for_call(db: AsyncSession, call: Call) -> dict | None:
    """The Vobiz account the call runs on: the platform's for its numbers, else the
    workspace's own."""
    number = await vobiz.vobiz_number(db, call.tenant_id, business_number(call))
    if number is None:
        return None
    if number.platform_owned:
        return vobiz.platform_credentials()
    return await vobiz.get_credentials(db, call.tenant_id)


async def _events(db: AsyncSession, call: Call, *types: str) -> list[CallEvent]:
    return list(
        (
            await db.execute(
                select(CallEvent)
                .where(CallEvent.call_id == call.id, CallEvent.type.in_(types))
                .order_by(CallEvent.created_at)
            )
        )
        .scalars()
        .all()
    )


async def caller_leg(db: AsyncSession, call: Call) -> str | None:
    """Vobiz's id for the caller's leg. The audio stream reports it; an outbound call's
    stored id is the request id, which is not always the same."""
    legs = await _events(db, call, LEG_EVENT)
    for event in reversed(legs):
        if event.payload.get("call_uuid"):
            return str(event.payload["call_uuid"])
    return call.provider_call_sid


async def remember_leg(db: AsyncSession, call: Call, call_uuid: str) -> None:
    db.add(CallEvent(tenant_id=call.tenant_id, call_id=call.id, type=LEG_EVENT, payload={"call_uuid": call_uuid}))


async def agent_answered(db: AsyncSession, call: Call) -> bool:
    return any(e.payload.get("role") == AGENT for e in await _events(db, call, ENTER_EVENT))


async def caller_left(db: AsyncSession, call: Call) -> bool:
    return any(e.payload.get("role") == CALLER for e in await _events(db, call, EXIT_EVENT))


async def member_roles(db: AsyncSession, call: Call) -> dict[str, str]:
    """Vobiz member id → role, from the enter events, latest first wins (ids are reused)."""
    roles: dict[str, str] = {}
    for event in await _events(db, call, ENTER_EVENT):
        member = str(event.payload.get("member_id") or "")
        if member:
            roles[member] = str(event.payload.get("role") or "")
    return roles


# ------------------------------------------------------------------ talking to Vobiz


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15)


async def _request(creds: dict, method: str, path: str, payload: dict | None = None) -> httpx.Response:
    url = f"{vobiz._api_base()}/api/v1/Account/{creds['auth_id']}/{path}"
    try:
        async with _client() as client:
            return await client.request(
                method,
                url,
                json=payload if payload is not None else {},
                headers=vobiz._auth_headers(creds["auth_id"], creds["auth_token"]),
            )
    except httpx.HTTPError as exc:
        raise ConferenceError("We couldn't reach Vobiz. Please try again in a moment.") from exc


def _room_path(call_id: uuid.UUID) -> str:
    return f"Conference/{quote(room_name(call_id))}/"


async def transfer_caller(creds: dict, leg: str, call_id: uuid.UUID) -> None:
    """Moves the caller's leg off the AI's audio stream into the room."""
    response = await _request(
        creds,
        "POST",
        f"Call/{quote(leg)}/",
        {"legs": "aleg", "aleg_url": join_url(call_id, CALLER), "aleg_method": "POST"},
    )
    if response.status_code >= 400:
        raise ConferenceError(f"Vobiz could not move the caller ({response.status_code}).")


async def dial_into_room(creds: dict, call: Call, to_number: str, role: str) -> str | None:
    """Rings a phone; when it is answered, that leg joins the room in `role`."""
    response = await _request(
        creds,
        "POST",
        "Call/",
        {
            "from": business_number(call),
            "to": to_number,
            "answer_url": join_url(call.id, role),
            "answer_method": "POST",
            "hangup_on_ring": RING_SECONDS,
        },
    )
    if response.status_code >= 400:
        raise ConferenceError(vobiz._vobiz_error_message(response))
    try:
        body = response.json()
    except ValueError:
        return None
    return str(body.get("request_uuid") or body.get("call_uuid") or "") or None


async def room(creds: dict, call_id: uuid.UUID) -> dict | None:
    """The live room, or None when nobody is in it (Vobiz answers 404, or 200 with an error)."""
    response = await _request(creds, "GET", _room_path(call_id))
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise ConferenceError(f"Vobiz could not show the call's room ({response.status_code}).")
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("error"):
        return None
    return body


async def member_action(creds: dict, call_id: uuid.UUID, member_id: str, action: str) -> None:
    if action not in MEMBER_ACTIONS:
        raise ConferenceError(f"Unknown action {action!r}.")
    method, endpoint = MEMBER_ACTIONS[action]
    response = await _request(
        creds, method, f"{_room_path(call_id)}Member/{quote(member_id)}/{endpoint}/"
    )
    if response.status_code == 404:
        raise ConferenceError("That person has already left the call.")
    if response.status_code >= 400:
        raise ConferenceError(f"Vobiz could not {action} that person ({response.status_code}).")


async def end_room(creds: dict, call_id: uuid.UUID) -> None:
    response = await _request(creds, "DELETE", _room_path(call_id))
    if response.status_code >= 400 and response.status_code != 404:
        raise ConferenceError(f"Vobiz could not end the call ({response.status_code}).")


# ------------------------------------------------------------------ the handoff


async def handoff_numbers(db: AsyncSession, call: Call, decision) -> list[str]:
    """Who to ring: the routing decision's people, or (no agent profiles set up) the
    workspace's transfer targets. Nobody when routing said voicemail or callback."""
    if decision.action == "ring":
        numbers = [t.phone_number for t in decision.targets]
    elif decision.action == "legacy":
        numbers = list(
            (
                await db.execute(
                    select(TransferTarget.phone_number)
                    .where(TransferTarget.tenant_id == call.tenant_id, TransferTarget.is_active.is_(True))
                    .order_by(TransferTarget.priority, TransferTarget.created_at)
                )
            )
            .scalars()
            .all()
        )
    else:
        numbers = []
    seen: list[str] = []
    for raw in numbers:
        number = vobiz.to_e164(raw or "")
        if number and number not in seen and number != vobiz.to_e164(call.from_number or "") and number != vobiz.to_e164(call.to_number or ""):
            seen.append(number)
    return seen[:MAX_AGENTS_RUNG]


async def hand_off(db: AsyncSession, call: Call, numbers: list[str]) -> bool:
    """Moves the caller into the call's room and rings `numbers` into it. Returns False
    (and changes nothing) when this call can't be handed off this way."""
    if not numbers:
        return False
    creds = await credentials_for_call(db, call)
    leg = await caller_leg(db, call)
    if creds is None or not leg:
        return False
    # Ring first: if no phone can even be rung, the caller is better off with the AI's
    # goodbye than on hold for nobody.
    rung: list[dict] = []
    for number in numbers:
        try:
            request_id = await dial_into_room(creds, call, number, AGENT)
        except ConferenceError as exc:
            logger.warning("call %s: could not ring %s: %s", call.id, number, exc)
            continue
        rung.append({"to": number, "request_uuid": request_id})
    if not rung:
        return False
    try:
        await transfer_caller(creds, leg, call.id)
    except ConferenceError as exc:
        logger.warning("call %s: could not move the caller into the room: %s", call.id, exc)
        return False
    for item in rung:
        db.add(CallEvent(tenant_id=call.tenant_id, call_id=call.id, type=DIAL_EVENT, payload={**item, "role": AGENT}))
    await db.commit()
    _schedule_no_answer_check(call.id)
    return True


def _schedule_no_answer_check(call_id: uuid.UUID) -> None:
    try:
        from app.worker.tasks import conference_no_answer_task

        conference_no_answer_task.apply_async((str(call_id),), countdown=NO_ANSWER_SECONDS)
    except Exception:
        logger.warning("could not schedule the no-answer check for call %s", call_id, exc_info=True)


async def release_unanswered_caller(db: AsyncSession, call_id: uuid.UUID) -> bool:
    """If nobody has picked up, takes the caller out of the room; the XML after their
    `<Conference>` then plays the apology and hangs up. Returns True if it did."""
    call = await db.get(Call, call_id, populate_existing=True)
    if call is None or await agent_answered(db, call) or await caller_left(db, call):
        return False
    roles = await member_roles(db, call)
    callers = [member for member, role in roles.items() if role == CALLER]
    creds = await credentials_for_call(db, call)
    if not callers or creds is None:
        return False
    for member in callers:
        try:
            await member_action(creds, call.id, member, "remove")
        except ConferenceError as exc:
            logger.info("call %s: caller already gone from the room: %s", call.id, exc)
    db.add(CallEvent(tenant_id=call.tenant_id, call_id=call.id, type="TRANSFER_UNANSWERED", payload={"waited_seconds": NO_ANSWER_SECONDS}))
    call.outcome = call.outcome or "callback_requested"
    await db.commit()
    return True
