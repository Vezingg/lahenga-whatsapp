"""Text-only romanized language layer.

Each WhatsApp text message is classified on its own. A chat can switch
between English, Hinglish, Gujlish, and other romanized Indian languages
without storing a session language.

Voice, photos, and try-on do not use this module.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from openai import AsyncOpenAI

from app import config

log = logging.getLogger("bridge.romanize")

# Devanagari, Bengali, Gurmukhi, Gujarati, Oriya, Tamil, Telugu, Kannada,
# Malayalam, and related Indic blocks. Native-script messages skip the
# romanized rewrite and keep the existing language instruction path.
_INDIC_SCRIPT_RE = re.compile(
    r"[\u0900-\u0D7F\u0D80-\u0DFF]"
)

_client: AsyncOpenAI | None = None


class RomanizeError(Exception):
    pass


@dataclass
class TextStyle:
    style: str  # english | romanized | native
    language: str


def romanize_enabled() -> bool:
    return bool(config.OPENAI_API_KEY)


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        if not config.OPENAI_API_KEY:
            raise RomanizeError("OPENAI_API_KEY is not configured")
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


def looks_like_native_script(text: str) -> bool:
    return bool(_INDIC_SCRIPT_RE.search(text or ""))


def _parse_json_object(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise RomanizeError("OpenAI did not return a JSON object")
    return data


async def _complete(system: str, user: str, *, json_mode: bool = False, max_tokens: int = 800) -> str:
    client = _get_client()
    kwargs: dict = {
        "model": config.OPENAI_TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    resp = await client.chat.completions.create(**kwargs)
    content = (resp.choices[0].message.content or "").strip()
    if not content:
        raise RomanizeError("empty OpenAI response")
    return content


async def detect_text_style(text: str) -> TextStyle:
    """Classify one customer text message. Does not use earlier turns."""
    if looks_like_native_script(text):
        return TextStyle(style="native", language="")

    raw = await _complete(
        (
            "Classify one WhatsApp shop message for an Indian clothing store. "
            "Judge only this message, not any earlier chat. "
            "Return JSON with keys style and language. "
            "style must be one of: english, romanized, native. "
            "english = ordinary English. "
            "romanized = an Indian language written in Latin/Roman letters, "
            "including Hinglish, Gujlish, Tanglish, and mixed Roman Hindi/"
            "Gujarati/etc. with English shopping words. "
            "native = the message is written in an Indic script such as "
            "Devanagari or Gujarati script. "
            "language = english, hindi, gujarati, marathi, tamil, telugu, "
            "kannada, malayalam, bengali, punjabi, odia, or the closest name. "
            "If style is english, language is english."
        ),
        text,
        json_mode=True,
        max_tokens=120,
    )
    data = _parse_json_object(raw)
    style = str(data.get("style") or "").strip().lower()
    language = str(data.get("language") or "").strip().lower()
    if style not in {"english", "romanized", "native"}:
        raise RomanizeError(f"unexpected style {style!r}")
    if style == "english":
        language = "english"
    elif not language:
        language = "hindi" if style == "romanized" else ""
    return TextStyle(style=style, language=language)


async def translate_to_english(text: str, language: str) -> str:
    """Turn a romanized customer query into English for catalog search."""
    translated = await _complete(
        (
            "Translate the shopper message into clear English for a clothing "
            "catalog search. Keep product names, colours, sizes, and prices. "
            "Return only the English translation, with no quotes or notes."
        ),
        f"Language hint: {language or 'romanized Indian language'}\n\nMessage:\n{text}",
        max_tokens=400,
    )
    return translated


async def rewrite_reply_romanized(reply_text: str, customer_text: str, language: str) -> str:
    """Rewrite an English agent reply into the customer's romanized language."""
    rewritten = await _complete(
        (
            "Rewrite the store reply so it matches the customer's language "
            "and writing. The customer wrote in a romanized Indian language "
            "(Latin letters), for example Hinglish or Gujlish. "
            "Write the reply in that same language using Roman/Latin script "
            "only. Do not use Devanagari or any other native script. "
            "Keep product names, prices, sizes, URLs, and numbers unchanged. "
            "Keep the same facts and offers. Do not add new products or "
            "claim anything the original reply did not say. "
            "Return only the rewritten reply."
        ),
        (
            f"Customer language: {language or 'romanized Indian language'}\n\n"
            f"Customer message:\n{customer_text}\n\n"
            f"Store reply to rewrite:\n{reply_text}"
        ),
        max_tokens=1200,
    )
    if looks_like_native_script(rewritten):
        raise RomanizeError("rewrite used native script instead of Roman letters")
    return rewritten
