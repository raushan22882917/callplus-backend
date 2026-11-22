"""The speech and language providers a workspace can bring its own account for.

CallPlus serves Indian businesses: Sarvam hears 22 Indian languages and English and speaks 11 of them, and every agent
speaks with a Sarvam voice. A workspace may also hear callers with Deepgram, and use any OpenAI-compatible service
(OpenAI, Google Gemini, Groq, Mistral and so on) as the model that writes the replies, paying them with its own key.

The gateway (apps/realtime) reads which provider an agent uses from its call config; see internal.py.
"""

from app.integrations.llm import LLM_PRESETS  # noqa: F401  (re-exported for callers)
from app.integrations.sarvam import SARVAM_LANGUAGES

STT_PROVIDERS: dict[str, str] = {
    "sarvam": "Sarvam (22 Indian languages and English)",
    "deepgram": "Deepgram (more than 30 languages)",
}
TTS_PROVIDERS: dict[str, str] = {
    "sarvam": "Sarvam (11 Indian languages and English)",
}
SARVAM = "sarvam"
DEEPGRAM = "deepgram"
LLM = "llm"  # the integration row that holds the workspace's own language model

# Agents speak Indian languages only, always with a Sarvam voice. ElevenLabs and the non-Indian language list were
# removed; agents saved with them still load and fall back to Sarvam (see credentials.speech_settings).
DEFAULT_LANGUAGE = "en-IN"


def call_language(language: str | None) -> str:
    """The language a call runs in: the agent's own, or English (India) for one saved with a language that is no
    longer offered."""
    return language if language in SARVAM_LANGUAGES else DEFAULT_LANGUAGE


def language_ok(language: str) -> bool:
    """Agents use the Indian languages Sarvam hears and speaks, whichever provider hears the caller."""
    return language in SARVAM_LANGUAGES
