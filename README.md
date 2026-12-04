# Bear: a multilingual AI phone receptionist for auto repair & body shops

**The problem:** shop owners miss calls with their hands in an engine. Each missed call is a lost job, and half the calls that do get answered are just "is my car ready?"
**What Bear does:** answers 24/7 in English, Spanish, and French (with a Kreyòl fallback, see below). It books drop-offs, checks repair status and done-by times, logs tows, and takes messages, and it warm-transfers to the owner when needed.

## Status
- **Live since December 4, 2026** on a real phone number, for the made-up demo shop **Vice City Auto**. The backend runs on Fly.io with a Neon Postgres database, the voice agent runs on ElevenLabs, and the number is a Twilio number imported into ElevenLabs.
- Bear started as a starter kit for the Miami AI Hackathon (November 14, 2026). `docs/PLAN.md` has the roadmap and the decision behind each task since then.
- Not built yet: text confirmations and owner SMS alerts (they wait on business-texting approval), a native Kreyòl voice, and onboarding for a real shop. The open decisions are listed at the end of `docs/PLAN.md`.
- Ground rule: no real shop names, phone numbers, addresses or emails in git. Real shop files live only on the deployed volume.

## What a caller can do
- **Book a drop-off** in an open slot from the shop's hours and bays.
- **Check a repair** by last name plus the phone on the ticket (caller ID counts) or the repair order number. Bear reads the status and the done-by time staff entered, and never guesses when the estimate has passed.
- **Request a tow.** Safety and 911 advice come first; the request goes to staff, with no automatic dispatch.
- **Leave a message**, with urgency and the language to call back in.
- **Reach a person.** During open hours Bear warm-transfers to the shop's transfer number.

Staff get an email for every booking, message and tow, see everything on `/admin`, and manage repair orders at `/admin/ros`.

## Architecture
```
Caller ──PSTN──> Twilio number ──(ElevenLabs native Twilio integration)──> ElevenLabs Agent "Bear"
                                                    │  STT → LLM → TTS
                                                    │  system tools: language_detection, end_call, transfer_to_number (warm)
                                                    │
        call start:  POST /elevenlabs/init ─────────┤  finds the shop by the dialed number; returns 12 dynamic
                                                    │  variables plus the greeting, language and voice
        during call: POST /tools/<name> ────────────┤  book_appointment, check_repair_status, request_tow, take_message
        after call:  POST /elevenlabs/post-call ────┤  HMAC-signed call summary
                                                    ▼
                                  FastAPI backend on Fly.io (backend/main.py, create_app() factory)
                                    /admin and /admin/ros   staff board and repair orders (HTTP Basic + CSRF)
                                    staff alert emails      Resend, sent in the background
                                    SQLAlchemy              Postgres (Neon) in production, SQLite locally
                                    shop config             shops/*.yaml; real shop files on the Fly volume
```
- **Multi-shop.** One agent serves every shop. The call-start webhook picks the shop from the dialed number, and each tool call carries `shop_id` from a dynamic variable the LLM never sees. A number no shop owns maps to `unknown`, which can only take messages.
- **The agent prompt holds no shop facts.** Name, hours, services, features and callback languages all arrive as dynamic variables (`agent/system_prompt.md`), so one prompt works for every shop.
- **Tool replies are read aloud.** Business errors, bad input and timeouts come back as HTTP 200 with a speakable message; only auth and transport problems use 4xx.
- **Privacy in logs.** No names, free text, bodies or secrets; phones are masked to the last 4 digits. Caller details go only into the delivered alert email.

## Go live
The backend refuses to start without real secrets (32+ characters, all different) unless `BEAR_ENV=dev`. Nothing in these steps belongs in git.

1. **Deploy the backend** to Fly.io with a Neon database: `docs/DEPLOY.md`.
2. **Write the shop file** and upload it to the Fly volume (`SHOPS_DIR=/data/shops`): `docs/SHOPS.md`. It holds the Twilio number, the transfer number, the three voice IDs and the alert inboxes.
3. **Create the ElevenLabs agent:** paste the prompt from `agent/system_prompt.md`, add Spanish and French with their greetings and voices, and add the 12 dynamic-variable placeholders. Settings and voice notes are in `agent/agent_config_notes.md`.
4. **Wire the webhooks:** the call-start webhook (`docs/ELEVENLABS_INIT.md`) and the post-call webhook (`docs/ELEVENLABS_POST_CALL.md`).
5. **Create the four tools** and attach them to the agent: `tools/README.md`. Then **Publish** the agent; edits stay in a draft until you do.
6. **Import the Twilio number** into ElevenLabs and assign the agent.
7. **Rehearse.** `python tools/rehearse.py --dry-run` shows the nine scripted callers; a real run (needs `ELEVENLABS_API_KEY` and `ELEVENLABS_AGENT_ID`, and uses ElevenLabs credits) checks that the live agent calls the right tool with the right details. Then work through the calls in `docs/PHONE_TEST_CHECKLIST.md` on a real phone.

### If a call drops before the greeting
Open the failed conversation in ElevenLabs and read its termination reason first. The two causes seen at go-live:
- **"Missing required dynamic variables in tools".** A tool or the prompt names a variable that nothing supplies. Every variable must be an ElevenLabs `system__` variable or one of the 12 the call-start webhook returns; `tests/test_tool_scripts.py` checks this for the tools. The same error appears when the call-start webhook fails, because then no shop variables arrive at all.
- **The call-start webhook returns 401.** The secret stored in ElevenLabs doesn't match `INIT_WEBHOOK_SECRET`. The backend log shows it as `"path":"/elevenlabs/init","status":401`.

## Haitian Creole: the honest answer
- **ElevenLabs Agents doesn't support Haitian Creole right now** (checked Nov 14, 2026). Agents can use every language their TTS model supports, and new agents default to Eleven v4 Turbo. The Eleven v4 list (90+ languages), the v3 list, and the Scribe speech-to-text list all include French and Spanish but **not Haitian Creole**.
  - https://elevenlabs.io/docs/help-center/product/eleven-agents/which-languages-can-i-use-with-eleven-agents
  - https://elevenlabs.io/docs/overview/capabilities/text-to-speech/eleven-v4
  - https://elevenlabs.io/docs/help-center/other/what-languages-do-you-support
  - https://elevenlabs.io/docs/overview/capabilities/speech-to-text (Supported languages section)
- **What Bear does today:** if a caller speaks Kreyòl, Bear switches to **French**, which ElevenLabs supports and many Haitian callers understand. It opens with one short Kreyòl line, then offers French, English, or Spanish, or takes a message flagged `callback_language: "ht"`. It promises a Kreyòl callback only when the shop lists `ht` in `callback_languages`.
- **Possible next step: real Kreyòl audio.** Google Cloud Text-to-Speech lists **Haitian Creole (Haiti), ht-HT**: https://docs.cloud.google.com/text-to-speech/docs/list-voices-and-types. Meta's open model **facebook/mms-tts-hat** also works: https://huggingface.co/facebook/mms-tts-hat. Either could generate a Kreyòl greeting or IVR prompt ("Peze 3 pou Kreyòl") to play in a Twilio IVR in front of the agent.
- **Roadmap: a full Kreyòl voice agent** would be a custom pipeline. Twilio Media Streams feeds a Kreyòl-capable STT (AssemblyAI advertises Haitian Creole: https://www.assemblyai.com/languages/haitian-creole; untested here), then an LLM, then Google ht-HT TTS.
- Every Spanish, French and Kreyòl line Bear speaks is listed in `docs/TRANSLATION_REVIEW.md` for native-speaker sign-off.

## Demo script (90 seconds, live call on speaker plus /admin on screen)
1. **Status (EN):** "Hey, it's Carlos Rivera, is my Malibu ready? The number on the ticket is 305-555-0101." Bear verifies last name + phone (or repair order 1001) and gives the status and the done-by time. Last name alone is not enough; Bear will ask for the phone or the repair order number, and can tell the caller it's at the top of the written estimate or on the deposit receipt.
2. **Booking (ES):** "Hola, necesito cambiar los frenos de mi Altima el lunes a las nueve." Bear switches to Spanish and books it. **The row appears on /admin live**, and the alert email arrives.
3. **Tow:** "My car's smoking on I-95 near exit 12." Bear asks about safety first and gives the 911 advice, then logs the tow, which shows up on /admin.
4. **Kreyòl:** "Bonjou, mwen bezwen yon estimasyon pou pòt machin mwen." Bear switches to French and takes a message flagged for a Kreyòl callback.
5. **Transfer:** "Let me talk to the owner." During open hours Bear does a warm transfer to the shop's transfer number.

Reset between runs (only when `BEAR_ENV=dev`): `curl -u "admin:$ADMIN_PASSWORD" -X POST localhost:8000/admin/reset`

## Files
- `backend/main.py`: the FastAPI app (`create_app()` factory), its middleware and routes. `backend/bear/` holds the modules: shop config, store, call-start and post-call webhooks, admin, alerts, spoken ETAs and input validation. `backend/migrations/` is Alembic.
- `backend/requirements*.txt` and `*.lock`: dependencies and their hashed lockfiles. `Dockerfile` and `fly.toml` build and run the deployed app.
- `shops/*.yaml`: one config file per shop (hours, holidays, bays, numbers, languages, voices, greetings, features, alerts). See `docs/SHOPS.md`; `vice-city-auto.yaml` is the made-up demo shop.
- `agent/system_prompt.md`: persona, language rules, the call flows, guardrails, and the first messages. `agent/agent_config_notes.md`: settings, voice picking, Voice Design prompts, the transfer rule.
- `tools/*.json`: ElevenLabs webhook tool configs. `make_tools.py` regenerates them from `PUBLIC_BASE_URL`, `create_tools_via_api.py` uploads them and fills in the tool secret's id, and `rehearse.py` runs the scripted callers in `rehearsal_cases.yaml` against the live agent. Setup steps: `tools/README.md`.
- `docs/`: `DEPLOY.md` (Fly.io + Neon, every environment variable), `SHOPS.md`, `ELEVENLABS_INIT.md`, `ELEVENLABS_POST_CALL.md`, `PERSISTENCE.md`, `PHONE_TEST_CHECKLIST.md`, `TRANSLATION_REVIEW.md` and `PLAN.md`.
- `tests/`: the pytest suite, including scripted call flows in `tests/scenarios/*.yaml`.
- `.env.example`: environment variables with placeholder values.

## Run the backend locally
Requires Python 3.11+ (tested on 3.13).

```bash
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r backend/requirements-dev.lock   # pinned runtime + dev deps
cp .env.example .env                               # then replace every CHANGE_ME value; never commit .env
set -a && . ./.env && set +a                       # load the variables into this shell
cd backend
alembic upgrade head                              # required before app startup
python -m bear.seed --demo                         # optional demo repair orders
uvicorn --factory main:create_app --reload --port 8000 --no-access-log
```

Installs use the hashed lockfiles (`backend/requirements.lock` for runtime, `backend/requirements-dev.lock` for dev). After you change `backend/requirements.txt` or `backend/requirements-dev.txt`, refresh the pins:

```bash
pip-compile --allow-unsafe --generate-hashes --no-strip-extras --output-file=backend/requirements.lock backend/requirements.txt
pip-compile --allow-unsafe --generate-hashes --no-strip-extras --output-file=backend/requirements-dev.lock backend/requirements-dev.txt
```


`main:app` no longer exists. The app is built by the `create_app()` factory, which reads settings when it starts. With the `CHANGE_ME` placeholder still in place it refuses to start (the secret is too short), which is on purpose.

To run it in Docker or deploy it (Fly.io + Neon), see `docs/DEPLOY.md`.

### Environment
| Variable | Required | Default | What it does |
|---|---|---|---|
| `TOOL_SECRET` | yes (unless `BEAR_ENV=dev`) | none | Shared secret every `/tools/*` call must send in `X-Tool-Secret`. Min 32 chars. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `INIT_WEBHOOK_SECRET` | yes (unless `BEAR_ENV=dev`) | none | Shared secret ElevenLabs must send in `X-Init-Webhook-Secret` to `POST /elevenlabs/init`. Min 32 chars and different from `TOOL_SECRET`. |
| `INIT_WEBHOOK_SECRET_PREVIOUS` | no | none | Previous init secret, also accepted during rotation. If set, same 32-char and not-`TOOL_SECRET` rules as `INIT_WEBHOOK_SECRET`. |
| `POST_CALL_WEBHOOK_SECRET` | for call summaries | none | HMAC secret ElevenLabs generates for the post-call webhook. If it's unset, `POST /elevenlabs/post-call` returns 503. It must differ from `TOOL_SECRET` and `INIT_WEBHOOK_SECRET`. See `docs/ELEVENLABS_POST_CALL.md`. |
| `ADMIN_USER` | no | `admin` | HTTP Basic username for `/admin`. |
| `ADMIN_PASSWORD` | for `/admin` | none | HTTP Basic password. If unset, `/admin` returns 503. |
| `BEAR_ENV` | no | none | Set to `dev` for local hacking: allows starting without `TOOL_SECRET` (tools are then open, with a warning) and enables `POST /admin/reset`. Never set it in production. |
| `TOOL_DEADLINE_MS` | no | `4000` | Deadline in ms for `POST /tools/*` (positive integer; anything else stops startup). On timeout the tool returns `200 {"ok": false, "error": "timeout", ...}` and the abandoned worker can no longer save. `/health` and `/admin` have no deadline. |
| `ALERTS_MODE` | no | `log` | `off`, `log` (one log line per booking, message or tow, with no caller details; nothing delivered) or `email` (also emails the shop file's `alerts.email` list, in the background, never failing the tool call). |
| `ALERTS_EMAIL_API_KEY` | with `ALERTS_MODE=email` | none | Resend API key. A secret: never log or commit it. |
| `ALERTS_EMAIL_FROM` | with `ALERTS_MODE=email` | none | Sender, e.g. `Bear <alerts@your-domain>`, on a domain verified in Resend. |
| `PUBLIC_BASE_URL` | no | none | Public https origin; used by `tools/make_tools.py` and for the `/admin` link in alert emails. |
| `DATABASE_URL` | no | `sqlite:///./vicecity.db` | SQLAlchemy database URL, relative to the working directory for SQLite. Never log it. |
| `SHOP_ID` | no | `vice-city-auto` | Default shop used by tools; lowercase letters, digits and hyphens, starting with a letter or digit, up to 64 characters. It must have a file in `SHOPS_DIR`. |
| `SHOPS_DIR` | no | the repo's `shops/` | Folder with one `<shop_id>.yaml` per shop. Every file is validated at startup and any problem stops the app. |

Endpoints: `GET /health` (public, returns only `ok` and `time`), `POST /tools/{book_appointment,check_repair_status,request_tow,take_message}` (need `X-Tool-Secret`), `POST /elevenlabs/init` (call-start webhook, needs `X-Init-Webhook-Secret`; see `docs/ELEVENLABS_INIT.md`), `POST /elevenlabs/post-call` (post-call summaries, needs a valid `ElevenLabs-Signature`; see `docs/ELEVENLABS_POST_CALL.md`), `GET /admin` (HTTP Basic, `?shop=<id>` or `?shop=unknown`), `GET|POST /admin/ros` (HTTP Basic; staff create, edit and close repair orders and set the done-by time Bear reads to callers), `POST /admin/reset` (dev only, HTTP Basic). Repair status needs the **last name plus the phone number or the repair order number** on the ticket (the number at the top of the written estimate, or on the deposit receipt). A caller phoning from the number on the ticket only needs the last name: the tool checks caller ID.

### Postgres
Set `DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST:5432/DATABASE` in your environment, then run `alembic upgrade head` from `backend/` before starting the app. `postgres://` and `postgresql://` URLs are also normalized to psycopg. For TLS, append `?sslmode=require`. Keep real credentials out of source control and logs.

Neon (the production DB): paste Neon's connection string as-is, e.g. `DATABASE_URL=postgresql://USER:PASSWORD@ep-example-123456.us-east-2.aws.neon.tech/vicecity?sslmode=require`. The engine uses `pool_pre_ping`, so connections dropped while Neon's compute is suspended are replaced. On Fly.io the URL is a Fly secret, not a value in `fly.toml`, and `alembic upgrade head` runs as the release command on every deploy. Outside `BEAR_ENV=dev` the app refuses a `sqlite:` URL, so use SQLite only locally.

The app requires all six tables at startup and never creates or seeds them automatically. Demo data is optional: `python -m bear.seed --demo --shop vice-city-auto` upserts four repair orders. `/admin?shop=vice-city-auto` selects a shop's newest 50 rows per section. The dev reset clears only the configured shop and reloads its demo orders.

### Tool responses and input rules
- Every tool body may include `shop_id` (defaults to `SHOP_ID`); a well-formed id with no shop file returns `200 {"ok": false, "error": "unknown_shop", ...}`.
- Every tool reply has `ok`. Bad input comes back as `200 {"ok": false, "error": "invalid_input", "field": "...", "message": "<speakable hint>"}` so the agent can re-ask; an unexpected server error is `200 {"ok": false, "error": "internal_error", ...}`; a deadline miss is `error: "timeout"`.
- Phones are normalized to E.164 (US default, 10 or 11 digits). Dates are `YYYY-MM-DD` within 60 days; times `HH:MM`. Names max 80 chars, free text max 500; control characters are stripped.
- Before auth runs, `/tools/*` requires `Content-Type: application/json` (else 415), a body of at most 16 KB (else 413) and a JSON object (else 400).

### Logs
The app writes one JSON line per request to stdout (logger `bear.request`), e.g.
`{"request_id":"…","method":"POST","path":"/tools/take_message","tool":"take_message","conversation_id":"conv_smoke1","ts":"…+00:00","level":"info","event":"request","status":200,"latency_ms":16.9,"ok":true,"phone":"***0199"}`.
Only allowlisted fields are logged: phones as the last 4 digits, never names, vehicles, addresses, notes or other free text, no headers, query strings, bodies, exception messages or secrets. `X-Request-Id` (if it matches `[A-Za-z0-9._-]{1,64}`, otherwise generated) is echoed on every response; `X-Conversation-Id` is logged when it is valid. Run uvicorn with `--no-access-log`: its default access log prints client IPs and raw query strings.

## Run the tests
From the repo root, with the dev requirements installed:

```bash
python -m pytest                                   # whole suite (config in pyproject.toml)
python -m pytest --cov --cov-report=term-missing   # with coverage for backend/ and tools/
```

Lint and format (same pinned ruff as CI): `ruff check . && ruff format --check .`

### CI (GitHub Actions)
On every push and pull request:
- **tests**: pytest on Python 3.11 and 3.13 with `--cov-fail-under=80`; `coverage.xml` is uploaded as an artifact. A separate job runs `python -m pytest -m pg` against a Postgres 17 service.
- **quality**: `ruff check` and `ruff format --check`.
- **security**:
  - CodeQL (security-and-quality queries; the SARIF file is kept as an artifact and summarized, and any error-level finding fails the job);
  - `pip-audit --strict` on the hashed lockfile;
  - gitleaks over the full git history.

Security also runs weekly. Dependabot opens weekly grouped updates for pip and the pinned actions. The repo is public and `CODE_SCANNING_UPLOAD` is already set, so CodeQL results are uploaded to the Security tab.

The tests use only dummy secrets and temporary SQLite databases. The default suite never calls external services or writes into `tools/`. To run the optional Postgres tests against a disposable test database, set `BEAR_TEST_PG_URL` and run `python -m pytest -m pg`; these tests migrate and reset test data.
Compliance note for real deployment: Florida requires all-party consent to record calls (Fla. Stat. 934.03), which is why the greeting says the call may be recorded. Bear doesn't volunteer that it's an AI and never claims to be human; if a caller asks whether they're talking to a person, a bot, or an AI, it answers truthfully and keeps helping. No Florida law explicitly requires an AI disclosure on inbound calls; revisit this if the shop takes calls covered by a state that does.
