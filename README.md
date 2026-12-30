# AB Lehenga House WhatsApp bridge

Bridges Meta's WhatsApp Cloud API test number to the AB Lehenga House
FastWorkflow 2.17.31 agent at
`https://ablehenga-backend-6s4otzr4ka-el.a.run.app`.

See [CONNECTING_WHATSAPP.md](CONNECTING_WHATSAPP.md) for the general
contract this is built from. Notable deviations, because the live agent's
`/openapi.json` does not match that doc exactly:

- `POST /initialize` sends `user_id` and
  `startup_action.command_name = set_root_context`. Later calls use the
  bearer access token. `POST /refresh_token` renews it.
- After a customer photo, the bridge asks **Search pieces** or **Use for
  try-on**. Search pieces uploads the photo to `POST /clothing_photo`.
- Try-on uses `POST /try_on` with the stored full-length photo and the
  card's `product_id`. Each product card is sent with a **Try on** button.
  Two or more products are sent as a horizontally scrollable WhatsApp
  carousel of up to 10 cards; 11 or 12 products are split across two
  carousels. A single product, or a carousel WhatsApp rejects, is sent as
  separate cards.
  The bridge remembers which piece that card showed, so tapping Try on
  still works after a later search. If the shopper taps Try on before a
  photo is saved, the bridge asks for a full-length photo and then runs
  that piece automatically.
- Voice notes stay in the bridge with Sarvam, Yes/No confirm, and spoken
  replies. The bridge does not call `POST /voice_note`. See
  [app/voice.py](app/voice.py).
- `/invoke_agent` usually returns spoken text in
  `command_responses[].response`. Product cards are read from that JSON
  when present, from `traces[].response_text`, and from top-level
  `products`.
- Text messages only: OpenAI detects each message on its own. English stays
  English. Romanized Indian language such as Hinglish or Gujlish is
  translated for catalog search, then the agent reply is rewritten into the
  same romanized language. Native-script text keeps the previous language
  instruction. Voice, photos, and try-on are unchanged. See
  [app/romanize.py](app/romanize.py).
- Operator dashboard at `/dashboard`: password login, WhatsApp-style chat
  history, IST timestamps, stored photos and voice notes. See
  [app/dashboard.py](app/dashboard.py).

## Setup

```bash
cd /home/vezingg/lahenga_whatsapp
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # .env already exists here with the WhatsApp test
                       # number credentials filled in; add OPENAI_API_KEY
                       # (required for photo understanding) and optionally
                       # SARVAM_API_KEY (voice notes)
```

Required before romanized text replies work: `OPENAI_API_KEY` in `.env`.
Photo search and try-on use the agent media endpoints and do not need
OpenAI. Without the key, text replies stay as the agent wrote them.
Optional for voice: `SARVAM_API_KEY` in `.env`. Without it, voice notes get
a short "not supported" reply; text and photos still work.

## Run locally

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

```bash
curl -sS http://localhost:8080/health
# {"status":"ok"}
```

### Expose it to Meta with a tunnel

Meta needs a public HTTPS URL to call. Any tunnel works, for example
cloudflared:

```bash
cloudflared tunnel --url http://localhost:8080
```

or ngrok:

```bash
ngrok http 8080
```

Copy the printed `https://...` URL.

### Point the Meta app at the tunnel

In the Meta developer console, WhatsApp -> Configuration:

- Callback URL: `https://<tunnel-url>/webhooks/whatsapp`
- Verify token: the value of `WHATSAPP_VERIFY_TOKEN` in `.env`
- Subscribe to field `messages`

Or run the script (needs `META_APP_ID` in `.env`):

```bash
python scripts/configure_meta_webhook.py https://<tunnel-url>/webhooks/whatsapp 1751852359829329
```

### Test

```bash
# signature check works, no real Graph/agent calls happen for the bad case
python scripts/simulate.py bad-signature

# a real text turn through the whole pipeline
python scripts/simulate.py text "show me red bridal lehengas"
python scripts/simulate.py text "apke pas konsi konsi products he"
python scripts/simulate.py text "tamari jode shu shu products che?"

# tap a reply button (needs a matching in-memory prompt on the running bridge)
python scripts/simulate.py button photo_search
python scripts/simulate.py button photo_tryon
python scripts/simulate.py button tryon:0
```

Then from a phone on the test number's allowlist, send `hi`, a photo, and
(if `SARVAM_API_KEY` is set) a voice note to the test number. After a
search, each product card has a **Try on** button. Send a full-length photo
and choose **Use for try-on**, or tap Try on first and send the photo when
asked.

Open `/dashboard`, sign in with `DASHBOARD_PASSWORD`, and the chat should
appear with IST times, photos, and voice notes.

## Local-run behaviour note

`WEBHOOK_INLINE=0` (the default here) acks the webhook with `200`
immediately and processes the turn in a background `asyncio` task. This
matters because one test turn against the live agent took about 97
seconds; Meta would otherwise retry the delivery before the first turn
finishes. When this moves to Cloud Run, set `WEBHOOK_INLINE=1` so the turn
finishes inside the request, since Cloud Run can freeze the CPU after the
HTTP response is sent (see CONNECTING_WHATSAPP.md).

## Rotating credentials

The access token and app secret for this test number were shared in chat.
Treat `.env` as sensitive (it's git-ignored) and rotate the token to a
System User token before relying on this beyond testing, via
`https://developers.facebook.com` -> System Users, or by regenerating the
temporary token and updating `WHATSAPP_ACCESS_TOKEN` in `.env` and
restarting the process.

## Environment reference

| Variable | Required | Notes |
|---|---|---|
| `WHATSAPP_PHONE_NUMBER_ID` | yes | Phone number ID, not the dialable number |
| `WHATSAPP_ACCESS_TOKEN` | yes | Bearer token for Graph API sends |
| `WHATSAPP_VERIFY_TOKEN` | yes | Must match the Meta console webhook verify token |
| `META_APP_SECRET` | yes | Checked against `X-Hub-Signature-256` |
| `AGENT_API_URL` | yes | `https://ablehenga-backend-6s4otzr4ka-el.a.run.app` |
| `AGENT_TIMEOUT_SECONDS` | no | default `120` |
| `TRYON_TIMEOUT_SECONDS` | no | default `180`, used for `POST /try_on` |
| `OPENAI_API_KEY` | needed for romanized text | per-message romanized text replies |
| `OPENAI_VISION_MODEL` | no | default `gpt-4o-mini` |
| `OPENAI_TEXT_MODEL` | no | default `gpt-4o-mini`, used for text language detect and romanized rewrites |
| `DASHBOARD_PASSWORD` | needed for `/dashboard` | login password; missing password keeps the dashboard closed with `503` |
| `DASHBOARD_SESSION_SECRET` | no | HMAC secret for the dashboard cookie |
| `FIRESTORE_COLLECTION` | no | default `conversations_lenehga` |
| `MEDIA_BUCKET` | no | GCS bucket for stored photos and voice notes |
| `CONVERSATION_LOGGING` | no | default `1`; `0` turns dashboard logging off |
| `SARVAM_API_KEY` | no | omit to disable voice notes |
| `SARVAM_SPEAKER` | no | default `shubh_enhi_ads`, Bulbul v4 Flash |
| `VOICE_CONFIRM` | no | default `1`, Yes/No before calling the agent |
| `WEBHOOK_INLINE` | no | `0` locally, `1` on Cloud Run |
| `META_WABA_ID` | no | for `scripts/configure_meta_webhook.py` only |
| `META_APP_ID` | no | for `scripts/configure_meta_webhook.py` only |
