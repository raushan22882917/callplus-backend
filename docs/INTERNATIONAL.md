# Bring your own providers

> **No longer in effect.** Speech is now platform Sarvam only: every call and text reply uses the platform
> `SARVAM_API_KEY`, and minutes come out of the workspace's plan or wallet. A workspace's own Sarvam key, Deepgram
> and own language model are ignored (agents saved with `stt_provider = deepgram` still load and hear with Sarvam),
> and `MANAGED_PROVIDERS`, `DEEPGRAM_API_KEY`, `MANAGED_LLM_*` and `MANAGED_MINUTE_EXTRAS` have no effect. The rest
> of this page describes the earlier design.

CallPlus serves Indian businesses. Sarvam hears 22 Indian languages and English and speaks 11 of them, and every agent
speaks with a Sarvam voice, in an Indian language. A workspace may also connect its **own** accounts for two jobs, and
pays those providers directly:

| Job | Default | Workspace's own key (optional) |
|---|---|---|
| Hear the caller (speech to text) | Sarvam | **Deepgram** (nova-3) |
| Speak to the caller (text to speech) | Sarvam | (Sarvam only) |
| Write the replies (language model) | Sarvam | **Any OpenAI-compatible model**: OpenAI, Google Gemini, Groq, Mistral, DeepSeek, Together, OpenRouter or a custom address |
| Reach the business | Exotel numbers, and calls from the browser (see WEB_CALLS.md) | |

ElevenLabs, the non-Indian language list and Twilio numbers were removed. See "Old agents" below for what happens to
agents saved with them.

## CallPlus's accounts or the workspace's own

For each provider (Sarvam, Deepgram, the language model) a workspace chooses where it runs, on the Integrations page:

* **CallPlus**: the platform owner's own account. Nothing to set up. Sarvam on CallPlus is one plan minute per call
  minute. Deepgram on CallPlus adds extra minutes: with `MANAGED_MINUTE_EXTRAS=deepgram:0.2`, a call that hears with
  Deepgram on CallPlus counts 1.2 minutes per minute (`calls.cost_multiplier`).
* **My own account**: the workspace's key. It pays that provider. When hearing, speaking and the reply all use its own
  keys, CallPlus charges 0 AI minutes (`cost_multiplier` 0), so the plan and wallet are not billed again.

Sarvam is offered as soon as `SARVAM_API_KEY` is set. Deepgram and a separate language model stay off until the owner
lists them in `MANAGED_PROVIDERS` and sets their keys (see `deploy/digitalocean/.env.example`; `deploy.sh` copies that
local file to the server). With no choice made, a workspace's own account is used when it has one, otherwise CallPlus's
when offered. If a chosen account is not there, the other is used so a call never fails for a setting.

## How it works

* `ai_agents.stt_provider` holds the hearing choice (`sarvam` or `deepgram`). `ai_agents.tts_provider` is always
  `sarvam` for new agents; the API still accepts the field with that value. The API refuses Deepgram before it is
  connected and a language that is not Indian (`app/api/v1/agents.py`, `app/schemas/agent.py`).
* Keys live in the encrypted integration store. `app/integrations/credentials.py` resolves them: `speech_settings()` for
  hearing and speaking, `get_llm_key()` for the model.
* `GET /internal/calls/{id}/config` carries `stt_provider`, `stt_api_key`, `stt_language`, `tts_provider` (always
  `sarvam`) and `tts_api_key` (the account a cloned Sarvam voice was made on). The Go gateway picks Deepgram
  (`internal/deepgram`) or Sarvam to hear, and always speaks with Sarvam.
* The model call goes through `integrations/sarvam.py`: `chat_completion` and `chat_completion_stream` accept either a
  Sarvam key or an `LlmEndpoint`, so every place that asks a model for text uses the workspace's own model.

## Old agents

* An agent saved with `tts_provider = elevenlabs`, or with a voice Sarvam does not know, still loads unchanged in the API.
  At call time it speaks with the default Sarvam voice (`priya`), both in the API's call config and in the gateway
  (`sarvamVoice` in `internal/session/language.go`, for an API from before the removal). Saving the agent with
  `tts_provider: "sarvam"` converts it and replaces an ElevenLabs voice id with the default voice.
* An agent saved with a non-Indian language still loads. Calls run in English (India) (`call_language` in
  `app/integrations/providers.py`, `indianLanguage` in the gateway). Changing the language must pick an Indian one.
* An old ElevenLabs integration row still lists and can be removed with `DELETE /integrations/elevenlabs`; it is no
  longer checked on the connection health page. Old ElevenLabs cloned voices: see VOICE_CLONING.md.

## Limits to know about

* Choose a fast model for the replies: a caller is waiting.
* WhatsApp voice notes are transcribed by Sarvam.
* Not exercised against the live providers in automated tests (they need real keys). Make one real test call per
  provider after connecting.
