# Task: remove ElevenLabs and Twilio from CallPlus

Repos on this machine: backend `/Volumes/RaushanSSD/autonxt/call-center-backend` (FastAPI, Python `uv`, Go realtime gateway in `apps/realtime`, tests in `tests/`) and frontend `/Volumes/RaushanSSD/autonxt/call-center-frontend` (Next.js 16, vitest).

The owner does not need either one. CallPlus is for Indian businesses only; Exotel is the phone provider and Sarvam is the speech provider.

## Background

- The earlier work in this project added ElevenLabs, Deepgram and own-LLM provider choices, Sarvam and ElevenLabs voice cloning, browser web calls and an international pricing row.
- The international parts are already being removed:
  - Calls to non-Indian numbers are blocked (`credits.py` `is_outside_india`, `check_outbound_allowed` returns `not_india`).
  - Another agent is removing PayPal and the international billing rows in both repos. Re-read `credits.py`, `wallet.py`, `config.py`, billing components and payments code before editing them, and keep changes there minimal.
- Production may still hold agents using ElevenLabs and workspaces connected to Twilio. Never drop tables or columns. Old rows with `provider = twilio` or `tts_provider = elevenlabs` must not crash any endpoint (ElevenLabs agents must fall back to Sarvam at runtime).
- The owner deploys with `deploy/digitalocean/deploy.sh` personally. Never run it and never touch the production server.

## Scope

1. **ElevenLabs, end to end.**
   - Backend: `integrations/speech_providers.py` (ElevenLabs parts), `providers.py`, `credentials.py`, `managed.py`, `core/config.py`, `api/v1/integrations.py`, `api/v1/voice_clones.py`, `services/voice_clones.py` (keep Sarvam cloning working), schemas, `services/agent_engine.py`, `connection_health.py`, `platform_admin.py`, env examples, docs.
   - Go: delete `apps/realtime/internal/elevenlabs`, and its use in `session/session.go` and `session/tts.go`.
   - Frontend: `speech-providers.tsx`, `world-providers.tsx`, `voice-clone-dialog.tsx`, `language-field.tsx`, the integrations page and hub, `agents/[id]/page.tsx`, `lib/sarvam.ts`, `lib/api/endpoints.ts`, `types/api.ts`, `answers.ts`, the terms wording.
   - Remove the non-Indian language list (`INTERNATIONAL_LANGUAGES`): agents become Indian-languages-only on Sarvam voices.
2. **Twilio as a telephony provider.** It appears in about 81 Python files, 27 test files and 37 frontend files (`grep -rli twilio`). Calls, number provisioning, IVR, SIP trunks, recordings, voicemail detection, webhooks, workspace credentials, platform settings and admin must become Exotel-only, or be removed cleanly where they only existed for Twilio.
   - **Do not break** the Go package `apps/realtime/internal/twilio` or the `/ws/twilio` path. They are the Twilio-style media-stream protocol that the Exotel bridge and web calls also use. Renaming the package is optional and must keep every test green.
3. **Docs, env examples and user-facing text** must no longer mention ElevenLabs or Twilio, except a short note that they were removed.

## Process

- Write a short plan first, listing every feature that depends on Twilio and what happens to it (kept on Exotel, or removed). Ask the owner before removing a user-visible feature that has no Exotel equivalent.
- Work in small steps and run tests after each step.
  - Backend: `DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/callcenter_test REDIS_URL=redis://localhost:6379/1 uv run --no-sync python -m pytest <paths> -q -p no:cacheprovider` (the whole suite takes about 12 minutes; run it in the background).
  - Go: `cd apps/realtime && go vet ./... && go test ./...`
  - Frontend: `npx tsc --noEmit && npx vitest run`, then `NEXT_PUBLIC_API_BASE_URL=https://callplus.autobot360.com/api/v1 npx next build`.
- Known failures that existed before this work: `tests/test_row_level_security.py` (2 tests, the test database user is a superuser) and 3 tests in `tests/test_wallet.py`. Compare against that baseline.
- Do not commit unless asked.

## Done means

No ElevenLabs or Twilio code or UI text remains (grep finds only the neutral protocol package and path, and migration history). Exotel calls, web calls, Sarvam voices and Sarvam voice cloning still work. All three test suites match the baseline. A summary lists what was removed, what was kept, and anything that needs the owner's decision.
