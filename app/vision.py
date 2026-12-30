"""Photo understanding for the bridge.

The AB Lehenga House agent has no POST /reference_image (the live
/openapi.json has no such route; it 404s). Per the user's decision, the
bridge describes the photo itself with an OpenAI vision model, then hands
that description to the agent as a normal text search on
POST /invoke_agent. Image understanding therefore happens here instead of
on the agent, which is a deliberate deviation from CONNECTING_WHATSAPP.md.
"""
from __future__ import annotations

import base64
import logging

from openai import AsyncOpenAI

from app import config

log = logging.getLogger("bridge.vision")

_VISION_PROMPT = (
    "You are looking at a photo a shopper sent to an Indian ethnic-wear "
    "store (lehengas, chaniya choli, blouses, dupattas, sarees). In one or "
    "two short sentences, describe the garment(s) so the description can be "
    "used as a catalog search query: garment type, colour(s), "
    "embroidery/mirror/foil work if visible, fabric look, and style "
    "(e.g. bridal, festive, casual). If the photo is not clothing, say so "
    "plainly in one sentence. Do not mention that you are an AI or that "
    "this is a photo analysis; just describe the item like a product "
    "listing fragment."
)


class VisionError(Exception):
    pass


_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        if not config.OPENAI_API_KEY:
            raise VisionError("OPENAI_API_KEY is not configured")
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


async def describe_photo(image_bytes: bytes, mime_type: str) -> str:
    """Return a short text description of the photo for catalog search."""
    client = _get_client()
    b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:{mime_type};base64,{b64}"

    resp = await client.chat.completions.create(
        model=config.OPENAI_VISION_MODEL,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _VISION_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        max_tokens=200,
        temperature=0.2,
    )
    description = (resp.choices[0].message.content or "").strip()
    if not description:
        raise VisionError("empty description from vision model")
    return description


def build_search_query(description: str, caption: str) -> str:
    caption = (caption or "").strip()
    if caption:
        return (
            f"A customer sent a photo. What I see in the photo: {description}\n"
            f"Customer's note with the photo: \"{caption}\"\n"
            f"Find matching or similar products in the catalog."
        )
    return (
        f"A customer sent a photo. What I see in the photo: {description}\n"
        f"Find matching or similar products in the catalog."
    )
