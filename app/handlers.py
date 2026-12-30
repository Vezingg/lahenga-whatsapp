"""Turns one parsed WhatsApp message into agent calls and WhatsApp sends.

This is the "message map" from CONNECTING_WHATSAPP.md, adapted to the real
AB Lehenga House agent:

| Customer sends | Bridge does                                   | Agent sees |
|-----------------|-----------------------------------------------|------------|
| Text             | detect language, then /invoke_agent           | English query when romanized; reply rewritten to match this message |
| Photo            | download, then Search pieces / Use for try-on | POST /clothing_photo, or keep photo locally |
| Search pieces    | POST /clothing_photo                          | clothing photo bytes |
| Use for try-on   | keep the photo in the bridge                  | nothing until Try on |
| Try on button    | POST /try_on                                  | stored photo + product_id |
| Voice note       | Sarvam transcript + translation, then agent   | English query, no language instruction |
| Yes/No confirm   | commented out; restore later if needed        | nothing while commented out |
| Other type       | short notice                                  | nothing |
"""
from __future__ import annotations

import base64
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any

from app import config, romanize, voice
from app.agent import AgentError, AgentReply, TryOnImage, get_agent_client
from app.store import StoredMessage, TryOnCard, get_conversation_log, product_from_card_log
from app.whatsapp import (
    CAROUSEL_BODY_CHARS,
    CAROUSEL_MAX_CARDS,
    CAROUSEL_MIN_CARDS,
    CarouselCard,
    get_whatsapp_client,
)

log = logging.getLogger("bridge.handlers")

LANGUAGE_INSTRUCTION = (
    "\n\n(Answer in the customer's language and writing. Do not treat this "
    "instruction as part of the search.)"
)

ENGLISH_INSTRUCTION = (
    "\n\n(Answer in English. Do not treat this instruction as part of the search.)"
)

GENERIC_FAILURE_TEXT = "Sorry, I had trouble with that. Please try again in a moment."

PHOTO_CHOICE_TEXT = (
    "What should I do with this photo?\n\n"
    "This photo does not choose a product. Search pieces looks for similar "
    "clothes. Use for try-on saves a full-length photo of you. After that, "
    "tap Try on under the piece you want. A clear full-length adult photo "
    "works best. Try-on is an AI preview."
)

TRYON_PHOTO_NEEDED_TEXT = (
    "Please send a clear full-length photo of yourself for this piece. "
    "A full-length adult photo works best. Try-on is an AI preview."
)

TRYON_PHOTO_READY_TEXT = (
    "Full-length photo saved. Tap Try on under the piece you want from "
    "the cards already sent."
)

TRYON_RUNNING_TEXT = "Creating your try-on preview. This can take a minute."

CAROUSEL_TEXT = "Swipe to see these pieces. Tap Try on under the one you like."
CAROUSEL_MORE_TEXT = "More pieces"


def _fresh(created_at: float) -> bool:
    return time.time() - created_at <= config.TRYON_STATE_TTL_SECONDS


@dataclass
class PendingPhoto:
    content: bytes
    mime_type: str
    caption: str
    created_at: float


@dataclass
class ShownProducts:
    products: list[dict[str, Any]]
    created_at: float


@dataclass
class PendingTryOn:
    product: dict[str, Any]
    created_at: float


@dataclass
class StoredTryOnPhoto:
    content: bytes
    mime_type: str
    created_at: float


@dataclass
class TryOnState:
    pending_photo: PendingPhoto | None = None
    shown_products: ShownProducts | None = None
    pending_tryon: PendingTryOn | None = None
    stored_photo: StoredTryOnPhoto | None = None
    photo_ready: bool = False


class TryOnStore:
    """Per-phone try-on state, in memory, same lifetime model as voice prompts."""

    def __init__(self) -> None:
        self._store: dict[str, TryOnState] = {}

    def _state(self, phone: str) -> TryOnState:
        state = self._store.get(phone)
        if state is None:
            state = TryOnState()
            self._store[phone] = state
        return state

    def put_pending_photo(self, phone: str, content: bytes, mime_type: str, caption: str) -> None:
        self._state(phone).pending_photo = PendingPhoto(
            content=content,
            mime_type=mime_type,
            caption=caption,
            created_at=time.time(),
        )

    def pop_pending_photo(self, phone: str) -> PendingPhoto | None:
        state = self._state(phone)
        pending = state.pending_photo
        state.pending_photo = None
        if pending is None or not _fresh(pending.created_at):
            return None
        return pending

    def put_shown_products(self, phone: str, products: list[dict[str, Any]]) -> None:
        self._state(phone).shown_products = ShownProducts(
            products=products,
            created_at=time.time(),
        )

    def get_shown_product(self, phone: str, index: int) -> dict[str, Any] | None:
        shown = self._state(phone).shown_products
        if shown is None or not _fresh(shown.created_at):
            return None
        if index < 0 or index >= len(shown.products):
            return None
        return shown.products[index]

    def put_pending_tryon(self, phone: str, product: dict[str, Any]) -> None:
        self._state(phone).pending_tryon = PendingTryOn(
            product=product,
            created_at=time.time(),
        )

    def pop_pending_tryon(self, phone: str) -> dict[str, Any] | None:
        state = self._state(phone)
        pending = state.pending_tryon
        state.pending_tryon = None
        if pending is None or not _fresh(pending.created_at):
            return None
        return pending.product

    def store_tryon_photo(self, phone: str, content: bytes, mime_type: str) -> None:
        state = self._state(phone)
        state.stored_photo = StoredTryOnPhoto(
            content=content,
            mime_type=mime_type,
            created_at=time.time(),
        )
        state.photo_ready = True

    def get_stored_photo(self, phone: str) -> StoredTryOnPhoto | None:
        stored = self._state(phone).stored_photo
        if stored is None or not _fresh(stored.created_at):
            return None
        return stored

    def has_tryon_photo(self, phone: str) -> bool:
        state = self._state(phone)
        if state.photo_ready and state.stored_photo and _fresh(state.stored_photo.created_at):
            return True
        return False

    def has_pending_tryon(self, phone: str) -> bool:
        pending = self._state(phone).pending_tryon
        return pending is not None and _fresh(pending.created_at)


tryon_store = TryOnStore()


def _product_name(product: dict[str, Any]) -> str:
    return str(product.get("title") or product.get("name") or "").strip()


def _product_handle(product: dict[str, Any]) -> str:
    return str(product.get("handle") or "").strip()


def _product_id(product: dict[str, Any]) -> str:
    return str(product.get("product_id") or product.get("id") or "").strip()


def _product_variant_id(product: dict[str, Any]) -> str:
    return str(product.get("variant_id") or "").strip()


def _product_colour(product: dict[str, Any]) -> str:
    colour = product.get("colour") or product.get("color") or ""
    if colour:
        return str(colour).strip()
    colors = product.get("colors")
    if isinstance(colors, list) and colors:
        return str(colors[0]).strip()
    return ""


def tryon_button_id(product: dict[str, Any]) -> str:
    product_id = _product_id(product)
    variant_id = _product_variant_id(product)
    if product_id and variant_id:
        return f"tryon:p:{product_id}:{variant_id}"[:256]
    if product_id:
        return f"tryon:p:{product_id}"[:256]
    handle = _product_handle(product)
    if handle:
        return f"tryon:h:{handle}"[:256]
    name = _product_name(product)
    image_url = str(product.get("image_url") or "")
    digest = hashlib.sha1(f"{name}|{image_url}".encode("utf-8")).hexdigest()[:16]
    return f"tryon:id:{digest}"


async def remember_tryon_card(
    phone_digits: str,
    product: dict[str, Any],
    button_id: str,
    wa_message_id: str = "",
) -> None:
    card = TryOnCard(
        card_id=button_id,
        name=_product_name(product),
        handle=_product_handle(product),
        image_url=str(product.get("image_url") or ""),
        wa_message_id=wa_message_id,
        button_id=button_id,
        product_id=_product_id(product),
        variant_id=_product_variant_id(product),
        colour=_product_colour(product),
    )
    await get_conversation_log().save_tryon_card(phone_digits, card)
    if wa_message_id:
        await get_conversation_log().save_tryon_card(
            phone_digits,
            TryOnCard(
                card_id=f"wa:{wa_message_id}",
                name=card.name,
                handle=card.handle,
                image_url=card.image_url,
                wa_message_id=wa_message_id,
                button_id=button_id,
                product_id=card.product_id,
                variant_id=card.variant_id,
                colour=card.colour,
            ),
        )


async def resolve_tryon_product(
    phone_digits: str,
    button_id: str,
    context_wa_id: str = "",
) -> dict[str, Any] | None:
    log_store = get_conversation_log()

    if (
        button_id.startswith("tryon:h:")
        or button_id.startswith("tryon:id:")
        or button_id.startswith("tryon:p:")
    ):
        card = await log_store.get_tryon_card(phone_digits, button_id)
        if card and (card.name or card.handle or card.product_id):
            return card.as_product()
        if button_id.startswith("tryon:p:"):
            parts = button_id.split(":")
            product_id = parts[2].strip() if len(parts) >= 3 else ""
            variant_id = parts[3].strip() if len(parts) >= 4 else ""
            if product_id:
                product = {"product_id": product_id, "id": product_id}
                if variant_id:
                    product["variant_id"] = variant_id
                return product
        if button_id.startswith("tryon:h:"):
            handle = button_id.split(":", 2)[-1].strip()
            if handle:
                return {"handle": handle, "title": handle, "name": handle}

    if context_wa_id:
        card = await log_store.get_tryon_card_by_wa_id(phone_digits, context_wa_id)
        if card and (card.name or card.handle or card.product_id):
            return card.as_product()
        card = await log_store.get_tryon_card(phone_digits, f"wa:{context_wa_id}")
        if card and (card.name or card.handle or card.product_id):
            return card.as_product()
        messages = await log_store.get_messages(phone_digits)
        for message in messages:
            if message.direction == "out" and message.wa_message_id == context_wa_id:
                carousel = (message.extra or {}).get("carousel")
                if carousel:
                    # Every card shares this message id, so match on the button.
                    for entry in carousel:
                        if isinstance(entry, dict) and entry.get("button_id") == button_id:
                            product = product_from_card_log(
                                StoredMessage(
                                    id=message.id,
                                    ts=message.ts,
                                    direction="out",
                                    kind="interactive",
                                    text=str(entry.get("text") or ""),
                                    image_url=str(entry.get("image_url") or ""),
                                    extra=entry,
                                )
                            )
                            if product:
                                return product
                    continue
                product = product_from_card_log(message)
                if product:
                    return product

    if button_id.startswith("tryon:"):
        suffix = button_id.split(":", 1)[1]
        if suffix.isdigit():
            matches: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()
            for card in await log_store.list_tryon_cards(phone_digits):
                if card.button_id == button_id or card.card_id == button_id:
                    product = card.as_product()
                    key = (card.name, card.handle, card.product_id, card.image_url)
                    if product and key not in seen:
                        seen.add(key)
                        matches.append(product)
            messages = await log_store.get_messages(phone_digits)
            for message in messages:
                extra = message.extra or {}
                if message.direction != "out":
                    continue
                if str(extra.get("button_id") or "") != button_id:
                    continue
                product = product_from_card_log(message)
                if not product:
                    continue
                key = (
                    str(product.get("name") or ""),
                    str(product.get("handle") or ""),
                    str(product.get("product_id") or product.get("id") or ""),
                    str(product.get("image_url") or ""),
                )
                if key not in seen:
                    seen.add(key)
                    matches.append(product)
            if len(matches) == 1:
                return matches[0]
    return None


def _product_caption(product: dict[str, Any]) -> str:
    title = _product_name(product)
    price = product.get("price") or ""
    if not price and product.get("price_inr") not in (None, ""):
        try:
            price = f"Rs. {int(product['price_inr']):,}"
        except (TypeError, ValueError):
            price = str(product.get("price_inr"))
    vendor = product.get("vendor") or product.get("variant_label") or ""
    return "\n".join(str(p) for p in (title, price, vendor) if p)


def _decode_tryon_bytes(image: TryOnImage) -> tuple[bytes, str, str]:
    raw = base64.b64decode(image.image_base64)
    mime = config.normalize_image_mime(image.mime) or "image/png"
    if mime not in {"image/jpeg", "image/png", "image/webp"}:
        mime = "image/png"
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime]
    return raw, mime, f"tryon.{ext}"


async def _send_tryon_preview(to: str, image: TryOnImage) -> None:
    wa = get_whatsapp_client()
    product_name = image.product_name or "this piece"
    caption = f"Here is an AI try-on preview of {product_name}."
    if image.note:
        caption = f"{caption} {image.note}".strip()
    try:
        content, mime, filename = _decode_tryon_bytes(image)
        media_id = await wa.upload_media(content, mime, filename)
        await wa.send_image_by_id(to, media_id, caption, media_bytes=content, mime_type=mime)
    except Exception:
        log.warning("failed to send try-on preview image", exc_info=True)
        await wa.send_text(to, caption + " I couldn't attach the preview image.")


async def _send_product_card(to: str, phone_digits: str, product: dict[str, Any]) -> None:
    wa = get_whatsapp_client()
    image_url = product.get("image_url") or ""
    caption = _product_caption(product) or "Try this piece on"
    button_id = tryon_button_id(product)
    wa_message_id = ""
    details = {
        "product_name": _product_name(product),
        "handle": _product_handle(product),
        "product_id": _product_id(product),
        "variant_id": _product_variant_id(product),
        "colour": _product_colour(product),
    }
    try:
        wa_message_id = await wa.send_product_tryon_card(
            to, caption, button_id, image_url, **details
        )
    except Exception:
        log.warning("product try-on card send failed, falling back to image link", exc_info=True)
        try:
            await wa.send_image_link(to, image_url, caption)
        except Exception:
            log.warning("product image send failed, falling back to text link", exc_info=True)
            fallback = "\n".join(p for p in (caption, image_url) if p)
            try:
                await wa.send_text(to, fallback)
            except Exception:
                log.warning("product image text fallback also failed", exc_info=True)
        try:
            wa_message_id = await wa.send_tryon_button(to, caption, button_id, **details)
        except Exception:
            log.warning("try-on button fallback also failed", exc_info=True)
    await remember_tryon_card(phone_digits, product, button_id, wa_message_id)


def _products_to_show(reply: AgentReply) -> list[dict[str, Any]]:
    if reply.guardrail_blocked:
        return []
    shown: list[dict[str, Any]] = []
    seen: set[str] = set()
    for product in reply.products:
        if len(shown) >= config.MAX_PRODUCT_IMAGES:
            break
        if not product.get("image_url"):
            continue
        button_id = tryon_button_id(product)
        if button_id in seen:
            continue
        seen.add(button_id)
        shown.append(product)
    return shown


def _carousel_groups(products: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split products evenly so every group has 2 to 10 cards."""
    count = -(-len(products) // CAROUSEL_MAX_CARDS)
    size, extra = divmod(len(products), count)
    groups: list[list[dict[str, Any]]] = []
    start = 0
    for index in range(count):
        end = start + size + (1 if index < extra else 0)
        groups.append(products[start:end])
        start = end
    return groups


async def _send_product_images(
    to: str,
    phone_digits: str,
    reply: AgentReply,
    carousel_text: str = "",
) -> None:
    wa = get_whatsapp_client()
    shown = _products_to_show(reply)
    if not shown:
        if carousel_text:
            await wa.send_text(to, carousel_text)
        return

    if len(shown) < CAROUSEL_MIN_CARDS:
        if carousel_text:
            await wa.send_text(to, carousel_text)
        for product in shown:
            await _send_product_card(to, phone_digits, product)
        tryon_store.put_shown_products(phone_digits, shown)
        return

    for index, group in enumerate(_carousel_groups(shown)):
        reply_text = carousel_text if index == 0 else ""
        body = reply_text or (CAROUSEL_TEXT if index == 0 else CAROUSEL_MORE_TEXT)
        cards = [
            CarouselCard(
                image_url=str(product.get("image_url") or ""),
                body_text=_product_caption(product) or "Try this piece on",
                button_id=tryon_button_id(product),
                product_name=_product_name(product),
                handle=_product_handle(product),
                product_id=_product_id(product),
                variant_id=_product_variant_id(product),
                colour=_product_colour(product),
            )
            for product in group
        ]
        try:
            await wa.send_product_carousel(to, body, cards)
        except Exception:
            log.warning("product carousel send failed, falling back to single cards", exc_info=True)
            if reply_text:
                await wa.send_text(to, reply_text)
            for product in group:
                await _send_product_card(to, phone_digits, product)
            continue
        # The carousel has one message id for all cards, so store by button id only.
        for product, card in zip(group, cards):
            await remember_tryon_card(phone_digits, product, card.button_id)

    tryon_store.put_shown_products(phone_digits, shown)


async def _send_reply(to: str, phone_digits: str, reply: AgentReply) -> None:
    wa = get_whatsapp_client()
    text = reply.text or ""
    if (
        text.strip()
        and len(text) <= CAROUSEL_BODY_CHARS
        and not reply.tryon_image
        and len(_products_to_show(reply)) >= CAROUSEL_MIN_CARDS
    ):
        await _send_product_images(to, phone_digits, reply, carousel_text=text)
        return
    if reply.text:
        await wa.send_text(to, reply.text)
    if reply.tryon_image and not reply.guardrail_blocked:
        await _send_tryon_preview(to, reply.tryon_image)
    await _send_product_images(to, phone_digits, reply)


async def _invoke_agent_reply(to: str, phone_digits: str, query: str) -> AgentReply | None:
    wa = get_whatsapp_client()
    agent = get_agent_client()
    try:
        return await agent.invoke(phone_digits, query)
    except AgentError:
        log.warning("agent invoke failed for phone=%s", phone_digits, exc_info=True)
        await wa.send_text(to, GENERIC_FAILURE_TEXT)
        return None
    except Exception:
        log.exception("unexpected error invoking agent for phone=%s", phone_digits)
        await wa.send_text(to, GENERIC_FAILURE_TEXT)
        return None


async def _invoke_and_reply(to: str, phone_digits: str, query: str) -> None:
    reply = await _invoke_agent_reply(to, phone_digits, query)
    if reply is None:
        return
    await _send_reply(to, phone_digits, reply)


async def _run_tryon(to: str, phone_digits: str, product: dict[str, Any]) -> None:
    wa = get_whatsapp_client()
    agent = get_agent_client()
    product_name = _product_name(product) or None
    product_id = _product_id(product) or _product_handle(product)
    if not product_id:
        await wa.send_text(to, "I couldn't tell which piece that was. Please search again, then tap Try on.")
        return

    stored = tryon_store.get_stored_photo(phone_digits)
    if stored is None:
        tryon_store.put_pending_tryon(phone_digits, product)
        await wa.send_text(to, TRYON_PHOTO_NEEDED_TEXT)
        return

    await wa.send_text(to, TRYON_RUNNING_TEXT)
    try:
        image = await agent.try_on(
            phone_digits,
            stored.content,
            stored.mime_type,
            product_id,
            variant_id=_product_variant_id(product) or None,
            colour=_product_colour(product) or None,
            product_name=product_name,
        )
    except AgentError as exc:
        log.warning("try-on failed for phone=%s", phone_digits, exc_info=True)
        detail = str(exc).strip()
        await wa.send_text(
            to,
            (detail or "Sorry, try-on did not work. Please try again in a moment.")[
                : config.MAX_WHATSAPP_TEXT_CHARS
            ],
        )
        return
    except Exception:
        log.exception("unexpected try-on error for phone=%s", phone_digits)
        await wa.send_text(to, "Sorry, try-on did not work. Please try again in a moment.")
        return

    if not image.product_name and product_name:
        image.product_name = product_name
    await _send_tryon_preview(to, image)


async def handle_text(to: str, phone_digits: str, body: str) -> None:
    query = (body or "").strip()
    if not query:
        return

    # Default / fallback: same as before this romanized layer existed.
    agent_query = query + LANGUAGE_INSTRUCTION
    rewrite_language = ""

    if romanize.romanize_enabled():
        try:
            detected = await romanize.detect_text_style(query)
            log.info(
                "text style phone=%s style=%s language=%s",
                phone_digits,
                detected.style,
                detected.language,
            )
            if detected.style == "english":
                agent_query = query + ENGLISH_INSTRUCTION
            elif detected.style == "romanized":
                english_query = query
                try:
                    english_query = await romanize.translate_to_english(query, detected.language)
                except Exception:
                    log.warning("romanized query translate failed phone=%s", phone_digits, exc_info=True)
                agent_query = english_query + ENGLISH_INSTRUCTION
                rewrite_language = detected.language or "romanized"
            else:
                agent_query = query + LANGUAGE_INSTRUCTION
        except Exception:
            log.warning("text language detect failed phone=%s", phone_digits, exc_info=True)
            agent_query = query + LANGUAGE_INSTRUCTION
            rewrite_language = ""

    reply = await _invoke_agent_reply(to, phone_digits, agent_query)
    if reply is None:
        return

    if rewrite_language and reply.text:
        try:
            reply.text = await romanize.rewrite_reply_romanized(
                reply.text, query, rewrite_language
            )
        except Exception:
            log.warning("romanized reply rewrite failed phone=%s", phone_digits, exc_info=True)

    await _send_reply(to, phone_digits, reply)


async def handle_image(to: str, phone_digits: str, media_id: str, caption: str) -> None:
    wa = get_whatsapp_client()

    try:
        media = await wa.download_media(media_id, config.MAX_IMAGE_BYTES)
    except ValueError as exc:
        if str(exc) == "media_too_large":
            await wa.send_text(to, "Photo too large (max 8 MB).")
        else:
            await wa.send_text(to, "I couldn't download that photo. Please send it again.")
        return
    except Exception:
        log.warning("image download failed", exc_info=True)
        await wa.send_text(to, "I couldn't download that photo. Please send it again.")
        return

    mime_type = config.normalize_image_mime(media.mime_type)
    if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
        await wa.send_text(to, "Please send a JPEG, PNG, or WebP photo.")
        return

    await get_conversation_log().log_event(
        phone_digits,
        "in",
        "image",
        caption or "[photo]",
        media_bytes=media.content,
        mime_type=mime_type,
        wa_message_id=media_id,
    )
    tryon_store.put_pending_photo(phone_digits, media.content, mime_type, caption or "")
    if tryon_store.has_pending_tryon(phone_digits):
        await handle_photo_tryon(to, phone_digits)
        return
    await wa.send_photo_choice_buttons(to, PHOTO_CHOICE_TEXT)


async def _search_from_photo(to: str, phone_digits: str, pending: PendingPhoto) -> None:
    wa = get_whatsapp_client()
    agent = get_agent_client()
    try:
        reply = await agent.clothing_photo(phone_digits, pending.content, pending.mime_type)
    except AgentError:
        log.warning("clothing photo search failed for phone=%s", phone_digits, exc_info=True)
        await wa.send_text(to, "I couldn't read that photo, try another.")
        return
    except Exception:
        log.exception("unexpected clothing photo error for phone=%s", phone_digits)
        await wa.send_text(to, "I couldn't read that photo, try another.")
        return

    await _send_reply(to, phone_digits, reply)
    caption = (pending.caption or "").strip()
    if caption:
        await _invoke_and_reply(to, phone_digits, caption + LANGUAGE_INSTRUCTION)


async def handle_photo_search(to: str, phone_digits: str) -> None:
    wa = get_whatsapp_client()
    pending = tryon_store.pop_pending_photo(phone_digits)
    if pending is None:
        await wa.send_text(to, "That photo expired. Please send it again.")
        return
    await _search_from_photo(to, phone_digits, pending)


async def handle_photo_tryon(to: str, phone_digits: str) -> None:
    wa = get_whatsapp_client()
    pending = tryon_store.pop_pending_photo(phone_digits)
    if pending is None:
        await wa.send_text(to, "That photo expired. Please send it again.")
        return

    tryon_store.store_tryon_photo(phone_digits, pending.content, pending.mime_type)
    waiting = tryon_store.pop_pending_tryon(phone_digits)
    if waiting is not None:
        await _run_tryon(to, phone_digits, waiting)
        return
    await wa.send_text(to, TRYON_PHOTO_READY_TEXT)


async def handle_tryon_button(
    to: str,
    phone_digits: str,
    button_id: str,
    context_wa_id: str = "",
) -> None:
    wa = get_whatsapp_client()
    product = await resolve_tryon_product(phone_digits, button_id, context_wa_id)
    if product is None:
        await wa.send_text(to, "Those pieces expired. Please search again, then tap Try on.")
        return

    if not tryon_store.has_tryon_photo(phone_digits):
        tryon_store.put_pending_tryon(phone_digits, product)
        await wa.send_text(to, TRYON_PHOTO_NEEDED_TEXT)
        return

    await _run_tryon(to, phone_digits, product)


async def handle_voice(to: str, phone_digits: str, media_id: str) -> None:
    wa = get_whatsapp_client()

    if not voice.voice_enabled():
        await get_conversation_log().log_event(
            phone_digits, "in", "audio", "[voice note]", wa_message_id=media_id
        )
        await wa.send_text(to, voice.NOT_SUPPORTED_TEXT)
        return

    try:
        media = await wa.download_media(media_id, config.MAX_AUDIO_BYTES)
    except ValueError as exc:
        if str(exc) == "media_too_large":
            await wa.send_text(to, "That voice note is too large. Please send a shorter one.")
        else:
            await wa.send_text(to, "I couldn't download that voice note. Please send it again.")
        return
    except Exception:
        log.warning("voice download failed", exc_info=True)
        await wa.send_text(to, "I couldn't download that voice note. Please send it again.")
        return

    logged_id = await get_conversation_log().log_event(
        phone_digits,
        "in",
        "audio",
        "[voice note]",
        media_bytes=media.content,
        mime_type=media.mime_type,
        wa_message_id=media_id,
    )

    try:
        transcript = await voice.speech_to_text(media.content, media.mime_type)
    except voice.VoiceError as exc:
        await wa.send_text(to, exc.customer_message)
        return
    except Exception:
        log.warning("stt failed", exc_info=True)
        await wa.send_text(to, "I couldn't hear that. Please try again.")
        return

    await get_conversation_log().update_text(
        phone_digits,
        logged_id,
        transcript.text or "[voice note]",
        extra={"language": transcript.language_code or "", "transcript": transcript.text},
    )

    language_code = transcript.language_code
    translation_failed = False
    # display_text: what the customer sees in "Did you mean: ...?", which is
    # the English text, or the raw transcript when translation was skipped
    # or not needed. agent_query: what /invoke_agent receives, with the
    # language instruction appended whenever the text is not already English.
    display_text = transcript.text
    agent_query = transcript.text

    if not language_code:
        agent_query = transcript.text + LANGUAGE_INSTRUCTION
    elif language_code == "en-IN":
        agent_query = transcript.text
    else:
        try:
            english_text = await voice.translate_to_english(transcript.text, language_code)
            display_text = english_text
            agent_query = english_text
        except Exception:
            log.warning("translate to english failed", exc_info=True)
            translation_failed = True
            agent_query = transcript.text + LANGUAGE_INSTRUCTION

    # Voice confirmation is off for now. Uncomment this block to restore
    # the "Did you mean" Yes/No prompt before calling the agent.
    # if not config.VOICE_CONFIRM:
    #     await _invoke_voice_turn(to, phone_digits, agent_query, language_code, translation_failed)
    #     return
    #
    # voice.pending_voice_store.put(
    #     phone_digits, agent_query, display_text, language_code, translation_failed
    # )
    # await wa.send_yes_no_buttons(to, f"Did you mean: {display_text}?")
    # return

    await _invoke_voice_turn(to, phone_digits, agent_query, language_code, translation_failed)


async def handle_voice_confirm(to: str, phone_digits: str, confirmed_yes: bool) -> None:
    wa = get_whatsapp_client()
    pending = voice.pending_voice_store.pop_if_fresh(phone_digits)

    if pending is None:
        await wa.send_text(to, "That request expired. Please send the voice note again.")
        return

    if not confirmed_yes:
        await wa.send_text(to, "Okay, I won't send that. Please record the voice note again.")
        return

    await _invoke_voice_turn(
        to, phone_digits, pending.agent_query, pending.language_code, pending.translation_failed
    )


async def _invoke_voice_turn(
    to: str,
    phone_digits: str,
    english_query: str,
    language_code: str | None,
    translation_failed: bool,
) -> None:
    wa = get_whatsapp_client()
    agent = get_agent_client()

    try:
        reply = await agent.invoke(phone_digits, english_query)
    except AgentError:
        log.warning("agent invoke failed for voice turn phone=%s", phone_digits, exc_info=True)
        await wa.send_text(to, GENERIC_FAILURE_TEXT)
        return
    except Exception:
        log.exception("unexpected error invoking agent for voice turn phone=%s", phone_digits)
        await wa.send_text(to, GENERIC_FAILURE_TEXT)
        return

    speakable = (
        language_code
        and language_code in config.BULBUL_SPEAKABLE_CODES
        and not translation_failed
        and reply.text
    )

    if not speakable:
        await _send_reply(to, phone_digits, reply)
        return

    try:
        spoken_text = await voice.translate_from_english(reply.text, language_code)
    except Exception:
        log.warning("translate from english failed, sending text instead", exc_info=True)
        await _send_reply(to, phone_digits, reply)
        return

    try:
        clean = voice.clean_for_speech(spoken_text)
        mp3 = await voice.text_to_speech_mp3(clean, language_code)
        ogg = await voice.mp3_to_ogg_opus_async(mp3)
        media_id = await wa.upload_media(ogg, "audio/ogg", "reply.ogg")
        await wa.send_audio_by_id(to, media_id, media_bytes=ogg, mime_type="audio/ogg")
    except Exception:
        log.warning("tts/upload failed, falling back to text", exc_info=True)
        await wa.send_text(to, spoken_text)

    if reply.tryon_image and not reply.guardrail_blocked:
        await _send_tryon_preview(to, reply.tryon_image)

    # Product images follow the voice note, same as a text turn.
    await _send_product_images(to, phone_digits, reply)


async def handle_unsupported(to: str, kind: str) -> None:
    wa = get_whatsapp_client()
    await wa.send_text(
        to,
        "I can only read text, photos, and voice notes on this number right "
        "now. Please send one of those.",
    )
