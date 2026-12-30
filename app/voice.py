"""Sarvam voice pipeline: speech-to-text, translation, text-to-speech, and
the in-memory Yes/No confirmation store for voice notes.

Auth on every Sarvam call is the header `api-subscription-key` (not a
bearer token). Base URL has no /v1 prefix. All of this lives in the bridge;
the agent never receives audio and never calls Sarvam, per
CONNECTING_WHATSAPP.md.
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass

import httpx

from app import config

log = logging.getLogger("bridge.voice")

NOT_SUPPORTED_TEXT = (
    "Please send a text message or a photo. Voice notes and other files "
    "aren't supported on this number yet."
)


class VoiceError(Exception):
    def __init__(self, customer_message: str):
        super().__init__(customer_message)
        self.customer_message = customer_message


@dataclass
class Transcript:
    text: str
    language_code: str | None


@dataclass
class PendingVoice:
    phone: str
    agent_query: str
    display_text: str
    language_code: str | None
    translation_failed: bool
    created_at: float


class PendingVoiceStore:
    """Holds one prepared transcript per phone, for the Yes/No prompt.

    In-memory and per-instance only, matching the doc: a newer voice note
    from the same phone replaces the older one, and entries older than
    VOICE_PROMPT_TTL_SECONDS are treated as expired.
    """

    def __init__(self) -> None:
        self._store: dict[str, PendingVoice] = {}

    def put(
        self,
        phone: str,
        agent_query: str,
        display_text: str,
        language_code: str | None,
        translation_failed: bool,
    ) -> None:
        self._store[phone] = PendingVoice(
            phone=phone,
            agent_query=agent_query,
            display_text=display_text,
            language_code=language_code,
            translation_failed=translation_failed,
            created_at=time.time(),
        )

    def pop_if_fresh(self, phone: str) -> PendingVoice | None:
        entry = self._store.pop(phone, None)
        if entry is None:
            return None
        if time.time() - entry.created_at > config.VOICE_PROMPT_TTL_SECONDS:
            return None
        return entry


pending_voice_store = PendingVoiceStore()


def voice_enabled() -> bool:
    return bool(config.SARVAM_API_KEY)


def _headers() -> dict[str, str]:
    return {"api-subscription-key": config.SARVAM_API_KEY}


async def speech_to_text(audio_bytes: bytes, mime_type: str) -> Transcript:
    """POST /speech-to-text with Saaras. No language field is sent."""
    clean_mime = mime_type.split(";")[0].strip() or "audio/ogg"
    ext = {
        "audio/ogg": "ogg",
        "audio/opus": "opus",
        "audio/mpeg": "mp3",
        "audio/mp4": "m4a",
        "audio/amr": "amr",
    }.get(clean_mime, "ogg")

    async with httpx.AsyncClient(base_url=config.SARVAM_BASE_URL, timeout=60) as client:
        files = {"file": (f"voice.{ext}", audio_bytes, clean_mime)}
        # Sarvam.md: Saaras v3, mode transcribe. Language is auto-detected,
        # so language_code is omitted.
        data = {"model": "saaras:v3", "mode": "transcribe"}
        resp = await client.post("/speech-to-text", headers=_headers(), data=data, files=files)
        if resp.status_code >= 400:
            log.warning("sarvam stt failed status=%s body=%s", resp.status_code, resp.text[:500])
            raise VoiceError("I couldn't hear that. Please try again.")
        payload = resp.json()

    transcript = (payload.get("transcript") or "").strip()
    language_code = payload.get("language_code")
    if not transcript:
        raise VoiceError("I couldn't hear that. Please try again.")
    return Transcript(text=transcript, language_code=language_code)


def _chunk(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind(". ", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut + 1].strip())
        remaining = remaining[cut + 1:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def translate_to_english(text: str, source_language_code: str) -> str:
    if source_language_code == "en-IN":
        return text
    return await _translate(text, source_language_code, "en-IN")


async def translate_from_english(text: str, target_language_code: str) -> str:
    if target_language_code == "en-IN":
        return text
    return await _translate(text, "en-IN", target_language_code)


async def _translate(text: str, source_code: str, target_code: str) -> str:
    chunks = _chunk(text, config.MAX_TRANSLATE_CHARS)
    out_parts: list[str] = []
    async with httpx.AsyncClient(base_url=config.SARVAM_BASE_URL, timeout=30) as client:
        for chunk in chunks:
            resp = await client.post(
                "/translate",
                headers={**_headers(), "Content-Type": "application/json"},
                json={
                    "input": chunk,
                    "source_language_code": source_code,
                    "target_language_code": target_code,
                    "model": "mayura:v1",
                    "numerals_format": "native",
                    "mode": "code-mixed",
                },
            )
            if resp.status_code >= 400:
                log.warning("sarvam translate failed status=%s body=%s", resp.status_code, resp.text[:500])
                raise VoiceError("translation_failed")
            payload = resp.json()
            out_parts.append(payload.get("translated_text", chunk))
    return " ".join(out_parts)


_MARKDOWN_RE = re.compile(r"[*_`#~]|\[(.*?)\]\((.*?)\)")
_URL_RE = re.compile(r"https?://\S+")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)


def clean_for_speech(text: str) -> str:
    text = _URL_RE.sub("", text)
    text = _EMOJI_RE.sub("", text)
    text = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", text)
    text = _MARKDOWN_RE.sub("", text)
    text = re.sub(r"\n{2,}", ". ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


async def text_to_speech_mp3(text: str, language_code: str) -> bytes:
    """POST /text-to-speech/stream with Bulbul v4 Flash.

    language_code is the customer's language from speech-to-text. The stream
    returns raw MP3 bytes. Chunks are concatenated for sequential playback.
    """
    chunks = _chunk(text, config.MAX_TTS_CHARS)
    audio_parts: list[bytes] = []
    async with httpx.AsyncClient(base_url=config.SARVAM_BASE_URL, timeout=60) as client:
        for chunk in chunks:
            resp = await client.post(
                "/text-to-speech/stream",
                headers={**_headers(), "Content-Type": "application/json"},
                json={
                    "text": chunk,
                    "language_code": language_code,
                    "speaker": config.SARVAM_SPEAKER,
                    "model": "bulbul:v4-flash",
                    "pace": 1,
                    "speech_sample_rate": 24000,
                    "output_audio_codec": "mp3",
                },
            )
            if resp.status_code >= 400:
                log.warning("sarvam tts failed status=%s body=%s", resp.status_code, resp.text[:500])
                raise VoiceError("speech_synthesis_failed")
            if not resp.content:
                raise VoiceError("speech_synthesis_failed")
            audio_parts.append(resp.content)
    if not audio_parts:
        raise VoiceError("speech_synthesis_failed")
    return b"".join(audio_parts)


def mp3_to_ogg_opus(mp3_bytes: bytes) -> bytes:
    """Convert MP3 bytes to OGG/Opus bytes using ffmpeg (must be in PATH /
    container image)."""
    with tempfile.NamedTemporaryFile(suffix=".mp3") as in_file, \
            tempfile.NamedTemporaryFile(suffix=".ogg") as out_file:
        in_file.write(mp3_bytes)
        in_file.flush()
        result = subprocess.run(
            [
                "ffmpeg", "-y", "-i", in_file.name,
                "-c:a", "libopus", "-b:a", "32k", "-ar", "16000", "-ac", "1",
                out_file.name,
            ],
            capture_output=True,
            timeout=60,
        )
        if result.returncode != 0:
            log.warning("ffmpeg failed: %s", result.stderr.decode(errors="replace")[:500])
            raise VoiceError("speech_synthesis_failed")
        out_file.seek(0)
        return out_file.read()


async def mp3_to_ogg_opus_async(mp3_bytes: bytes) -> bytes:
    return await asyncio.to_thread(mp3_to_ogg_opus, mp3_bytes)
