"""The platform's own provider account ("CallPlus").

Speech is platform Sarvam only: every call and text reply runs on SARVAM_API_KEY and its minutes
come out of the workspace's plan or wallet. Deepgram, a separate language model and a workspace's
own keys are no longer offered; MANAGED_PROVIDERS and the Deepgram/LLM settings are ignored.
"""

from app.core.config import get_settings

PROVIDERS = ("sarvam",)


def platform_key(provider: str) -> str:
    s = get_settings()
    return s.sarvam_api_key if provider == "sarvam" else ""


def available(provider: str) -> bool:
    """Is the platform's account offered for this provider? Sarvam only, when its key is set."""
    return provider == "sarvam" and bool(platform_key("sarvam"))


def extra_minutes(provider: str) -> float:
    """Extra minutes counted per call minute when this provider is used on the platform's account."""
    extras: dict[str, float] = {}
    for part in get_settings().managed_minute_extras.split(","):
        name, _, value = part.partition(":")
        try:
            extras[name.strip().lower()] = max(0.0, float(value))
        except ValueError:
            continue
    return extras.get(provider, 0.0)
