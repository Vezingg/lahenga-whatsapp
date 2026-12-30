"""FastAPI app for the AB Lehenga House WhatsApp bridge.

Routes:
    GET  /health                    liveness
    GET  /dashboard                 operator chat history, password login
    GET  /webhooks/whatsapp         Meta verify handshake
    POST /webhooks/whatsapp         inbound WhatsApp messages
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from app import config, handlers
from app.agent import get_agent_client
from app.dashboard import router as dashboard_router
from app.store import get_conversation_log
from app.whatsapp import digits_only, get_whatsapp_client, verify_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bridge.main")

app = FastAPI(title="AB Lehenga House WhatsApp bridge")
app.include_router(dashboard_router)

# Message-id dedupe: Meta can redeliver the same webhook. Bounded so memory
# does not grow forever on a long-running instance.
_seen_message_ids: "collections.OrderedDict[str, float]" = collections.OrderedDict()
_SEEN_LIMIT = 5000

# One asyncio.Lock per phone number, so two messages from the same customer
# are never run through the agent at the same time.
_phone_locks: dict[str, asyncio.Lock] = {}


def _lock_for(phone_digits: str) -> asyncio.Lock:
    lock = _phone_locks.get(phone_digits)
    if lock is None:
        lock = asyncio.Lock()
        _phone_locks[phone_digits] = lock
    return lock


def _already_seen(message_id: str) -> bool:
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids[message_id] = time.time()
    if len(_seen_message_ids) > _SEEN_LIMIT:
        _seen_message_ids.popitem(last=False)
    return False


@app.on_event("startup")
async def on_startup() -> None:
    log.info(config.startup_summary())


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await get_whatsapp_client().aclose()
    await get_agent_client().aclose()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/webhooks/whatsapp")
async def verify_webhook(request: Request) -> Response:
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == config.WHATSAPP_VERIFY_TOKEN and challenge is not None:
        return PlainTextResponse(challenge)
    return PlainTextResponse("verification failed", status_code=403)


async def _process_message(message: dict, contacts: list[dict]) -> None:
    """Handle one message object from the webhook payload."""
    message_id = message.get("id", "")
    raw_from = message.get("from", "")
    phone = digits_only(raw_from)
    if not phone:
        log.warning("message with no from field, skipping id=%s", message_id)
        return

    wa = get_whatsapp_client()
    lock = _lock_for(phone)

    if lock.locked():
        # A second message from the same phone while the first is still
        # running. Mirrors the doc: the agent would 409 on an overlapping
        # turn, so the bridge serializes instead of racing it.
        log.info("phone=%s already has a turn in flight, waiting briefly", phone)

    async with lock:
        try:
            if message_id:
                await wa.mark_read_and_typing(message_id)
        except Exception:
            log.warning("mark_read_and_typing failed", exc_info=True)

        msg_type = message.get("type")
        log.info("inbound message type=%s id=%s phone=%s", msg_type, message_id, phone)
        convo = get_conversation_log()
        try:
            if msg_type == "text":
                body = message.get("text", {}).get("body", "")
                await convo.log_event(phone, "in", "text", body, wa_message_id=message_id)
                await handlers.handle_text(raw_from, phone, body)

            elif msg_type == "image":
                image = message.get("image", {})
                media_id = image.get("id")
                caption = image.get("caption", "") or ""
                if not media_id:
                    await wa.send_text(raw_from, "I couldn't download that photo. Please send it again.")
                else:
                    await handlers.handle_image(raw_from, phone, media_id, caption)

            elif msg_type == "document":
                # A JPEG/PNG/WebP sent from the file picker arrives as a
                # document, not as type=image. Treat those as photos.
                document = message.get("document", {})
                media_id = document.get("id")
                mime_type = config.normalize_image_mime(document.get("mime_type") or "")
                filename = (document.get("filename") or "").lower()
                caption = document.get("caption", "") or ""
                looks_like_image = mime_type in {"image/jpeg", "image/png", "image/webp"} or filename.endswith(
                    (".jpg", ".jpeg", ".png", ".webp")
                )
                if looks_like_image and media_id:
                    await handlers.handle_image(raw_from, phone, media_id, caption)
                else:
                    await convo.log_event(
                        phone,
                        "in",
                        "system",
                        f"[document] {document.get('filename') or ''}".strip(),
                        wa_message_id=message_id,
                    )
                    await handlers.handle_unsupported(raw_from, msg_type or "document")

            elif msg_type == "audio":
                audio = message.get("audio", {})
                media_id = audio.get("id")
                if not media_id:
                    await wa.send_text(raw_from, "I couldn't download that voice note. Please send it again.")
                else:
                    await handlers.handle_voice(raw_from, phone, media_id)

            elif msg_type == "interactive":
                interactive = message.get("interactive", {})
                button_reply = interactive.get("button_reply", {})
                button_id = button_reply.get("id") or ""
                button_title = button_reply.get("title") or button_id
                await convo.log_event(
                    phone,
                    "in",
                    "button",
                    button_title,
                    wa_message_id=message_id,
                    extra={"button_id": button_id},
                )
                # Voice Yes/No confirmation is commented out for now.
                # Uncomment these branches together with the prompt in handle_voice.
                # if button_id == "voice_confirm_yes":
                #     await handlers.handle_voice_confirm(raw_from, phone, True)
                # elif button_id == "voice_confirm_no":
                #     await handlers.handle_voice_confirm(raw_from, phone, False)
                if button_id == "photo_search":
                    await handlers.handle_photo_search(raw_from, phone)
                elif button_id == "photo_tryon":
                    await handlers.handle_photo_tryon(raw_from, phone)
                elif button_id.startswith("tryon:"):
                    context_wa_id = str((message.get("context") or {}).get("id") or "")
                    await handlers.handle_tryon_button(raw_from, phone, button_id, context_wa_id)
                else:
                    log.info("unhandled interactive reply id=%s", button_id)

            elif msg_type == "button" and str(
                (message.get("button") or {}).get("payload") or ""
            ).startswith("tryon:"):
                button = message.get("button") or {}
                button_id = str(button.get("payload"))
                await convo.log_event(
                    phone,
                    "in",
                    "button",
                    button.get("text") or button_id,
                    wa_message_id=message_id,
                    extra={"button_id": button_id},
                )
                context_wa_id = str((message.get("context") or {}).get("id") or "")
                await handlers.handle_tryon_button(raw_from, phone, button_id, context_wa_id)

            else:
                await convo.log_event(
                    phone,
                    "in",
                    "system",
                    f"[unsupported:{msg_type or 'unknown'}]",
                    wa_message_id=message_id,
                )
                await handlers.handle_unsupported(raw_from, msg_type or "unknown")

        except Exception:
            log.exception("unhandled error processing message id=%s phone=%s", message_id, phone)
            try:
                await wa.send_text(raw_from, handlers.GENERIC_FAILURE_TEXT)
            except Exception:
                log.warning("failed to send generic failure text", exc_info=True)


async def _process_entry(body: dict) -> None:
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            contacts = value.get("contacts", [])
            for message in value.get("messages", []):
                message_id = message.get("id", "")
                if message_id and _already_seen(message_id):
                    log.info("skipping already-handled message id=%s", message_id)
                    continue
                try:
                    await _process_message(message, contacts)
                except Exception:
                    log.exception("failed to process message id=%s", message_id)


@app.post("/webhooks/whatsapp")
async def inbound_webhook(request: Request) -> Response:
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")

    if not verify_signature(config.META_APP_SECRET, raw_body, signature):
        log.warning("rejecting webhook with invalid signature")
        return PlainTextResponse("invalid signature", status_code=403)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"status": "ignored"}, status_code=200)

    if config.WEBHOOK_INLINE:
        # Cloud Run can freeze the CPU after the HTTP response, so the turn
        # must finish before this handler returns.
        await _process_entry(body)
    else:
        # Local run behind a tunnel: ack immediately so Meta does not retry
        # a 90+ second agent turn, and process in the background.
        asyncio.create_task(_process_entry(body))

    return JSONResponse({"status": "ok"})
