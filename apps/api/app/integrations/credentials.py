"""Resolves which speech/LLM credentials to use for a given tenant: their
own (if they've connected one via POST /api/v1/integrations/{provider}) or
the platform's shared one. Phone calls always use the workspace's own Exotel
account (app/services/exotel.py).

Every call site that talks to Sarvam or another speech provider on behalf of
a specific tenant should go through this module rather than reading
app.core.config directly — that's what "many tenants" actually requires
structurally.
"""

import re
import uuid

from app.core.crypto import decrypt_secret
from app.integrations import managed
from app.integrations.llm import LlmEndpoint
from app.integrations.providers import DEEPGRAM, LLM, SARVAM
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Integration, IntegrationCredential, IntegrationStatus, Tenant


async def _connected_integration(
    db: AsyncSession, tenant_id: uuid.UUID, provider: str
) -> tuple[Integration, str] | None:
    result = await db.execute(
        select(Integration, IntegrationCredential)
        .join(IntegrationCredential, IntegrationCredential.integration_id == Integration.id)
        .where(
            Integration.tenant_id == tenant_id,
            Integration.provider == provider,
            Integration.status == IntegrationStatus.CONNECTED,
        )
    )
    row = result.first()
    if row is None:
        return None
    integration, credential = row
    return integration, decrypt_secret(credential.encrypted_secret)


async def get_email_sender(db: AsyncSession, tenant_id: uuid.UUID):
    """The workspace's own Resend or Brevo sending account, or None. Used for its customer email."""
    from app.integrations.email_providers import EmailApiCredentials

    connected = await _connected_integration(db, tenant_id, "email_sender")
    if connected is None:
        return None
    integration, key = connected
    cfg = integration.config or {}
    if not cfg.get("from_email") or cfg.get("provider") not in ("resend", "brevo"):
        return None
    return EmailApiCredentials(provider=cfg["provider"], api_key=key, from_email=cfg["from_email"], from_name=cfg.get("from_name"))


OWN_ACCOUNT_MESSAGE = (
    "Connect your own Exotel account under Integrations and add the ExoPhone you bought there. "
    "Nothing is placed or bought on a shared account."
)


# --- which account a provider runs on: CallPlus's or the workspace's own ----------------------------------


async def _preferred(db: AsyncSession, tenant_id: uuid.UUID, provider: str) -> str | None:
    tenant = await db.get(Tenant, tenant_id)
    mode = ((tenant.provider_modes or {}) if tenant else {}).get(provider)
    return mode if mode in ("own", "managed") else None


async def resolve_key(db: AsyncSession, tenant_id: uuid.UUID, provider: str) -> tuple[str, str]:
    """(key, source) for a speech or Sarvam provider, source being "own", "managed" (the platform's account) or ""
    when neither is available. The workspace's choice is honoured; if it chose an account that is not there, the
    other one is used so a call never fails for a setting. With no choice, its own account comes first."""
    own = await _connected_integration(db, tenant_id, provider)
    prefer = await _preferred(db, tenant_id, provider)
    order = ("managed", "own") if prefer == "managed" else ("own", "managed")
    for source in order:
        if source == "own" and own is not None:
            return own[1], "own"
        if source == "managed" and managed.available(provider):
            return managed.platform_key(provider), "managed"
    return "", ""


async def key_for_source(db: AsyncSession, tenant_id: uuid.UUID, provider: str, source: str) -> str:
    """The key for one specific account ("own" or "managed"), whatever the workspace currently prefers. Used to reach
    a thing that was created on that account, such as a cloned voice, even after the preference changed."""
    if source == "managed":
        return managed.platform_key(provider)
    own = await _connected_integration(db, tenant_id, provider)
    return own[1] if own else ""


async def get_sarvam_api_key(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    """The Sarvam key for this workspace: its own, or CallPlus's when that is offered and chosen. Empty when
    neither exists, so nothing is ever billed to a shared account that the platform did not switch on."""
    return (await resolve_key(db, tenant_id, SARVAM))[0]


async def get_provider_key(db: AsyncSession, tenant_id: uuid.UUID, provider: str) -> str:
    """The key to use for a speech provider (deepgram): the workspace's own or CallPlus's."""
    return (await resolve_key(db, tenant_id, provider))[0]


async def resolve_llm(db: AsyncSession, tenant_id: uuid.UUID) -> tuple["str | LlmEndpoint", str]:
    """(what to pass as `api_key` when asking a model for a reply, source).

    Own OpenAI-compatible model if connected ("own"). CallPlus's separate model if offered and chosen
    ("managed"). Otherwise the Sarvam key from resolve_key: the workspace's own key wins unless it chose
    CallPlus. "managed" is a plan minute. "own" means the workspace pays that provider.
    """
    own = await _connected_integration(db, tenant_id, LLM)
    own_endpoint = None
    if own is not None:
        integration, key = own
        cfg = integration.config or {}
        if cfg.get("url") and cfg.get("model"):
            own_endpoint = LlmEndpoint(
                url=cfg["url"], model=cfg["model"], api_key=key, label=cfg.get("label") or "your language model"
            )
    prefer = await _preferred(db, tenant_id, LLM)
    order = ("managed", "own") if prefer == "managed" else ("own", "managed")
    for source in order:
        if source == "own" and own_endpoint is not None:
            return own_endpoint, "own"
        if source == "managed" and managed.available(LLM):
            endpoint = managed.platform_llm_endpoint()
            if endpoint is not None:
                return endpoint, "managed"
    # No separate model: Sarvam writes the reply, on the workspace's own key or CallPlus's.
    return await resolve_key(db, tenant_id, SARVAM)


async def get_llm_key(db: AsyncSession, tenant_id: uuid.UUID) -> "str | LlmEndpoint":
    """What to pass as `api_key` when asking a model for a reply (see resolve_llm)."""
    return (await resolve_llm(db, tenant_id))[0]


DEFAULT_VOICE = "priya"
# A Sarvam voice is a lowercase speaker name ("priya", or a persona such as "simran_en_customer") or a cloned voice
# (svc-...). Anything else, such as an ElevenLabs voice id saved before ElevenLabs was removed, is not one.
_SARVAM_VOICE = re.compile(r"[a-z][a-z0-9_]*")


def is_sarvam_voice(voice: str | None) -> bool:
    from app.services.voice_clones import is_sarvam_clone_id

    voice = (voice or "").strip()
    return bool(voice) and (is_sarvam_clone_id(voice) or bool(_SARVAM_VOICE.fullmatch(voice)))


async def speech_settings(db: AsyncSession, tenant_id: uuid.UUID, agent) -> dict:
    """Which providers hear and speak for this agent, with the keys to use, for the realtime gateway, the voice to use,
    and what the call costs in minutes.

    Sarvam always speaks. An agent saved with ElevenLabs (removed) or with a voice Sarvam does not know speaks with the
    default Sarvam voice, so a call never goes silent. Deepgram hears only while an account for it is available (the
    workspace's own, or CallPlus's); otherwise Sarvam hears. A cloned voice is reached with the account it was made
    on, whatever the workspace prefers now. `cost_multiplier` is how many plan minutes one real minute costs. It is 1
    when hearing, speaking or the reply runs on CallPlus, and 0 when every part uses the workspace's own keys.
    Deepgram on CallPlus adds its extra minutes on top."""
    from app.services.voice_clones import clone_for_voice, is_sarvam_clone_id

    stt = getattr(agent, "stt_provider", None) or SARVAM
    tts = SARVAM
    voice = (getattr(agent, "voice", None) or "").strip()
    if (getattr(agent, "tts_provider", None) or SARVAM) != SARVAM or not is_sarvam_voice(voice):
        voice = DEFAULT_VOICE
    sarvam_key, sarvam_source = await resolve_key(db, tenant_id, SARVAM)
    stt_key, stt_source = sarvam_key, sarvam_source
    tts_key, tts_source = sarvam_key, sarvam_source
    if stt == DEEPGRAM:
        stt_key, stt_source = await resolve_key(db, tenant_id, DEEPGRAM)
        if not stt_key:
            stt, stt_key, stt_source = SARVAM, sarvam_key, sarvam_source
    if is_sarvam_clone_id(voice):
        clone = await clone_for_voice(db, tenant_id, SARVAM, voice)
        clone_key = await key_for_source(db, tenant_id, SARVAM, clone.key_source) if clone is not None else ""
        if clone_key:
            tts_key, tts_source = clone_key, clone.key_source
        else:
            voice = DEFAULT_VOICE  # not this workspace's voice, or its account is gone
    llm_key, llm_source = await resolve_llm(db, tenant_id)
    # Included price when CallPlus pays a provider. Own keys only: charge 0.
    # Free only when every part really runs on the workspace's own key. A part with no key at all is not
    # "own", so it stays billable: never let a missing key turn into free minutes.
    all_own = all(source == "own" for source in (stt_source, tts_source, llm_source))
    multiplier = 0.0 if all_own else 1.0
    if stt_source == "managed" and stt != SARVAM:
        multiplier += managed.extra_minutes(stt)
    if isinstance(llm_key, LlmEndpoint) and llm_source == "managed":
        multiplier += managed.extra_minutes(LLM)
    return {
        "stt_provider": stt,
        "stt_api_key": stt_key,
        "tts_provider": tts,
        "tts_api_key": tts_key,
        "voice": voice,
        "cost_multiplier": round(multiplier, 2),
    }
