# AI follow-up calls

Calls back people who **contacted us first**, answers questions, agrees a
price inside Ryan's private range, and books the walkthrough. Code:
`backend/services/ai_call_service.py`, `backend/services/ai_call_pricing.py`.

## Off until tested

| `AI_CALLS` | What happens |
| --- | --- |
| `off` (default) | Nothing dials. `/api/ai-calls/simulate` still works (no Twilio, no texts, no writes). |
| `test` | Only `POST /api/ai-calls/test` works. It calls Ryan's own phone (`OWNER_PHONE`) as a pretend lead. Nothing is written to Airtable. |
| `on` | `POST /api/ai-calls/lead/{id}` calls a lead that passes every check. |

Nothing runs on a timer. A call is placed only when someone (Ryan or the COO
bot) posts to the endpoint with the app password.

## Settings (API service)

| Name | Needed | What |
| --- | --- | --- |
| `AI_CALL_PRICING_JSON` or `AI_CALL_PRICING_FILE` | yes | Private price book (shape in `ai_call_pricing.py`). **Never commit real prices; this repo is public.** Without it the assistant never says a number and books walkthroughs only. |
| `OPENAI_API_KEY` | yes | Conversation (gpt-4o-mini) and the pre-rendered voice (gpt-4o-mini-tts "marin"; Chirp3 `<Say>` fallback). |
| `RYAN_CALENDAR_ICS_URL` | optional | Ryan's private iCal (busy-time) link. Walkthrough times skip busy blocks. Without it, Ryan's summary says "calendar NOT checked". Recurring events are not expanded. |
| `SQUARE_ACCESS_TOKEN` + `SQUARE_LOCATION_ID` | optional | Creates a Square payment link for the deposit (one try). `SQUARE_ENV=sandbox` for testing. |
| `SQUARE_DEPOSIT_URL` | optional | Static Square link used when the API isn't set or fails. |
| `CASHAPP_URL` / `CASHAPP_HANDLE` | optional | Used in the customer deposit text only when Square is not configured. `CASHAPP_URL` must be a real `https://cash.app/$…` link (no placeholders). |
| `VENMO_URL` / `VENMO_HANDLE` | optional | Same, only if `VENMO_URL` is a real `https://venmo.com/…` page. A handle alone is not enough; we do not invent a Venmo URL. |
| `AI_CALL_JOBS_PRICE_FIELD` | optional | Jobs field ID for the agreed price (the price is always in the Job name). |
| `AI_CALL_VISIT_HOURS` / `AI_CALL_VISIT_DAYS` / `AI_CALL_VISIT_MINUTES` | optional | Walkthrough slots. Defaults `9,13,16`, Mon-Sat (`0,1,2,3,4,5`), 60 minutes. |
| `AI_CALL_MODEL`, `AI_CALL_MODEL_TIMEOUT` | optional | Defaults `gpt-4o-mini`, 3.5 s. A slow or malformed model answer is retried once inside the turn. One empty turn asks the caller to repeat; two in a row ends the call politely. |

The pause after the caller stops talking is set in the app: Settings > AI call pause (`ai_call_speech_wait` in the App Settings table). `Auto` (default) answers at the first pause; 1-5 are whole seconds, because Twilio does not take fractions. It is read when a call is placed, so a change applies to the next call. Each turn logs `AI call turn timing: ... model_ms= tts_ms= server_ms=`.

Deposit amount comes from `deposit_pct` in the price book (0.5 means 50%).
That deposit is to start the job and buy materials; the rest is due when the
work is done. It is never a fee to hold a walkthrough or "lock in a spot."
A walkthrough-only booking does not mention a deposit. If Square is not
configured, the customer is told Ryan will send the deposit invoice and,
when a verified Cash App or Venmo link is set, that they can also send
the start-of-job deposit there and should note their name and address
with the payment. Placeholder payment links are never sent.

## Voice engine: ConversationRelay (default) or classic Gather

Settings > AI call voice & pause > Voice engine (`ai_call_voice_engine`: `relay` or `classic`, default `relay`). Read when a call is placed, so a change applies to the next call.

- **ConversationRelay** (`relay`): the answer TwiML is `<Connect><ConversationRelay>`. Twilio does speech-to-text (Deepgram Flux), end-of-turn detection, interruptions and the voice (ElevenLabs Jessica `cgSgspJ2msm6clMCkdW9-v4_turbo-0.35_0.75`, conversational, casual settings). There is no `welcomeGreeting`: on outbound calls the assistant stays quiet until the callee answers (any first words). After that utterance ends it says a short "Hi, is this {name}? This is Ryan's assistant with The Shirtless Handyman." If nobody speaks for about 7 seconds it offers a soft "Hi, is this {name}?" at most. A machine or voicemail is hung up on; no message is left. The app gets the caller's words over the websocket `/api/twilio/voice/ai-call/relay` and streams the reply back as text, sentence by sentence.
  - Same brain and guardrails as classic (`services/relay_call.py` calls `decide()`): ballpark + walkthrough lines, the licensing line and the AI line come from code. The model's own sentences are streamed only on plain "ask" turns, and any sentence with a dollar figure, a licensing slip or an identity slip is never sent.
  - Silence for 8 s after the assistant finishes: the "not a good time" line, then the call ends.
  - If ConversationRelay fails to start (for example the AI/ML addendum is not accepted, or a voice is rejected), the `<Connect action>` callback `/api/twilio/voice/ai-call/relay-done` puts the same call on the classic path.
  - Each turn logs `AI relay turn timing: turn= stt_final_ms= first_token_ms= first_text_ms= first_audio_ms= speech_end_to_audio_ms=`, measured from Twilio's `clientSpeaking off` / prompt / `agentSpeaking on` events.
  - Kill switch: env `AI_CALLS_RELAY=off` forces classic for every call. Optional env: `AI_CALL_RELAY_VOICE` (ElevenLabs `voiceId-model`), `AI_CALL_RELAY_STT_MODEL` (Deepgram model, default `flux`).
  - One-time Twilio console step: Voice > Settings > Privacy & Security (or General), accept the "Predictive and Generative AI/ML Features Addendum".
  - Cost: Twilio lists ConversationRelay at $0.07/min, on top of normal voice minutes.
- **Classic** (`classic`): `<Gather input="speech">` turns with the pause setting below.

## Guardrails (in code)

- Only leads with an inbound call/text, a reply, or a consent flag. Never a
  cold public-record lead. Opt-outs and Do Not Contact block. 9am-6pm in the
  lead's time zone. One AI call per lead per 24 h, two total.
- The model never sees or says a number. It asks to quote/counter/accept and
  the code tracks the price internally (open, then equal steps down to the
  floor, never below). Spoken lines never include an exact dollar amount or a
  per-square-foot rate: only a vague ballpark (for example "usually in the
  few-thousand range"), then a free walkthrough where Ryan gives the exact
  number. A customer's own number is accepted only inside the range. Any
  dollar figure the model writes itself is dropped.
- Says it is Ryan's assistant; admits being an AI assistant when asked; never
  claims to be Ryan; license answer is the honest line only.
- On outbound calls the assistant stays quiet until the callee answers (any
  first words). After that utterance ends: "Hi, is this {name}? This is Ryan's
  assistant with The Shirtless Handyman." If nobody speaks for about 7 seconds,
  a soft "Hi, is this {name}?" at most. A machine or voicemail is hung up on;
  we do not leave a message.
- One try for every paid call (Twilio, OpenAI, Square, Airtable). No retries.

## After the call

- Leads: Activity Log `ai_call ... outcome=...` and the transcript on Notes.
- Jobs (`tblye2vOwAli05sEw`): a `quoted` row when a price was agreed or a
  walkthrough booked, linked to the lead, source `phone/text`.
- Customer: one summary text (price, exclusions, walkthrough, and, after a close, the start-of-job deposit and completion balance). A walkthrough-only booking does not mention a deposit.
- Ryan: one summary text (outcome, price vs floor, walkthrough, calendar check).

## Twilio webhooks

Set per call by the API; nothing to configure on the number:
`/api/twilio/voice/ai-call/{answer,turn,status,amd}` (signature-checked).

## Try it

```
# dry run (no call)
curl -X POST $API/api/ai-calls/simulate -H "x-app-password: ..." -H 'content-type: application/json' \
  -d '{"lead": {"decision_maker": "Jane", "opportunity_type": "Shower"}, "lines": ["Yeah, tub to shower, normal size", "Can you do it cheaper?", "Okay deal"]}'
# with AI_CALLS=test: call Ryan's phone
curl -X POST $API/api/ai-calls/test -H "x-app-password: ..." -H 'content-type: application/json' -d '{"project": "tub to shower"}'
```
