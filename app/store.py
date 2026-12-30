"""Conversation history and media for the operator dashboard.

UTC is stored. The dashboard renders Asia/Kolkata. A logging failure must
never raise into the WhatsApp reply path.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import config

log = logging.getLogger("bridge.store")

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
LIST_LIMIT = 80
MESSAGE_LIMIT = 200
TEXT_LIMIT = 8000
PREVIEW_LIMIT = 140


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def to_ist(value: object) -> datetime | None:
    dt = as_utc(value)
    if dt is None:
        return None
    return dt.astimezone(IST)


def format_ist_datetime(value: object) -> str:
    local = to_ist(value)
    if local is None:
        return ""
    return f"{local.day} {local.strftime('%b %Y')}, {format_ist_time(local)}"


def format_ist_date(value: object) -> str:
    local = to_ist(value)
    if local is None:
        return ""
    return f"{local.day} {local.strftime('%b %Y')}"


def format_ist_time(value: object) -> str:
    local = value if isinstance(value, datetime) and value.tzinfo == IST else to_ist(value)
    if local is None:
        return ""
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local.strftime('%M %p')} IST"


def _ext_for_mime(mime_type: str) -> str:
    mime = (mime_type or "").split(";")[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "audio/ogg": ".ogg",
        "audio/opus": ".ogg",
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "audio/amr": ".amr",
    }
    if mime in mapping:
        return mapping[mime]
    guessed = mimetypes.guess_extension(mime or "")
    return guessed or ".bin"


def _preview(kind: str, text: str) -> str:
    cleaned = " ".join((text or "").split())
    if cleaned:
        return cleaned[:PREVIEW_LIMIT]
    labels = {
        "image": "[photo]",
        "audio": "[voice note]",
        "button": "[button]",
        "interactive": "[buttons]",
        "system": "[notice]",
    }
    return labels.get(kind, "[message]")


@dataclass
class ConversationSummary:
    phone: str
    last_message_at: datetime | None
    last_preview: str
    message_count: int
    first_message_at: datetime | None = None


@dataclass
class StoredMessage:
    id: str
    ts: datetime
    direction: str
    kind: str
    text: str
    media_path: str = ""
    mime_type: str = ""
    image_url: str = ""
    wa_message_id: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class TryOnCard:
    card_id: str
    name: str
    handle: str = ""
    image_url: str = ""
    wa_message_id: str = ""
    button_id: str = ""
    product_id: str = ""
    variant_id: str = ""
    colour: str = ""
    created_at: datetime | None = None

    def as_product(self) -> dict[str, Any]:
        product: dict[str, Any] = {}
        if self.name:
            product["title"] = self.name
            product["name"] = self.name
        if self.handle:
            product["handle"] = self.handle
        if self.image_url:
            product["image_url"] = self.image_url
        if self.product_id:
            product["product_id"] = self.product_id
            product["id"] = self.product_id
        if self.variant_id:
            product["variant_id"] = self.variant_id
        if self.colour:
            product["colour"] = self.colour
            product["color"] = self.colour
        return product

    def to_payload(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "name": self.name,
            "handle": self.handle,
            "image_url": self.image_url,
            "wa_message_id": self.wa_message_id,
            "button_id": self.button_id or self.card_id,
            "product_id": self.product_id,
            "variant_id": self.variant_id,
            "colour": self.colour,
            "created_at": (self.created_at or utc_now()).isoformat(),
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> "TryOnCard":
        created = data.get("created_at")
        created_at = None
        if isinstance(created, datetime):
            created_at = as_utc(created)
        elif isinstance(created, str) and created:
            try:
                created_at = as_utc(datetime.fromisoformat(created.replace("Z", "+00:00")))
            except ValueError:
                created_at = None
        card_id = str(data.get("card_id") or data.get("button_id") or "")
        return cls(
            card_id=card_id,
            name=str(data.get("name") or ""),
            handle=str(data.get("handle") or ""),
            image_url=str(data.get("image_url") or ""),
            wa_message_id=str(data.get("wa_message_id") or ""),
            button_id=str(data.get("button_id") or card_id),
            product_id=str(data.get("product_id") or data.get("id") or ""),
            variant_id=str(data.get("variant_id") or ""),
            colour=str(data.get("colour") or data.get("color") or ""),
            created_at=created_at,
        )


def card_doc_id(card_id: str) -> str:
    cleaned = (card_id or "").replace("/", "_").strip()
    if cleaned and len(cleaned) <= 700:
        return cleaned
    return hashlib.sha256((card_id or "").encode("utf-8")).hexdigest()


def product_from_card_log(message: StoredMessage) -> dict[str, Any] | None:
    extra = message.extra or {}
    name = str(extra.get("product_name") or "").strip()
    handle = str(extra.get("handle") or "").strip()
    product_id = str(extra.get("product_id") or "").strip()
    variant_id = str(extra.get("variant_id") or "").strip()
    colour = str(extra.get("colour") or extra.get("color") or "").strip()
    if not name:
        first = (message.text or "").splitlines()[0].strip() if message.text else ""
        name = first
    if not name and not handle and not product_id:
        return None
    product: dict[str, Any] = {}
    if name:
        product["title"] = name
        product["name"] = name
    if handle:
        product["handle"] = handle
    if product_id:
        product["product_id"] = product_id
        product["id"] = product_id
    if variant_id:
        product["variant_id"] = variant_id
    if colour:
        product["colour"] = colour
        product["color"] = colour
    if message.image_url:
        product["image_url"] = message.image_url
    return product


class MediaStore:
    def __init__(self) -> None:
        self._gcs = None
        self._bucket = None
        if config.MEDIA_BUCKET:
            try:
                from google.cloud import storage

                self._gcs = storage.Client(project=config.GCP_PROJECT or None)
                self._bucket = self._gcs.bucket(config.MEDIA_BUCKET)
            except Exception:
                log.warning("GCS media store unavailable, using local disk", exc_info=True)
                self._gcs = None
                self._bucket = None
        self._local_root = Path(config.MEDIA_LOCAL_DIR)

    def save(self, phone: str, media_id: str, content: bytes, mime_type: str) -> str:
        ext = _ext_for_mime(mime_type)
        object_name = f"{phone}/{media_id}{ext}"
        if self._bucket is not None:
            blob = self._bucket.blob(object_name)
            blob.upload_from_string(content, content_type=mime_type or "application/octet-stream")
            return object_name
        path = self._local_root / object_name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return object_name

    def load(self, media_path: str) -> tuple[bytes, str] | None:
        if not media_path or ".." in media_path or media_path.startswith("/"):
            return None
        if self._bucket is not None:
            blob = self._bucket.blob(media_path)
            if not blob.exists():
                return None
            data = blob.download_as_bytes()
            mime = blob.content_type or mimetypes.guess_type(media_path)[0] or "application/octet-stream"
            return data, mime
        path = self._local_root / media_path
        if not path.is_file():
            return None
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path.read_bytes(), mime


class MemoryConversationStore:
    def __init__(self) -> None:
        self._chats: dict[str, ConversationSummary] = {}
        self._messages: dict[str, list[StoredMessage]] = {}
        self._tryon_cards: dict[str, dict[str, TryOnCard]] = {}
        self._tryon_dir = Path(config.MEDIA_LOCAL_DIR).resolve().parent / "tryon_cards"

    def log(self, phone: str, message: StoredMessage) -> None:
        rows = self._messages.setdefault(phone, [])
        rows.append(message)
        summary = self._chats.get(phone)
        preview = _preview(message.kind, message.text)
        if summary is None:
            self._chats[phone] = ConversationSummary(
                phone=phone,
                last_message_at=message.ts,
                last_preview=preview,
                message_count=1,
                first_message_at=message.ts,
            )
        else:
            summary.last_message_at = message.ts
            summary.last_preview = preview
            summary.message_count += 1

    def update_text(self, phone: str, message_id: str, text: str, extra: dict[str, Any] | None = None) -> None:
        for message in self._messages.get(phone, []):
            if message.id == message_id:
                message.text = text[:TEXT_LIMIT]
                if extra:
                    message.extra.update(extra)
                summary = self._chats.get(phone)
                if summary and summary.last_message_at == message.ts:
                    summary.last_preview = _preview(message.kind, message.text)
                return

    def list_conversations(self, query: str = "") -> list[ConversationSummary]:
        rows = list(self._chats.values())
        needle = "".join(ch for ch in query if ch.isdigit()) or query.strip().lower()
        if needle:
            rows = [row for row in rows if needle in row.phone or needle in (row.last_preview or "").lower()]
        rows.sort(key=lambda row: row.last_message_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return rows[:LIST_LIMIT]

    def get_messages(self, phone: str) -> list[StoredMessage]:
        return list(self._messages.get(phone, [])[-MESSAGE_LIMIT:])

    def get_conversation(self, phone: str) -> ConversationSummary | None:
        return self._chats.get(phone)

    def _card_path(self, phone: str) -> Path:
        return self._tryon_dir / f"{phone}.json"

    def _load_cards(self, phone: str) -> dict[str, TryOnCard]:
        cached = self._tryon_cards.get(phone)
        if cached is not None:
            return cached
        cards: dict[str, TryOnCard] = {}
        path = self._card_path(phone)
        if path.is_file():
            try:
                raw = json.loads(path.read_text())
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, dict):
                            card = TryOnCard.from_payload(item)
                            if card.card_id:
                                cards[card.card_id] = card
            except Exception:
                log.warning("could not read local try-on cards phone=%s", phone, exc_info=True)
        self._tryon_cards[phone] = cards
        return cards

    def _write_cards(self, phone: str) -> None:
        path = self._card_path(phone)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = [card.to_payload() for card in self._load_cards(phone).values()]
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))

    def save_tryon_card(self, phone: str, card: TryOnCard) -> None:
        cards = self._load_cards(phone)
        cards[card.card_id] = card
        self._write_cards(phone)

    def get_tryon_card(self, phone: str, card_id: str) -> TryOnCard | None:
        return self._load_cards(phone).get(card_id)

    def get_tryon_card_by_wa_id(self, phone: str, wa_message_id: str) -> TryOnCard | None:
        if not wa_message_id:
            return None
        for card in self._load_cards(phone).values():
            if card.wa_message_id == wa_message_id:
                return card
        return None

    def list_tryon_cards(self, phone: str) -> list[TryOnCard]:
        return list(self._load_cards(phone).values())


class FirestoreConversationStore:
    def __init__(self) -> None:
        from google.cloud import firestore

        self._db = firestore.Client(project=config.GCP_PROJECT or None)
        self._collection = config.FIRESTORE_COLLECTION

    def _chat_ref(self, phone: str):
        return self._db.collection(self._collection).document(phone)

    def log(self, phone: str, message: StoredMessage) -> None:
        chat_ref = self._chat_ref(phone)
        payload = {
            "direction": message.direction,
            "kind": message.kind,
            "text": message.text[:TEXT_LIMIT],
            "created_at": message.ts,
            "media_path": message.media_path,
            "mime_type": message.mime_type,
            "image_url": message.image_url,
            "wa_message_id": message.wa_message_id,
            "extra": message.extra,
        }
        chat_ref.collection("messages").document(message.id).set(payload)
        preview = _preview(message.kind, message.text)
        snapshot = chat_ref.get()
        if snapshot.exists:
            data = snapshot.to_dict() or {}
            chat_ref.set(
                {
                    "phone": phone,
                    "last_message_at": message.ts,
                    "last_preview": preview,
                    "message_count": int(data.get("message_count") or 0) + 1,
                    "first_message_at": data.get("first_message_at") or message.ts,
                },
                merge=True,
            )
        else:
            chat_ref.set(
                {
                    "phone": phone,
                    "last_message_at": message.ts,
                    "last_preview": preview,
                    "message_count": 1,
                    "first_message_at": message.ts,
                }
            )

    def update_text(self, phone: str, message_id: str, text: str, extra: dict[str, Any] | None = None) -> None:
        ref = self._chat_ref(phone).collection("messages").document(message_id)
        update: dict[str, Any] = {"text": text[:TEXT_LIMIT]}
        if extra:
            snap = ref.get()
            current = (snap.to_dict() or {}).get("extra") or {}
            current.update(extra)
            update["extra"] = current
        ref.set(update, merge=True)

    def list_conversations(self, query: str = "") -> list[ConversationSummary]:
        docs = (
            self._db.collection(self._collection)
            .order_by("last_message_at", direction="DESCENDING")
            .limit(LIST_LIMIT)
            .stream()
        )
        rows: list[ConversationSummary] = []
        needle = "".join(ch for ch in query if ch.isdigit()) or query.strip().lower()
        for doc in docs:
            data = doc.to_dict() or {}
            summary = ConversationSummary(
                phone=str(data.get("phone") or doc.id),
                last_message_at=as_utc(data.get("last_message_at")),
                last_preview=str(data.get("last_preview") or ""),
                message_count=int(data.get("message_count") or 0),
                first_message_at=as_utc(data.get("first_message_at")),
            )
            if needle and needle not in summary.phone and needle not in summary.last_preview.lower():
                continue
            rows.append(summary)
        return rows

    def get_messages(self, phone: str) -> list[StoredMessage]:
        docs = (
            self._chat_ref(phone)
            .collection("messages")
            .order_by("created_at")
            .limit_to_last(MESSAGE_LIMIT)
            .get()
        )
        rows: list[StoredMessage] = []
        for doc in docs:
            data = doc.to_dict() or {}
            rows.append(
                StoredMessage(
                    id=doc.id,
                    ts=as_utc(data.get("created_at")) or utc_now(),
                    direction=str(data.get("direction") or "in"),
                    kind=str(data.get("kind") or "text"),
                    text=str(data.get("text") or ""),
                    media_path=str(data.get("media_path") or ""),
                    mime_type=str(data.get("mime_type") or ""),
                    image_url=str(data.get("image_url") or ""),
                    wa_message_id=str(data.get("wa_message_id") or ""),
                    extra=data.get("extra") if isinstance(data.get("extra"), dict) else {},
                )
            )
        return rows

    def get_conversation(self, phone: str) -> ConversationSummary | None:
        snap = self._chat_ref(phone).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        return ConversationSummary(
            phone=str(data.get("phone") or phone),
            last_message_at=as_utc(data.get("last_message_at")),
            last_preview=str(data.get("last_preview") or ""),
            message_count=int(data.get("message_count") or 0),
            first_message_at=as_utc(data.get("first_message_at")),
        )

    def _cards_ref(self, phone: str):
        return self._chat_ref(phone).collection("tryon_cards")

    def save_tryon_card(self, phone: str, card: TryOnCard) -> None:
        payload = card.to_payload()
        payload["created_at"] = card.created_at or utc_now()
        self._cards_ref(phone).document(card_doc_id(card.card_id)).set(payload, merge=True)
        if card.wa_message_id:
            self._cards_ref(phone).document(card_doc_id(f"wa:{card.wa_message_id}")).set(
                {"card_id": card.card_id, "wa_message_id": card.wa_message_id},
                merge=True,
            )

    def get_tryon_card(self, phone: str, card_id: str) -> TryOnCard | None:
        snap = self._cards_ref(phone).document(card_doc_id(card_id)).get()
        if not snap.exists:
            return None
        data = snap.to_dict() or {}
        if (
            not data.get("name")
            and not data.get("handle")
            and not data.get("product_id")
            and data.get("card_id")
        ):
            return self.get_tryon_card(phone, str(data.get("card_id")))
        card = TryOnCard.from_payload(data)
        return card if card.card_id else None

    def get_tryon_card_by_wa_id(self, phone: str, wa_message_id: str) -> TryOnCard | None:
        if not wa_message_id:
            return None
        pointer = self._cards_ref(phone).document(card_doc_id(f"wa:{wa_message_id}")).get()
        if pointer.exists:
            card_id = str((pointer.to_dict() or {}).get("card_id") or "")
            if card_id:
                found = self.get_tryon_card(phone, card_id)
                if found:
                    return found
        docs = self._cards_ref(phone).where("wa_message_id", "==", wa_message_id).limit(1).get()
        for doc in docs:
            card = TryOnCard.from_payload(doc.to_dict() or {})
            if card.card_id:
                return card
        return None

    def list_tryon_cards(self, phone: str) -> list[TryOnCard]:
        rows: list[TryOnCard] = []
        for doc in self._cards_ref(phone).stream():
            data = doc.to_dict() or {}
            if not data.get("name") and not data.get("handle") and not data.get("product_id"):
                continue
            card = TryOnCard.from_payload(data)
            if card.card_id:
                rows.append(card)
        return rows


class ConversationLog:
    def __init__(self) -> None:
        self.media = MediaStore()
        self._backend = self._make_backend()

    def _make_backend(self):
        mode = config.CONVERSATION_STORE
        if mode == "memory":
            log.info("conversation store=memory")
            store = MemoryConversationStore()
        elif mode in {"firestore", "auto"}:
            try:
                store = FirestoreConversationStore()
                log.info("conversation store=firestore collection=%s", config.FIRESTORE_COLLECTION)
            except Exception:
                if mode == "firestore":
                    raise
                log.warning("Firestore unavailable, using in-memory conversation store", exc_info=True)
                store = MemoryConversationStore()
        else:
            store = MemoryConversationStore()
        for name in ("save_tryon_card", "get_tryon_card", "get_tryon_card_by_wa_id", "list_tryon_cards"):
            if not hasattr(store, name):
                raise RuntimeError(f"conversation store missing {name}")
        return store

    async def log_event(
        self,
        phone: str,
        direction: str,
        kind: str,
        text: str = "",
        *,
        media_bytes: bytes | None = None,
        mime_type: str = "",
        image_url: str = "",
        wa_message_id: str = "",
        extra: dict[str, Any] | None = None,
    ) -> str | None:
        if not config.CONVERSATION_LOGGING:
            return None
        phone = "".join(ch for ch in phone if ch.isdigit())
        if not phone:
            return None
        try:
            message_id = uuid.uuid4().hex
            media_path = ""
            if media_bytes:
                media_path = await asyncio.to_thread(
                    self.media.save, phone, message_id, media_bytes, mime_type
                )
            message = StoredMessage(
                id=message_id,
                ts=utc_now(),
                direction=direction,
                kind=kind,
                text=(text or "")[:TEXT_LIMIT],
                media_path=media_path,
                mime_type=mime_type,
                image_url=image_url,
                wa_message_id=wa_message_id,
                extra=extra or {},
            )
            await asyncio.to_thread(self._backend.log, phone, message)
            return message_id
        except Exception:
            log.warning("conversation log failed phone=%s kind=%s", phone, kind, exc_info=True)
            return None

    async def update_text(
        self,
        phone: str,
        message_id: str | None,
        text: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if not message_id or not config.CONVERSATION_LOGGING:
            return
        phone = "".join(ch for ch in phone if ch.isdigit())
        try:
            await asyncio.to_thread(self._backend.update_text, phone, message_id, text, extra)
        except Exception:
            log.warning("conversation log update failed phone=%s", phone, exc_info=True)

    async def list_conversations(self, query: str = "") -> list[ConversationSummary]:
        return await asyncio.to_thread(self._backend.list_conversations, query)

    async def get_messages(self, phone: str) -> list[StoredMessage]:
        phone = "".join(ch for ch in phone if ch.isdigit())
        return await asyncio.to_thread(self._backend.get_messages, phone)

    async def get_conversation(self, phone: str) -> ConversationSummary | None:
        phone = "".join(ch for ch in phone if ch.isdigit())
        return await asyncio.to_thread(self._backend.get_conversation, phone)

    async def load_media(self, media_path: str) -> tuple[bytes, str] | None:
        return await asyncio.to_thread(self.media.load, media_path)

    async def save_tryon_card(self, phone: str, card: TryOnCard) -> None:
        phone = "".join(ch for ch in phone if ch.isdigit())
        if not phone or not card.card_id:
            return
        try:
            await asyncio.to_thread(self._backend.save_tryon_card, phone, card)
        except Exception:
            log.warning("try-on card save failed phone=%s card=%s", phone, card.card_id, exc_info=True)

    async def get_tryon_card(self, phone: str, card_id: str) -> TryOnCard | None:
        phone = "".join(ch for ch in phone if ch.isdigit())
        if not phone or not card_id:
            return None
        try:
            return await asyncio.to_thread(self._backend.get_tryon_card, phone, card_id)
        except Exception:
            log.warning("try-on card lookup failed phone=%s card=%s", phone, card_id, exc_info=True)
            return None

    async def get_tryon_card_by_wa_id(self, phone: str, wa_message_id: str) -> TryOnCard | None:
        phone = "".join(ch for ch in phone if ch.isdigit())
        if not phone or not wa_message_id:
            return None
        try:
            return await asyncio.to_thread(self._backend.get_tryon_card_by_wa_id, phone, wa_message_id)
        except Exception:
            log.warning("try-on card lookup by wa id failed phone=%s", phone, exc_info=True)
            return None

    async def list_tryon_cards(self, phone: str) -> list[TryOnCard]:
        phone = "".join(ch for ch in phone if ch.isdigit())
        if not phone:
            return []
        try:
            return await asyncio.to_thread(self._backend.list_tryon_cards, phone)
        except Exception:
            log.warning("try-on card list failed phone=%s", phone, exc_info=True)
            return []


_log: ConversationLog | None = None


def get_conversation_log() -> ConversationLog:
    global _log
    if _log is None:
        _log = ConversationLog()
    return _log
