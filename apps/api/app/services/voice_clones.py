"""Cloning a voice: the consent a person gives, and who may use which voice.

A clone is made with Sarvam from a short recording the speaker reads aloud after agreeing to a statement. The
statement and its version are stored with the voice. Voices on CallPlus's own Sarvam account are shared by every
workspace there, so a workspace may only speak with its own clones (clone_for_voice); otherwise one business could
speak in another's voice. Rows made with ElevenLabs before it was removed still list and delete.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.database.models import VoiceClone

CONSENT_VERSION = "2026-11-v1"

PROVIDER_NAMES = {"sarvam": "Sarvam AI"}


def consent_text(provider: str = "sarvam") -> str:
    """What the speaker agrees to. It names the company that receives the recording, so it differs by provider."""
    return (
        "I confirm that this is my own voice, or that the person whose voice it is has given me their written permission "
        f"to do this. I agree that this recording is sent to {PROVIDER_NAMES.get(provider, provider)} to make a synthetic "
        "copy of the voice, and that my business's AI agents may speak to callers with it. I understand callers will be "
        "talking to an AI assistant, and that the voice can be deleted at any time."
    )


CONSENT_TEXT = consent_text("sarvam")  # kept for callers that want the default wording

# About half a minute when read aloud at a normal pace, with a range of sounds, which makes a better clone than
# free-form speech. The speaker reads it right after agreeing to the statement above.
READING_PASSAGE = (
    "Hello, and thank you for calling. I can help you book an appointment, check an order, or answer questions about "
    "our opening hours and prices. Please tell me what you need, and I will do my best to sort it out quickly. If it "
    "is easier, I can also send the details to you by message. Our team is here every day from nine in the morning "
    "until six in the evening, and on Saturdays until two. Would you like me to find a time that suits you this week? "
    "Wonderful, I have noted that down. Is there anything else I can help you with today?"
)

MIN_SECONDS = 20  # shorter samples make a poor clone
MAX_SECONDS = 600
MAX_BYTES = 25 * 1024 * 1024
MIN_BYTES = 20 * 1024
AUDIO_EXTENSIONS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".webm", ".aac", ".opus"}

async def clone_for_voice(db: AsyncSession, tenant_id: uuid.UUID, provider: str, voice_id: str | None) -> VoiceClone | None:
    """The workspace's own clone that has this voice id, if any."""
    if not voice_id:
        return None
    row = await db.execute(
        select(VoiceClone).where(
            VoiceClone.tenant_id == tenant_id, VoiceClone.provider == provider, VoiceClone.provider_voice_id == voice_id
        )
    )
    return row.scalar_one_or_none()


def is_sarvam_clone_id(voice: str | None) -> bool:
    from app.integrations.speech_providers import SARVAM_CLONE_PREFIX

    return bool(voice) and voice.startswith(SARVAM_CLONE_PREFIX)
