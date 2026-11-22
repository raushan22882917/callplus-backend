"""Checks for the speech providers a workspace can connect (Deepgram, for hearing), and Sarvam voice cloning."""

import httpx

DEEPGRAM_API = "https://api.deepgram.com"


class SpeechProviderError(Exception):
    pass


async def check_deepgram_key(api_key: str) -> None:
    key = (api_key or "").strip()
    if not key:
        raise SpeechProviderError("Enter your Deepgram API key.")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(f"{DEEPGRAM_API}/v1/auth/token", headers={"Authorization": f"Token {key}"})
    except httpx.HTTPError as exc:
        raise SpeechProviderError(f"Could not reach Deepgram: {exc}") from exc
    if response.status_code in (401, 403):
        raise SpeechProviderError("Deepgram did not accept this key. Check that it is correct.")
    if response.status_code >= 400:
        raise SpeechProviderError(f"Deepgram returned an error ({response.status_code}).")


# --- voice cloning (Sarvam instant voice cloning, for Indian languages) --------------------------------------

SARVAM_API = "https://api.sarvam.ai"
# Languages a Sarvam cloned voice can speak; the reference recording may be in any of them or a different one.
SARVAM_CLONE_LANGUAGES: dict[str, str] = {
    "as-IN": "Assamese",
    "bn-IN": "Bengali",
    "en-IN": "English (India)",
    "gu-IN": "Gujarati",
    "hi-IN": "Hindi",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "od-IN": "Odia",
    "pa-IN": "Punjabi",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
}
SARVAM_CLONE_PREFIX = "svc-"  # every Sarvam cloned voice id starts with this


def _sarvam_error(response: httpx.Response) -> str:
    """A reason a visitor can act on, from Sarvam's error body."""
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        error = {}
    message = str(error.get("message") or response.text or "")[:240]
    if response.status_code in (401,) or error.get("code") in {"invalid_api_key_error", "authentication_error"}:
        return "Sarvam did not accept the key. Check the Sarvam account under Integrations."
    if response.status_code == 403:
        return (
            "This Sarvam account cannot make another cloned voice. Voice cloning must be enabled on the account, "
            "and each plan keeps a limited number of voices. Delete a voice you do not use, or ask Sarvam to enable it."
        )
    if response.status_code == 402 or error.get("code") == "insufficient_quota_error":
        return "The Sarvam account is out of credit."
    if response.status_code == 422:
        return f"Sarvam could not use this recording ({message}). Record again: clear speech, one person, no noise."
    return f"Sarvam could not make this voice: {message}"


async def create_sarvam_clone(
    api_key: str, *, name: str, audio: bytes, filename: str, content_type: str, language: str
) -> str:
    """Make a Sarvam cloned voice from one recording. Returns its voice id (svc-...)."""
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            response = await client.post(
                f"{SARVAM_API}/voices/create",
                headers={"api-subscription-key": api_key.strip()},
                data={"name": name[:100], "language": language},
                files={"file": (filename, audio, content_type)},
            )
    except httpx.HTTPError as exc:
        raise SpeechProviderError(f"Could not reach Sarvam: {exc}") from exc
    if response.status_code >= 400:
        raise SpeechProviderError(_sarvam_error(response))
    voice_id = str(((response.json() or {}).get("data") or {}).get("voice_id") or "")
    if not voice_id:
        raise SpeechProviderError("Sarvam did not return a voice id.")
    return voice_id


async def delete_sarvam_voice(api_key: str, voice_id: str) -> None:
    """Remove a cloned voice. A voice that is already gone counts as removed."""
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.delete(
                f"{SARVAM_API}/voices/delete/{voice_id}", headers={"api-subscription-key": api_key.strip()}
            )
    except httpx.HTTPError as exc:
        raise SpeechProviderError(f"Could not reach Sarvam: {exc}") from exc
    if response.status_code == 404:
        return
    if response.status_code >= 400:
        raise SpeechProviderError(_sarvam_error(response))


async def sarvam_clone_preview(api_key: str, voice_id: str, text: str, language: str | None) -> bytes:
    """A short spoken sample (mp3) in a cloned voice."""
    import base64

    data = {"voice_id": voice_id, "text": text[:1000], "output_audio_codec": "mp3"}
    if language:
        data["language_code"] = language
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                f"{SARVAM_API}/voices/clone", headers={"api-subscription-key": api_key.strip()}, files={k: (None, v) for k, v in data.items()}
            )
    except httpx.HTTPError as exc:
        raise SpeechProviderError(f"Could not reach Sarvam: {exc}") from exc
    if response.status_code >= 400:
        raise SpeechProviderError(_sarvam_error(response))
    body = response.json() or {}
    encoded = body.get("audio_b64") or body.get("audio")
    if not encoded:
        raise SpeechProviderError("Sarvam did not return any audio.")
    return base64.b64decode(encoded)
