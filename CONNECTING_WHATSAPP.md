# Connecting a product agent to WhatsApp

This repo is the **bridge**. It is not the shopping agent.

A customer writes to a WhatsApp test number. Meta calls this Cloud Run service. The bridge turns that message into a session on a separate agent service, then sends the agent's reply back through the WhatsApp Cloud API.

Use this file when the next product needs its own agent and its own test number. Do not point that number at the Shopify bridge. Deploy a second copy of this service, with its own secrets, its own Cloud Run name, and its own agent URL.

The live Shopify example:

| Piece | Value |
|---|---|
| GCP project | `keycaco` |
| Region | `asia-south1` |
| Bridge service | `shopify-whatsapp-bridge` |
| Agent | `https://agent-shopify-810784016825.us-central1.run.app` |
| Public URL | `https://shopify-whatsapp-bridge-6s4otzr4ka-el.a.run.app` |
| Webhook | `{service-url}/webhooks/whatsapp` |

---

## Architecture

```text
Customer phone
      │  WhatsApp message
      ▼
Meta WhatsApp Cloud API
graph.facebook.com/v25.0
      │
      │  GET  /webhooks/whatsapp     verify handshake
      │  POST /webhooks/whatsapp     inbound message, signed
      ▼
Cloud Run bridge  (this repo, public, port 8080)
  app.main
      │
      ├── Graph media download     photo bytes, voice-note bytes
      ├── Sarvam                   speech-to-text, translate, text-to-speech
      ├── ffmpeg                   MP3 reply -> OGG/Opus voice note
      │
      │  one session per customer phone
      │  POST /initialize
      │  POST /invoke_agent          text and confirmed voice
      │  POST /reference_image       photo bytes + caption
      ▼
Cloud Run agent  (the product, separate service)
      │  image understanding lives here: describe the photo,
      │  search the catalog, return matching product cards
      │
      │  reply text, optional catalog_products
      ▼
Bridge sends the reply with Graph API
  text, product images, voice note, Yes/No buttons
      │
      ▼
Customer phone

Also on the same bridge, for operators only:
  /dashboard          stored chats, IST timestamps, takeover
  /updatesecret       paste a new WhatsApp token
  /health             liveness
```

Three systems stay separate on purpose:

1. **Meta** owns the test number, the access token, and the webhook subscription.
2. **This bridge** owns WhatsApp I/O, signatures, photo download, product-image sending, Sarvam voice, and the conversation log.
3. **The product agent** owns the catalog, the cart, image understanding, and the reply. It never sees a WhatsApp media id and it never calls Graph API or Sarvam.

The Shopify agent is only an HTTPS dependency. `deploy.sh` does not redeploy it. A new product deploys its own agent, then sets `AGENT_API_URL` on a new bridge.

### What happens to one text message

1. Meta `POST`s the webhook. The bridge checks `X-Hub-Signature-256` with `META_APP_SECRET` and rejects a bad signature with `403`.
2. It reads `messages[].from` and keeps digits only (`9198…`, no `+`).
3. It skips a WhatsApp message id it has already handled. Meta retries, and Cloud Run can receive the same delivery twice.
4. It marks the message read and shows typing.
5. It locks that phone so two messages from the same person are not sent to the agent at once. A second turn while the first is running gets `409` from the agent; the bridge retries that once.
6. It calls the agent and sends the reply. The webhook response waits for that whole turn. Cloud Run can freeze the CPU after the HTTP response, so the work cannot be left in the background.
7. It writes the customer message and the reply to Firestore. A logging failure does not block the WhatsApp reply.

Photos, image understanding, and voice are separate paths. They are written out below. Other file types get a short notice and never reach the agent.

---

## What the product agent must expose

The bridge already speaks this API. A new product agent has to match it. Details of the photo response are in [whatsapp_image_api.md](whatsapp_image_api.md).

| Call | When | Body |
|---|---|---|
| `POST /initialize` | First message from a phone, or after the session is gone | `{"channel_id": "whatsapp_<digits>", "user_id": "<digits>"}` |
| `POST /invoke_agent` | Text, and a confirmed voice note | `{"user_query": "...", "timeout_seconds": 90}` plus `Authorization: Bearer <access_token>` |
| `POST /reference_image` | JPEG, PNG, or WebP, max 5 MB | multipart `file` and `note` (the caption) |
| `POST /refresh_token` | Access token expired (`401`) | `Authorization: Bearer <refresh_token>` |

`/initialize` must return `access_token`. `refresh_token` and `expires_in` should be returned too. `expires_in` defaults to 3600 seconds if it is missing.

Reply text is read from `command_response.response`, then `command_responses[0].response`. Product cards are read from `catalog_products` (`title`, `image_url`, `price`, `vendor`). If `guardrail.action` is `blocked`, the text is sent and the product images are not.

Typed messages get a language instruction appended by the bridge: answer in the customer's language and writing, and do not treat that instruction as a search. Voice notes are translated to English first, and that instruction is left off.

The agent must allow **unauthenticated** `POST /initialize` from Cloud Run, then require the bearer token on later calls. Only one turn per `channel_id` at a time.

The agent does not need WhatsApp credentials or a Sarvam key.

---

## Photos and image understanding

Image understanding is the agent's job. The bridge never describes a photo and never searches the catalog. It only moves bytes.

A WhatsApp photo arrives as a media id, not as a file. The bridge:

1. Reads `image.id`, the optional caption, and `image.mime_type`.
2. Downloads the bytes from Graph with the WhatsApp access token. The download limit is 5 MB.
3. Uploads those bytes to the agent. The agent endpoint does not accept a WhatsApp media id or a public URL.
4. Sends the agent's text, then one WhatsApp image per product card.

The upload is `POST /reference_image` as `multipart/form-data`. Do not force `Content-Type: application/json`.

| Field | Value |
|---|---|
| `file` | Image bytes. Filename `photo.jpg`, `photo.png`, or `photo.webp` |
| `note` | The WhatsApp caption, or `""`. This is the only shopper text on that turn |

Accepted types are JPEG, PNG, and WebP. The caption is sent as-is. The language instruction used for typed messages is not appended to a caption.

Do not also call `/invoke_agent` for the same photo. A photo exists only for the `/reference_image` request that uploaded it. The next customer message, such as "the red one" or "add the first one", is a normal `/invoke_agent` on the same `channel_id`.

What the agent must do with the file, so the WhatsApp reply is useful:

1. Describe the photo.
2. Search the store.
3. Compare the photo with catalog images.
4. Return the shopper-facing text in `command_response.response`.
5. Return matching cards in `catalog_products`. Image search returns at most 5.

`image_description` may also be in the JSON, for example `white running shoe`. The bridge does not send that field separately. The shopper sees `command_response.response`.

The photo call can take 30 to 60 seconds. The agent route timeout is 120 seconds. The bridge waits up to 150 seconds for the upload.

| What went wrong | Customer sees |
|---|---|
| No media id, or Graph download failed | `I couldn't download that photo. Please send it again.` |
| Photo over 5 MB | `Photo too large (max 5 MB).` |
| Not JPEG, PNG, or WebP, or agent `400` | `Please send a JPEG, PNG, or WebP photo.` |
| Agent `502`, photo unreadable | `I couldn't read that photo, try another.` |
| Agent `504`, photo turn timed out | `That took too long, please try again.` |
| Agent call failed for another reason | `Sorry, I had trouble with that. Please try again in a moment.` |

The dashboard stores a `[photo]` line and the caption. It does not store the image file.

### Product images sent back

`catalog_products` can come back from a text turn, a photo turn, or a voice turn. Each card needs `image_url`. Cards with an empty image URL are skipped. The bridge sends at most 12 images.

Order on WhatsApp:

1. The reply text.
2. One image message per card. The image is the public `image_url`. The caption is the title, then the price, and the vendor when it is present.

If one image send fails, that product is sent as a text link instead. Product images are not scraped out of the reply text. If `guardrail.action` is `blocked`, the text is sent and no product images are sent.

A text search can return more cards than a photo search. The bridge still caps the images at 12.

---

## Voice notes and Sarvam

Voice is handled entirely by the bridge. The agent receives text. It does not receive audio, and it does not call Sarvam.

Sarvam is optional. If `SARVAM_API_KEY` is empty, a voice note gets:

```text
Please send a text message or a photo. Voice notes and other files aren't supported on this number yet.
```

Text and photos still work. The Shopify bridge mounts the existing secret `sarvam-api-key`. A new product can reuse that secret.

Auth on every Sarvam call is the header `api-subscription-key`. It is not a bearer token. Base URL is `https://api.sarvam.ai`, with no `/v1` prefix.

### What happens to a voice note

1. Download the audio from Graph. The limit is 16 MB. WhatsApp voice notes are usually OGG/Opus.
2. Speech to text with Saaras. `POST /speech-to-text`, multipart `file`, `model=saaras:v3`, `mode=transcribe`. Do not send a language field. Sarvam returns the transcript and a detected `language_code` such as `hi-IN`. The `;codecs=` suffix is stripped from the MIME type, because Sarvam rejects it.
3. If the detected language is one Bulbul can speak, translate the transcript to English with Mayura (`mayura:v1`) unless it is already `en-IN`. That English text is what the agent will receive.
4. If `VOICE_CONFIRM` is on, which is the default, the customer gets buttons and the agent is not called yet:

```text
Did you mean: <English text, or the transcript if translation was skipped>?
[Yes] [No]
```

5. **No** replies `Okay, I won't send that. Please record the voice note again.` The agent never sees it.
6. **Yes** sends the prepared text to `/invoke_agent` on the same phone session.
7. The agent replies in English. The bridge translates that reply back into the customer's language, speaks it with Bulbul (`bulbul:v3`, speaker from `SARVAM_SPEAKER`, default `shubh`), converts the MP3 to OGG/Opus with ffmpeg, uploads it, and sends it as a WhatsApp voice note.
8. Product images from `catalog_products` are sent after the voice note.

`VOICE_CONFIRM=0` skips the Yes/No buttons and sends the transcript straight through.

The Yes/No prompt is held in memory for 15 minutes, and only on the instance that received the voice note. A newer voice note from the same phone replaces the older one. A Yes or No from a different phone, or after the prompt expired, gets `That request expired. Please send the voice note again.`

### When the reply stays text

The customer gets a text reply, in the same way as a typed message, when any of these is true:

- The detected language is missing.
- The language is one Saaras can hear but Bulbul cannot speak. Speakable codes are `bn-IN`, `en-IN`, `gu-IN`, `hi-IN`, `kn-IN`, `ml-IN`, `mr-IN`, `od-IN`, `pa-IN`, `ta-IN`, `te-IN`. Assamese `as-IN` is the usual example that falls back to text.
- Translation to English failed. The original transcript is sent to the agent, with the language instruction on.
- Speech synthesis or the audio upload failed after the agent had already answered. The customer then gets the translated text, or the English reply if translation failed. The agent is not called a second time.

If the agent call itself fails, the customer gets the usual apology text.

### Other voice failures

| What went wrong | Customer sees |
|---|---|
| No media id, or download failed | `I couldn't download that voice note. Please send it again.` |
| Voice note over 16 MB | `That voice note is too large. Please send a shorter one.` |
| Transcription failed, or the transcript is empty | `I couldn't hear that. Please try again.` |

Before speech, markdown, URLs, and emoji are removed so Bulbul does not read them aloud. Long text is split under 2400 characters for speech and under 900 characters for translation.

The dashboard stores the transcript, the detected language, and the English query. It does not store the audio file. ffmpeg must be in the container. The Dockerfile installs it.

---

## One bridge per product

A Meta app has **one** WhatsApp webhook callback. Every number on that app delivers to that URL. This bridge sends replies from **one** `WHATSAPP_PHONE_NUMBER_ID`.

If a second test number is added to the Shopify Meta app, its messages land on the Shopify bridge and the Shopify number sends the replies. That mixes two products.

For the next product, create all of these as new:

| Thing | Why it cannot be shared |
|---|---|
| Meta app, or at least a webhook that is not the Shopify callback | One callback URL per app |
| WhatsApp test number and its Phone number ID | Outbound sends use this id |
| Access token for that number | A token is checked against this phone number id |
| Verify token and app secret | Signature and the Meta handshake |
| Cloud Run service name | So a deploy cannot replace `shopify-whatsapp-bridge` |
| Secret Manager names | So a token update cannot rotate the Shopify token |
| `AGENT_API_URL` | Points at that product's agent |
| `FIRESTORE_COLLECTION` | Keeps the dashboard chats out of `conversations` |

Firestore itself can stay the database already in `keycaco` / `asia-south1`. Use a different collection name, for example `conversations_acme`.

---

## Connect a new test number

### 1. Meta

In the [Meta developer console](https://developers.facebook.com), for **this product's app** (not the Shopify app):

1. Add the WhatsApp product.
2. In WhatsApp → API Setup, use the test number, or add the new test number.
3. Copy the **Phone number ID**. This is not the phone number customers dial. It is the numeric id in API Setup.
4. Copy the **temporary access token** only to prove the path. Replace it with a long-lived System User token before anyone relies on it. Temporary tokens die in about 24 hours, and the webhook will still accept messages while replies silently fail.
5. Add every human tester under "To". A Cloud API test number does not deliver to numbers that are not on that list.
6. Choose a long random **verify token**. You will paste the same string into Secret Manager.
7. Copy the app secret from App settings → Basic. That is `META_APP_SECRET`.

Leave the webhook callback empty until the Cloud Run URL exists.

### 2. Secrets

Create secrets in project `keycaco`. Replace `acme` with the product name. Do not reuse `shopify-wa-bridge-*`.

```bash
PROJECT=keycaco
PREFIX=acme-wa-bridge

printf '%s' 'PHONE_NUMBER_ID' | gcloud secrets create ${PREFIX}-phone-number-id --project "$PROJECT" --data-file=-
printf '%s' 'ACCESS_TOKEN'    | gcloud secrets create ${PREFIX}-access-token    --project "$PROJECT" --data-file=-
printf '%s' 'VERIFY_TOKEN'    | gcloud secrets create ${PREFIX}-verify-token    --project "$PROJECT" --data-file=-
printf '%s' 'APP_SECRET'      | gcloud secrets create ${PREFIX}-app-secret      --project "$PROJECT" --data-file=-
printf '%s' 'DASHBOARD_PASSWORD' | gcloud secrets create ${PREFIX}-dashboard-password --project "$PROJECT" --data-file=-
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create ${PREFIX}-dashboard-session-secret --project "$PROJECT" --data-file=-
```

The Cloud Run runtime service account is `{project-number}-compute@developer.gserviceaccount.com`. It already has `roles/secretmanager.secretAccessor` and `roles/datastore.user` on `keycaco`. A brand-new project needs those two roles, plus a Firestore Native database in the same region as the service.

`SARVAM_API_KEY` is optional. Without it, text and photos work, and voice notes get a short "not supported" reply. The Shopify bridge uses the existing secret `sarvam-api-key`. A new product can reuse that secret or omit voice.

### 3. Deploy the bridge

From a copy of this repo, with the new names:

```bash
export SERVICE_NAME=acme-whatsapp-bridge
export AGENT_API_URL=https://YOUR-AGENT-xxxxx.REGION.run.app
export GCP_PROJECT=keycaco
export GCP_REGION=asia-south1

# Edit deploy.sh --set-secrets so every shopify-wa-bridge-* name
# is the acme-wa-bridge-* secret created above.
# Set FIRESTORE_COLLECTION=conversations_acme in --set-env-vars.

./deploy.sh
```

`deploy.sh` builds from the Dockerfile and deploys the service named by `SERVICE_NAME`. Defaults are the Shopify service and the Shopify agent. Export the two variables above or the Shopify deployment gets replaced.

Cloud Run settings that matter:

| Setting | Value | Why |
|---|---|---|
| `--allow-unauthenticated` | on | Meta does not send a Google identity |
| `--timeout` | `300` | Agent turns are often longer than the 60s default. The bridge waits for the turn inside the webhook request |
| `--memory` | `512Mi` | Voice notes are transcoded with ffmpeg |
| `AGENT_TIMEOUT_SECONDS` | `90` | Passed through to `/invoke_agent` |
| min instances | `0` | Fine for a test number. The first message after idle pays a cold start |

Copy the printed service URL.

### 4. Point Meta at the bridge

Callback URL:

```text
https://<service-url>/webhooks/whatsapp
```

Verify token: the same string stored as the verify-token secret.

Subscribe the field **`messages`**. Statuses and other fields are ignored.

Or, with that product's credentials in a local `.env` that is not committed:

```bash
python scripts/configure_meta_webhook.py \
  https://<service-url>/webhooks/whatsapp \
  <WABA_ID>
```

The script reads `.env`, sets the app webhook, and subscribes the WhatsApp Business Account. It prints ids and statuses, not tokens.

Meta's verify handshake is `GET /webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...`. The bridge returns the challenge as plain text only when the verify token matches.

### 5. Prove it

```bash
curl -sS https://<service-url>/health
# {"status":"ok"}
```

From a phone that is on the test-number allowlist, send `hi` to the test number.

- The reply should be the new agent's reply, not the Shopify agent's.
- Send a product photo. The reply should describe matches and, when the agent returns `catalog_products`, follow with product images.
- Send a voice note. With Sarvam configured, the customer should see `Did you mean: ...?` with Yes and No, then hear or read the agent's answer.
- Open `https://<service-url>/dashboard`, sign in, and the chat should be there with an IST time. The photo shows as `[photo]` plus the caption. The voice note shows the transcript.
- Cloud Run logs should show `bridge ready` with `agent=` equal to the new agent URL, and `voice=on` when `SARVAM_API_KEY` is set.

If verify fails in the Meta console, the verify token in Secret Manager does not match the console, or the service did not start because a required secret is missing. Required env vars are `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_VERIFY_TOKEN`, and `META_APP_SECRET`.

### 6. Replace the temporary token

When the 24-hour token is about to die, open `https://<service-url>/updatesecret`, paste the new token, and wait. The page checks the token against this phone number id, stores a new Secret Manager version, and rolls only this Cloud Run service onto that version. A token for a different number is rejected and nothing changes.

The page is public. Treat the URL as sensitive.

---

## Environment reference

| Variable | Required | Shopify default | New product |
|---|---|---|---|
| `WHATSAPP_PHONE_NUMBER_ID` | yes | secret `shopify-wa-bridge-phone-number-id` | that product's Phone number ID |
| `WHATSAPP_ACCESS_TOKEN` | yes | secret `shopify-wa-bridge-access-token` | token for that number |
| `WHATSAPP_VERIFY_TOKEN` | yes | secret `shopify-wa-bridge-verify-token` | new random string |
| `META_APP_SECRET` | yes | secret `shopify-wa-bridge-app-secret` | that Meta app's secret |
| `AGENT_API_URL` | yes | Shopify agent URL | the new agent's Cloud Run URL, no trailing path |
| `AGENT_TIMEOUT_SECONDS` | no | `90` | keep 90 unless the agent is slower |
| `WHATSAPP_GRAPH_API_VERSION` | no | `v25.0` | keep `v25.0` until a newer version is tested |
| `SARVAM_API_KEY` | no | secret `sarvam-api-key` | omit to disable voice |
| `SARVAM_SPEAKER` | no | `shubh` | Sarvam voice name |
| `VOICE_CONFIRM` | no | `1` | `0` sends a transcript straight to the agent |
| `DASHBOARD_PASSWORD` | no | secret | required or `/dashboard` stays closed with `503` |
| `DASHBOARD_SESSION_SECRET` | no | secret | random 32-byte hex |
| `CONVERSATION_LOGGING` | no | `1` | `0` turns the log off |
| `FIRESTORE_COLLECTION` | no | `conversations` | a new name per product |
| `GCP_PROJECT` | no | `keycaco` | project that holds the secrets and the service |
| `GCP_REGION` | no | `asia-south1` | region of this Cloud Run service |
| `SERVICE_NAME` | no | `shopify-whatsapp-bridge` | new service name |
| `WHATSAPP_TOKEN_SECRET` | no | `shopify-wa-bridge-access-token` | the new access-token secret name, so `/updatesecret` writes to the right secret |

`OPENAI_API_KEY`, `SHOPIFY_ACCESS_TOKEN`, and `SHOPIFY_STORE_DOMAIN` feed the Shopify analytics page only. A different product can leave them unset.

Local runs copy [.env.example](.env.example) to `.env`. Cloud Run does not read `.env`. Existing process environment wins over defaults in `app/config.py`.

---

## Routes on the bridge

| Route | Who calls it |
|---|---|
| `GET /health` | Cloud Run, humans |
| `GET /webhooks/whatsapp` | Meta, during webhook setup |
| `POST /webhooks/whatsapp` | Meta, for every inbound message |
| `GET /dashboard` | Operator, after password login. Chats, IST times, search by phone |
| `GET /dashboard/analytics` | Operator. Shopify sales charts. Skip for another product |
| `GET /updatesecret` | Operator, to rotate the WhatsApp token |

Customer phone numbers are stored in full. The dashboard password is the only lock on that page.

Times are stored in UTC and shown in IST (Asia/Kolkata, UTC+5:30), for example `12 Dec 2026, 11:46 AM IST`. Messages from before a deploy are not backfilled.

---

## Message map

| Customer sends | Bridge does | Agent sees |
|---|---|---|
| Text | `/invoke_agent` | The text, plus the language instruction |
| Photo, optional caption | download from Graph, `/reference_image` | Image bytes and the caption only. The agent does the image understanding |
| Voice note | Sarvam transcript and translation, then Yes/No | Nothing until Yes |
| Yes on that prompt | `/invoke_agent`, then a spoken reply when the language can be spoken | English query, without the language instruction |
| No on that prompt | ask the customer to record again | nothing |
| Document or other type | notice back to the customer | nothing |

Any of those agent replies can include product images when `catalog_products` is non-empty. A spoken voice reply is followed by those same product images.

---

## Limits that are easy to miss

- Free-form replies work inside Meta's 24-hour customer-care window. This bridge does not send template messages. Outside that window, Graph rejects the reply.
- Text is split to stay under WhatsApp's 4096-character limit.
- Photos over 5 MB, or not JPEG/PNG/WebP, never reach the agent. The customer gets a short error.
- Voice notes over 16 MB are rejected.
- Sessions and the message-id dedupe live in the instance's memory. With `max-instances` above 1, a retry can land on another instance and run twice, and a Yes tap can miss the voice note that was stored on the first instance. For a test number, `--max-instances 1` avoids that. The Shopify service allows 3.
- A cold start plus a slow agent can make Meta time out and retry. The dedupe covers that only on the same instance.
- Dashboard history starts at the deploy that turned logging on.

---

## Checklist for the next product

1. New Meta app and a new test number. Testers added to the allowlist.
2. Phone number ID, access token, app secret, and a new verify token stored under new secret names.
3. Product agent deployed and answering `POST /initialize`, `POST /invoke_agent`, and `POST /reference_image`. Photo replies return `catalog_products` with public `image_url` values.
4. `SERVICE_NAME` and `AGENT_API_URL` exported, `deploy.sh` secret names edited, `FIRESTORE_COLLECTION` changed. Mount `SARVAM_API_KEY` if the test number should accept voice notes.
5. `./deploy.sh` against the new service name. Confirm the printed URL is not the Shopify URL.
6. Meta webhook set to `{new-url}/webhooks/whatsapp`, field `messages`, matching verify token.
7. `curl {new-url}/health`, then a WhatsApp `hi` from an allowlisted phone.
8. Send a photo and confirm the agent understood it. Send a voice note and confirm the Yes/No prompt, if Sarvam is configured.
9. Dashboard login shows that chat in IST, including the photo caption and the voice transcript.
10. Temporary token replaced from `/updatesecret` before it expires.
