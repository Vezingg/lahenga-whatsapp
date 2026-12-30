"""Client for the AB Lehenga House FastWorkflow 2.17.31 agent.

Live contract (https://ablehenga-backend-6s4otzr4ka-el.a.run.app):

- POST /initialize with channel_id, user_id, and startup_action set_root_context.
- POST /refresh_token with the refresh bearer token. Access tokens last 3600s.
- POST /invoke_agent for a shopping turn. command_responses[].response is
  usually spoken text. Product cards are often inside traces[].response_text
  as `Response: {json}` with products, suggestion, and follow_up. The parser
  also accepts a JSON string in response, plus top-level products.
- POST /clothing_photo suggests catalog pieces from a clothing photo.
- POST /try_on takes multipart file + product_id, optional variant_id/colour.
- Voice stays in the bridge (Sarvam). POST /voice_note is not used.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app import config

log = logging.getLogger("bridge.agent")

DEFAULT_EXPIRES_IN = 3600
STARTUP_ACTION = {
    "command_name": "set_root_context",
    "command": "",
    "parameters": {},
}


class AgentError(Exception):
    """Raised when the agent call fails in a way the caller must react to."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class AgentSession:
    channel_id: str
    access_token: str
    refresh_token: str | None
    expires_at: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class TryOnImage:
    image_base64: str
    mime: str
    product_name: str
    note: str


@dataclass
class AgentReply:
    text: str
    products: list[dict[str, Any]]
    guardrail_blocked: bool
    raw: dict[str, Any]
    tryon_image: TryOnImage | None = None


def _parse_jsonish(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.lower().startswith("response:"):
        text = text.split(":", 1)[1].strip()
    if not text or text[0] not in "{[":
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _product_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [p for p in value if isinstance(p, dict)]


def _merge_products(
    dest: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    for product in dest:
        seen.add(_product_key(product))
    for product in incoming:
        key = _product_key(product)
        if key in seen:
            continue
        seen.add(key)
        dest.append(product)
    return dest


def _product_key(product: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(product.get("product_id") or product.get("id") or ""),
        str(product.get("variant_id") or ""),
        str(product.get("image_url") or product.get("name") or product.get("title") or ""),
    )


def _text_from_payload_dict(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("suggestion", "message", "reply_text", "follow_up"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    for key in ("checkout_url", "checkout_link", "cart_url"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in " ".join(parts):
            parts.append(value.strip())
    cart = payload.get("cart")
    if isinstance(cart, dict):
        nested = _text_from_payload_dict(cart)
        if nested:
            parts.append(nested)
    return "\n\n".join(parts)


def _iter_response_blobs(payload: dict[str, Any]) -> list[Any]:
    blobs: list[Any] = []
    cr = payload.get("command_response")
    if isinstance(cr, dict) and cr.get("response") is not None:
        blobs.append(cr.get("response"))
    crs = payload.get("command_responses")
    if isinstance(crs, list):
        for item in crs:
            if isinstance(item, dict) and item.get("response") is not None:
                blobs.append(item.get("response"))
    traces = payload.get("traces")
    if isinstance(traces, list):
        for trace in traces:
            if isinstance(trace, dict) and trace.get("response_text"):
                blobs.append(trace.get("response_text"))
    return blobs


def _extract_text(payload: dict[str, Any]) -> str:
    spoken: list[str] = []
    structured: list[str] = []

    cr = payload.get("command_response")
    responses: list[Any] = []
    if isinstance(cr, dict) and cr.get("response") is not None:
        responses.append(cr.get("response"))
    crs = payload.get("command_responses")
    if isinstance(crs, list):
        for item in crs:
            if isinstance(item, dict) and item.get("response") is not None:
                responses.append(item.get("response"))

    for response in responses:
        parsed = _parse_jsonish(response)
        if parsed is not None:
            text = _text_from_payload_dict(parsed)
            if text:
                structured.append(text)
            continue
        if isinstance(response, str) and response.strip():
            spoken.append(response.strip())

    if spoken:
        return "\n\n".join(spoken)
    if structured:
        return "\n\n".join(structured)

    top = _text_from_payload_dict(payload)
    if top:
        return top
    return ""


def _extract_products(payload: dict[str, Any]) -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    for key in ("products", "catalog_products", "display_products"):
        _merge_products(products, _product_list(payload.get(key)))
    for blob in _iter_response_blobs(payload):
        parsed = _parse_jsonish(blob)
        if parsed is None:
            continue
        for key in ("products", "catalog_products", "display_products"):
            _merge_products(products, _product_list(parsed.get(key)))
    return products


def _extract_guardrail_blocked(payload: dict[str, Any]) -> bool:
    guardrail = payload.get("guardrail")
    if isinstance(guardrail, dict):
        return guardrail.get("action") == "blocked"
    return False


def parse_tryon_image(payload: dict[str, Any] | None) -> TryOnImage | None:
    if not isinstance(payload, dict):
        return None
    image_base64 = payload.get("image_base64")
    if not image_base64:
        return None
    product_name = str(payload.get("product_name") or payload.get("title") or "")
    if not product_name:
        products = _product_list(payload.get("products"))
        if products:
            product_name = str(products[0].get("title") or products[0].get("name") or "")
    note = str(payload.get("note") or payload.get("suggestion") or "")
    mime = str(payload.get("image_mime") or payload.get("mime") or "image/png")
    return TryOnImage(
        image_base64=str(image_base64),
        mime=mime,
        product_name=product_name,
        note=note,
    )


def parse_agent_payload(payload: dict[str, Any]) -> AgentReply:
    nested = payload.get("tryon_image")
    tryon = parse_tryon_image(nested if isinstance(nested, dict) else None)
    if tryon is None:
        tryon = parse_tryon_image(payload)
    return AgentReply(
        text=_extract_text(payload),
        products=_extract_products(payload),
        guardrail_blocked=_extract_guardrail_blocked(payload),
        raw=payload,
        tryon_image=tryon,
    )


def parse_media_payload(payload: dict[str, Any]) -> AgentReply:
    """Parse /clothing_photo or /try_on JSON, which is not a CommandOutput."""
    return AgentReply(
        text=_text_from_payload_dict(payload) or str(payload.get("suggestion") or ""),
        products=_extract_products(payload),
        guardrail_blocked=False,
        raw=payload,
        tryon_image=parse_tryon_image(payload),
    )


def _response_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    except Exception:
        pass
    return (resp.text or "")[:300]


def _filename_for_mime(mime_type: str) -> str:
    return {
        "image/jpeg": "photo.jpg",
        "image/png": "photo.png",
        "image/webp": "photo.webp",
    }.get(mime_type, "photo.jpg")


class AgentClient:
    """One session per WhatsApp phone number, held in memory.

    Matches the memory-only session model in CONNECTING_WHATSAPP.md: with
    more than one instance, sessions do not follow a retried request to a
    different instance. For a test number this is run with a single worker.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, AgentSession] = {}
        self._client = httpx.AsyncClient(
            base_url=config.AGENT_API_URL,
            timeout=httpx.Timeout(
                max(config.AGENT_TIMEOUT_SECONDS, config.TRYON_TIMEOUT_SECONDS) + 10,
                connect=10,
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _channel_id(self, phone_digits: str) -> str:
        return f"whatsapp_{phone_digits}"

    async def _initialize(self, phone_digits: str) -> AgentSession:
        channel_id = self._channel_id(phone_digits)
        resp = await self._client.post(
            "/initialize",
            json={
                "channel_id": channel_id,
                "user_id": phone_digits,
                "startup_action": STARTUP_ACTION,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            raise AgentError("agent /initialize did not return access_token")
        refresh_token = data.get("refresh_token")
        expires_in = data.get("expires_in") or DEFAULT_EXPIRES_IN
        session = AgentSession(
            channel_id=channel_id,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + max(float(expires_in) - 30, 30),
        )
        self._sessions[phone_digits] = session
        log.info("agent session initialized phone=%s channel=%s", phone_digits, channel_id)
        return session

    async def _refresh(self, session: AgentSession) -> None:
        if not session.refresh_token:
            raise AgentError("no refresh_token available, re-initializing instead")
        resp = await self._client.post(
            "/refresh_token",
            headers={"Authorization": f"Bearer {session.refresh_token}"},
        )
        resp.raise_for_status()
        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            raise AgentError("agent /refresh_token did not return access_token")
        session.access_token = access_token
        session.refresh_token = data.get("refresh_token", session.refresh_token)
        expires_in = data.get("expires_in") or DEFAULT_EXPIRES_IN
        session.expires_at = time.time() + max(float(expires_in) - 30, 30)

    async def _get_session(self, phone_digits: str) -> AgentSession:
        session = self._sessions.get(phone_digits)
        if session is None:
            return await self._initialize(phone_digits)
        if session.expires_at <= time.time():
            try:
                await self._refresh(session)
            except Exception:
                log.warning("refresh failed for phone=%s, re-initializing", phone_digits)
                return await self._initialize(phone_digits)
        return session

    async def _reauth(self, phone_digits: str, session: AgentSession) -> AgentSession:
        try:
            await self._refresh(session)
            return session
        except Exception:
            return await self._initialize(phone_digits)

    async def invoke(self, phone_digits: str, user_query: str) -> AgentReply:
        """Send one turn to the agent for this phone number.

        Handles a session that does not exist yet, a 401 (expired token,
        refresh once then retry), a 404 (missing session, re-initialize),
        and a 409 (another turn for this channel_id is in flight, retry once).
        """
        session = await self._get_session(phone_digits)

        async def _post_invoke() -> httpx.Response:
            return await self._client.post(
                "/invoke_agent",
                json={
                    "user_query": user_query,
                    "timeout_seconds": config.AGENT_TIMEOUT_SECONDS,
                },
                headers={"Authorization": f"Bearer {session.access_token}"},
            )

        resp = await _post_invoke()

        if resp.status_code in {401, 404}:
            log.info(
                "agent returned %s for phone=%s, refreshing/reinitializing",
                resp.status_code,
                phone_digits,
            )
            session = await self._reauth(phone_digits, session)
            resp = await _post_invoke()

        if resp.status_code == 409:
            log.info("agent returned 409 for phone=%s, retrying once", phone_digits)
            await asyncio.sleep(1.0)
            resp = await _post_invoke()

        if resp.status_code >= 400:
            raise AgentError(
                f"agent call failed with status {resp.status_code}: {resp.text[:300]}",
                status_code=resp.status_code,
            )

        return parse_agent_payload(resp.json())

    async def _authed_request(
        self,
        phone_digits: str,
        send,
        *,
        retry_conflict: bool = True,
    ) -> httpx.Response:
        """Run an authenticated agent call with the same 401/404/409 handling as invoke."""
        session = await self._get_session(phone_digits)
        resp = await send(session)

        if resp.status_code in {401, 404}:
            log.info(
                "agent returned %s for phone=%s, refreshing/reinitializing",
                resp.status_code,
                phone_digits,
            )
            session = await self._reauth(phone_digits, session)
            resp = await send(session)

        if retry_conflict and resp.status_code == 409:
            log.info("agent returned 409 for phone=%s, retrying once", phone_digits)
            await asyncio.sleep(1.0)
            resp = await send(session)

        return resp

    async def clothing_photo(
        self, phone_digits: str, content: bytes, mime_type: str
    ) -> AgentReply:
        filename = _filename_for_mime(mime_type)
        timeout = httpx.Timeout(config.AGENT_TIMEOUT_SECONDS + 10, connect=10)

        async def _post(session: AgentSession) -> httpx.Response:
            return await self._client.post(
                "/clothing_photo",
                files={"file": (filename, content, mime_type)},
                headers={"Authorization": f"Bearer {session.access_token}"},
                timeout=timeout,
            )

        resp = await self._authed_request(phone_digits, _post, retry_conflict=False)
        if resp.status_code >= 400:
            raise AgentError(
                f"clothing photo search failed with status {resp.status_code}: {_response_detail(resp)}",
                status_code=resp.status_code,
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise AgentError("clothing photo search returned a non-object response")
        return parse_media_payload(data)

    async def try_on(
        self,
        phone_digits: str,
        content: bytes,
        mime_type: str,
        product_id: str,
        variant_id: str | None = None,
        colour: str | None = None,
        product_name: str | None = None,
    ) -> TryOnImage:
        filename = _filename_for_mime(mime_type)
        timeout = httpx.Timeout(config.TRYON_TIMEOUT_SECONDS + 10, connect=10)
        form = {"product_id": product_id}
        if variant_id:
            form["variant_id"] = variant_id
        if colour:
            form["colour"] = colour

        async def _post(session: AgentSession) -> httpx.Response:
            return await self._client.post(
                "/try_on",
                data=form,
                files={"file": (filename, content, mime_type)},
                headers={"Authorization": f"Bearer {session.access_token}"},
                timeout=timeout,
            )

        resp = await self._authed_request(phone_digits, _post)
        if resp.status_code >= 400:
            raise AgentError(
                f"try-on failed with status {resp.status_code}: {_response_detail(resp)}",
                status_code=resp.status_code,
            )
        data = resp.json()
        if not isinstance(data, dict):
            raise AgentError("try-on returned a non-object response")
        image = parse_tryon_image(data)
        if image is None:
            detail = str(data.get("suggestion") or data.get("detail") or "").strip()
            raise AgentError(detail or "try-on response did not include image_base64")
        if not image.product_name and product_name:
            image.product_name = product_name
        return image


_client: AgentClient | None = None


def get_agent_client() -> AgentClient:
    global _client
    if _client is None:
        _client = AgentClient()
    return _client
