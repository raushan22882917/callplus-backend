# Cloning a voice for an AI agent

A person can have their voice cloned with their permission, and an agent can then speak with it on every call, phone
and browser. Voices are cloned with **Sarvam** (instant clone, beta), on CallPlus's Sarvam account (speech is
platform Sarvam only). A voice cloned earlier on a workspace's own Sarvam account still lists and deletes, but calls
speak with the default Sarvam voice instead, since the platform account does not hold it. A cloned voice speaks Indian languages and English; voice cloning must be enabled on the Sarvam account.

ElevenLabs cloning was removed. Voices cloned with ElevenLabs earlier still appear under **My voices** and can be
deleted (only the CallPlus record is removed; the voice stays on that ElevenLabs account until someone deletes it
there). They cannot be previewed, and agents that had one speak with the default Sarvam voice. They do not count
toward the workspace's Sarvam voice limit.

## How a business uses it

1. **AI agents → open an agent → Clone a voice** (under Voice).
2. Name the voice, say whose voice it is and the language it will speak.
   Tick the consent statement.
3. Read the passage aloud in a quiet room (30 to 60 seconds is best, 20 is the minimum), or upload a recording.
   Listen back, then **Create voice**.
4. The voice appears in the agent's voice list as "(cloned)". Choose it (or press **Use this voice**) and save. Choosing a
   Sarvam voice also moves the agent to a language that voice speaks. **My voices** lists, plays and
   deletes the workspace's voices; a voice an agent still uses cannot be deleted.

## How it works

* `POST /api/v1/voice-clones` (multipart, `provider` may be omitted or `sarvam`) sends the recording to Sarvam
  (`POST /voices/create`) and stores the returned voice id in `voice_clones` with the speaker's name, the consent text
  and its version, the time and who made it. The audio is not kept. Preview and delete call Sarvam with the account the
  voice was made on.
* The voice id is what the agent already uses to speak (`ai_agents.voice`). A Sarvam cloned voice has an id starting `svc-`; the gateway then
  speaks it through Sarvam's cloning endpoint (`POST /voices/clone/stream`, `internal/sarvam/clonetts.go`). It asks for
  headerless 16-bit audio at 8 kHz and converts it to the mu-law a phone line plays, because Sarvam's docs do not say how
  its own mu-law output is framed.
* A cloned voice is always reached with the account it was made on (`key_source`), even if the workspace later prefers
  the other account, and an agent never speaks with another workspace's clone.
* The consent statement and passage are in `app/services/voice_clones.py` (`CONSENT_VERSION`). Change the wording and
  bump the version: the API refuses a request that agrees to an older one.

## Rules built in

* **Consent is required** and stored. Creation and deletion are written to the audit log.
* **Whose voices a workspace may use.** A workspace can never use another's clone, even by pasting its voice id (the
  API refuses it), and a call falls back to the default Sarvam voice if an agent holds a voice it may not use.
* **Limits.** `VOICE_CLONES_MANAGED_CAP` (default 2) clones per workspace on CallPlus's account, and
  `VOICE_CLONES_OWN_CAP` (default 25) on a workspace's own. Each clone uses a voice slot on the account it was made on,
  and Sarvam limits slots by plan. Only Sarvam voices count. At most 5 clones an hour per workspace. Recordings: 20 seconds to 10 minutes, up to 25 MB.
* **Honesty.** Agents are told to say they are an AI when asked, and callers hear the disclosure at the start of a call.
  A cloned human voice makes that more important, not less.

## Before you offer it to customers

* **Check the plan.** Sarvam's docs do not say how cloning is enabled on an account
  (the API needs a `text_to_speech_voice_cloning` capability; the starter plan keeps up to 50 voices). A refused clone
  shows the reason in the dialog.
* **Languages and quality.** Test the clone with the fast model in the languages you promise before selling it.
* **Legal.** A voice can be personal data and people have rights over their likeness; rules differ by country. Have a
  lawyer review the consent wording and how you describe this feature.

## Not built yet

* Sarvam's WebSocket voice endpoint (the gateway uses the simpler HTTP stream). Sarvam voices cannot be verified by a
  voice captcha: the API has no consent field, so CallPlus records the consent itself.
* Not tried against the live Sarvam cloning API: it is a beta and needs the capability above. Make one real clone and one
  real call before offering it.
