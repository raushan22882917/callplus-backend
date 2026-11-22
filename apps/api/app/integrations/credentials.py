"""Resolves which speech/LLM credentials to use for a given tenant.

Speech is platform Sarvam only: every call and text reply uses the platform's
SARVAM_API_KEY ("managed"), and its minutes come out of the workspace's plan or
wallet. A workspace's own Sarvam key, Deepgram and own language model may still
be stored (old rows, the connect routes) but are ignored here. Phone calls use
the workspace's own Exotel account or the platform's (app/services/exotel.py).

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
from app.integrations.providers import SARVAM
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import Integration, IntegrationCredential, IntegrationStatus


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
    "Connect your own Exotel account under Integrations and add your ExoPhone, "
    "or request a phone number from CallPlus under Phone numbers."
)


# --- which account a provider runs on: CallPlus's or the workspace's own ----------------------------------


async def resolve_key(db: AsyncSession, tenant_id: uuid.UUID, provider: str) -> tuple[str, str]:
    """(key, source) for a speech provider: the platform's Sarvam key with source "managed", or ("", "") when
    SARVAM_API_KEY is unset or the provider is not Sarvam. A workspace's own key is never used."""
    if provider == SARVAM and managed.available(SARVAM):
        return managed.platform_key(SARVAM), "managed"
    return "", ""


async def key_for_source(db: AsyncSession, tenant_id: uuid.UUID, provider: str, source: str) -> str:
    """The key for one specific account ("own" or "managed"). Used to manage a thing made on that account, such as
    deleting a cloned voice made on the workspace's own Sarvam account before speech became platform-only. Calls
    never use the "own" key (see speech_settings)."""
    if source == "managed":
        return managed.platform_key(provider)
    own = await _connected_integration(db, tenant_id, provider)
    return own[1] if own else ""


async def get_sarvam_api_key(db: AsyncSession, tenant_id: uuid.UUID) -> str:
    """The platform's Sarvam key, or empty when SARVAM_API_KEY is unset."""
    return (await resolve_key(db, tenant_id, SARVAM))[0]


async def get_provider_key(db: AsyncSession, tenant_id: uuid.UUID, provider: str) -> str:
    """The key for a speech provider: the platform's for Sarvam, empty for anything else (Deepgram is not used)."""
    return (await resolve_key(db, tenant_id, provider))[0]


async def resolve_llm(db: AsyncSession, tenant_id: uuid.UUID) -> tuple["str | LlmEndpoint", str]:
    """(what to pass as `api_key` when asking a model for a reply, source): Sarvam's model on the platform key.
    A workspace's own language model is ignored."""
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

    Sarvam always hears and speaks, on the platform's key. An agent saved with Deepgram (no longer used) hears with
    Sarvam; one saved with ElevenLabs (removed) or with a voice Sarvam does not know speaks with the default Sarvam
    voice, so a call never goes silent. A cloned voice is used only when it was made on the platform's account; one
    made on the workspace's own Sarvam account falls back to the default voice. `cost_multiplier` is how many plan
    minutes one real minute costs: always 1."""
    from app.services.voice_clones import clone_for_voice, is_sarvam_clone_id

    voice = (getattr(agent, "voice", None) or "").strip()
    if (getattr(agent, "tts_provider", None) or SARVAM) != SARVAM or not is_sarvam_voice(voice):
        voice = DEFAULT_VOICE
    sarvam_key, _source = await resolve_key(db, tenant_id, SARVAM)
    if is_sarvam_clone_id(voice):
        clone = await clone_for_voice(db, tenant_id, SARVAM, voice)
        if clone is None or clone.key_source != "managed":
            voice = DEFAULT_VOICE  # not this workspace's voice, or made on an account calls no longer use
    # Never free: every part runs on the platform's account. A missing key must not turn into free minutes either.
    return {
        "stt_provider": SARVAM,
        "stt_api_key": sarvam_key,
        "tts_provider": SARVAM,
        "tts_api_key": sarvam_key,
        "voice": voice,
        "cost_multiplier": 1.0,
    }
