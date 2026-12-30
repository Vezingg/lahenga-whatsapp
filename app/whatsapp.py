"""WhatsApp Cloud API (Graph) client: signatures, media, and sends.

Everything here is about moving bytes and messages in and out of Meta. No
agent logic, no Sarvam, no OpenAI calls live in this file.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from app import config
from app.store import get_conversation_log

log = logging.getLogger("bridge.whatsapp")

MAX_TEXT_CHARS = config.MAX_WHATSAPP_TEXT_CHARS

# Limits for interactive media carousel messages.
CAROUSEL_MIN_CARDS = 2
CAROUSEL_MAX_CARDS = 10
CAROUSEL_BODY_CHARS = 1024
CAROUSEL_CARD_BODY_CHARS = 160
CAROUSEL_CARD_BODY_LINES = 3


def graph_message_id(payload: dict[str, Any] | None) -> str:
    if not isinstance(payload, dict):
        return ""
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], dict):
        return str(messages[0].get("id") or "")
    return ""


def verify_signature(app_secret: str, payload: bytes, header_value: str | None) -> bool:
    """Check X-Hub-Signature-256 the way Meta computes it: HMAC-SHA256 of the
    raw request body with the app secret, hex-encoded, prefixed sha256=.
    """
    if not header_value or not header_value.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    provided = header_value.split("=", 1)[1]
    return hmac.compare_digest(expected, provided)


def digits_only(raw_from: str) -> str:
    return "".join(ch for ch in raw_from if ch.isdigit())


def split_text(text: str, limit: int = MAX_TEXT_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def carousel_card_body(text: str) -> str:
    """Fit a caption into a carousel card: 160 characters, at most 2 line breaks."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) > CAROUSEL_CARD_BODY_LINES:
        keep = CAROUSEL_CARD_BODY_LINES - 1
        lines = lines[:keep] + [" ".join(lines[keep:])]
    body = "\n".join(lines)
    if len(body) <= CAROUSEL_CARD_BODY_CHARS:
        return body
    # Shorten the title first so the price and vendor stay visible.
    overflow = len(body) - CAROUSEL_CARD_BODY_CHARS
    if len(lines) > 1 and len(lines[0]) - overflow > 10:
        lines[0] = lines[0][: len(lines[0]) - overflow - 1].rstrip() + "…"
        return "\n".join(lines)
    return body[: CAROUSEL_CARD_BODY_CHARS - 1].rstrip() + "…"


@dataclass
class CarouselCard:
    image_url: str
    body_text: str
    button_id: str
    product_name: str = ""
    handle: str = ""
    product_id: str = ""
    variant_id: str = ""
    colour: str = ""


@dataclass
class DownloadedMedia:
    content: bytes
    mime_type: str


class WhatsAppClient:
    def __init__(self) -> None:
        self._client = httpx.AsyncClient(
            base_url=config.GRAPH_BASE_URL,
            timeout=httpx.Timeout(60, connect=10),
            headers={"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"},
        )
        self._phone_path = f"/{config.WHATSAPP_PHONE_NUMBER_ID}"

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- inbound: read receipt + typing -------------------------------------

    async def mark_read_and_typing(self, message_id: str) -> None:
        try:
            await self._client.post(
                f"{self._phone_path}/messages",
                json={
                    "messaging_product": "whatsapp",
                    "status": "read",
                    "message_id": message_id,
                    "typing_indicator": {"type": "text"},
                },
            )
        except Exception:
            log.warning("mark_read_and_typing failed for message_id=%s", message_id, exc_info=True)

    # -- inbound media --------------------------------------------------------

    async def download_media(self, media_id: str, max_bytes: int) -> DownloadedMedia:
        meta_resp = await self._client.get(f"/{media_id}")
        meta_resp.raise_for_status()
        meta = meta_resp.json()
        url = meta.get("url")
        mime_type = (meta.get("mime_type") or "").split(";")[0].strip()
        file_size = meta.get("file_size")
        if file_size and int(file_size) > max_bytes:
            raise ValueError("media_too_large")
        if not url:
            raise ValueError("media_url_missing")

        content_resp = await self._client.get(url)
        content_resp.raise_for_status()
        content = content_resp.content
        if len(content) > max_bytes:
            raise ValueError("media_too_large")
        return DownloadedMedia(content=content, mime_type=mime_type or "application/octet-stream")

    # -- outbound media upload (for bridge-generated voice replies) ----------

    async def upload_media(self, content: bytes, mime_type: str, filename: str) -> str:
        files = {"file": (filename, content, mime_type)}
        data = {"messaging_product": "whatsapp"}
        resp = await self._client.post(f"{self._phone_path}/media", data=data, files=files)
        resp.raise_for_status()
        media_id = resp.json().get("id")
        if not media_id:
            raise ValueError("upload_media: no id returned")
        return media_id

    # -- outbound sends -------------------------------------------------------

    async def _send(self, payload: dict[str, Any]) -> dict[str, Any]:
        base = {"messaging_product": "whatsapp", "recipient_type": "individual"}
        base.update(payload)
        resp = await self._client.post(f"{self._phone_path}/messages", json=base)
        if resp.status_code >= 400:
            log.warning("graph send failed status=%s body=%s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        return resp.json()

    async def _log_out(
        self,
        to: str,
        kind: str,
        text: str = "",
        *,
        media_bytes: bytes | None = None,
        mime_type: str = "",
        image_url: str = "",
        wa_message_id: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        await get_conversation_log().log_event(
            digits_only(to) or to,
            "out",
            kind,
            text,
            media_bytes=media_bytes,
            mime_type=mime_type,
            image_url=image_url,
            wa_message_id=wa_message_id,
            extra=extra,
        )

    async def send_text(self, to: str, text: str) -> None:
        for chunk in split_text(text):
            if not chunk.strip():
                continue
            await self._send({
                "to": to,
                "type": "text",
                "text": {"body": chunk, "preview_url": False},
            })
            await self._log_out(to, "text", chunk)

    async def send_image_link(self, to: str, image_url: str, caption: str = "") -> None:
        await self._send({
            "to": to,
            "type": "image",
            "image": {"link": image_url, "caption": caption[:1024]},
        })
        await self._log_out(to, "image", caption, image_url=image_url)

    async def send_image_by_id(
        self,
        to: str,
        media_id: str,
        caption: str = "",
        media_bytes: bytes | None = None,
        mime_type: str = "",
    ) -> None:
        image: dict[str, Any] = {"id": media_id}
        if caption:
            image["caption"] = caption[:1024]
        await self._send({
            "to": to,
            "type": "image",
            "image": image,
        })
        await self._log_out(
            to,
            "image",
            caption,
            media_bytes=media_bytes,
            mime_type=mime_type,
        )

    async def send_audio_by_id(
        self,
        to: str,
        media_id: str,
        media_bytes: bytes | None = None,
        mime_type: str = "audio/ogg",
    ) -> None:
        await self._send({
            "to": to,
            "type": "audio",
            "audio": {"id": media_id},
        })
        await self._log_out(to, "audio", "[voice note]", media_bytes=media_bytes, mime_type=mime_type)

    async def send_yes_no_buttons(self, to: str, body_text: str) -> None:
        await self._send({
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body_text[:1024]},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": "voice_confirm_yes", "title": "Yes"}},
                        {"type": "reply", "reply": {"id": "voice_confirm_no", "title": "No"}},
                    ]
                },
            },
        })
        await self._log_out(to, "interactive", body_text, extra={"buttons": ["Yes", "No"]})

    async def send_photo_choice_buttons(self, to: str, body_text: str) -> None:
        await self._send({
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body_text[:1024]},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": "photo_search", "title": "Search pieces"}},
                        {"type": "reply", "reply": {"id": "photo_tryon", "title": "Use for try-on"}},
                    ]
                },
            },
        })
        await self._log_out(
            to,
            "interactive",
            body_text,
            extra={"buttons": ["Search pieces", "Use for try-on"]},
        )

    async def send_product_tryon_card(
        self,
        to: str,
        body_text: str,
        button_id: str,
        image_url: str = "",
        product_name: str = "",
        handle: str = "",
        product_id: str = "",
        variant_id: str = "",
        colour: str = "",
    ) -> str:
        interactive: dict[str, Any] = {
            "type": "button",
            "body": {"text": (body_text or "Try this piece on")[:1024]},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": button_id[:256], "title": "Try on"}},
                ]
            },
        }
        if image_url:
            interactive["header"] = {"type": "image", "image": {"link": image_url}}
        result = await self._send({
            "to": to,
            "type": "interactive",
            "interactive": interactive,
        })
        wa_message_id = graph_message_id(result)
        extra = {"buttons": ["Try on"], "button_id": button_id}
        if product_name:
            extra["product_name"] = product_name
        if handle:
            extra["handle"] = handle
        if product_id:
            extra["product_id"] = product_id
        if variant_id:
            extra["variant_id"] = variant_id
        if colour:
            extra["colour"] = colour
        await self._log_out(
            to,
            "interactive",
            body_text,
            image_url=image_url,
            wa_message_id=wa_message_id,
            extra=extra,
        )
        return wa_message_id

    async def send_product_carousel(
        self,
        to: str,
        body_text: str,
        cards: list[CarouselCard],
    ) -> str:
        if not CAROUSEL_MIN_CARDS <= len(cards) <= CAROUSEL_MAX_CARDS:
            raise ValueError("carousel needs 2 to 10 cards")
        body = body_text[:CAROUSEL_BODY_CHARS]
        payload_cards: list[dict[str, Any]] = []
        logged_cards: list[dict[str, str]] = []
        for index, card in enumerate(cards):
            caption = carousel_card_body(card.body_text) or "Try this piece on"
            button_id = card.button_id[:256]
            payload_cards.append({
                "card_index": index,
                # Meta's quick-reply carousel example uses this card type.
                "type": "cta_url",
                "header": {"type": "image", "image": {"link": card.image_url}},
                "body": {"text": caption},
                "action": {
                    "buttons": [
                        {
                            "type": "quick_reply",
                            "quick_reply": {"id": button_id, "title": "Try on"},
                        }
                    ]
                },
            })
            logged = {
                "image_url": card.image_url,
                "text": caption,
                "button_id": button_id,
                "button": "Try on",
            }
            for key in ("product_name", "handle", "product_id", "variant_id", "colour"):
                value = getattr(card, key)
                if value:
                    logged[key] = value
            logged_cards.append(logged)

        result = await self._send({
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "carousel",
                "body": {"text": body},
                "action": {"cards": payload_cards},
            },
        })
        wa_message_id = graph_message_id(result)
        await self._log_out(
            to,
            "interactive",
            body,
            wa_message_id=wa_message_id,
            extra={"carousel": logged_cards},
        )
        return wa_message_id

    async def send_tryon_button(
        self,
        to: str,
        body_text: str,
        button_id: str,
        product_name: str = "",
        handle: str = "",
        product_id: str = "",
        variant_id: str = "",
        colour: str = "",
    ) -> str:
        return await self.send_product_tryon_card(
            to,
            body_text,
            button_id,
            product_name=product_name,
            handle=handle,
            product_id=product_id,
            variant_id=variant_id,
            colour=colour,
        )


_client: WhatsAppClient | None = None


def get_whatsapp_client() -> WhatsAppClient:
    global _client
    if _client is None:
        _client = WhatsAppClient()
    return _client
