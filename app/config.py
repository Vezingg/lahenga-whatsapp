"""Environment configuration for the AB Lehenga House WhatsApp bridge.

Cloud Run does not read .env; the existing process environment always wins
over a value loaded from .env. Locally, .env fills in whatever the shell has
not already set.
"""
from __future__ import annotations

import os

from dotenv import load_dotenv

# override=False: anything already in os.environ (e.g. set by a deploy
# platform) is kept as-is. Only missing keys are filled from .env.
load_dotenv(override=False)


def _bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# --- WhatsApp Cloud API -----------------------------------------------------
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
META_APP_SECRET = os.getenv("META_APP_SECRET", "")
WHATSAPP_GRAPH_API_VERSION = os.getenv("WHATSAPP_GRAPH_API_VERSION", "v25.0")
GRAPH_BASE_URL = f"https://graph.facebook.com/{WHATSAPP_GRAPH_API_VERSION}"

META_WABA_ID = os.getenv("META_WABA_ID", "")
META_APP_ID = os.getenv("META_APP_ID", "")

# --- Product agent -----------------------------------------------------------
AGENT_API_URL = os.getenv("AGENT_API_URL", "").rstrip("/")
AGENT_TIMEOUT_SECONDS = _int("AGENT_TIMEOUT_SECONDS", 120)
# Try-on generation can take longer than a normal chat turn. Cloud Run's
# request timeout is 300s, so keep this under that with a little headroom.
TRYON_TIMEOUT_SECONDS = _int("TRYON_TIMEOUT_SECONDS", 180)

# --- OpenAI (photo search + text-only romanized replies) --------------------
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "gpt-4o-mini")
OPENAI_TEXT_MODEL = os.getenv("OPENAI_TEXT_MODEL", "gpt-4o-mini")

# --- Sarvam (voice notes), optional ------------------------------------------
SARVAM_API_KEY = os.getenv("SARVAM_API_KEY", "")
SARVAM_SPEAKER = os.getenv("SARVAM_SPEAKER", "shubh_enhi_ads")
VOICE_CONFIRM = _bool("VOICE_CONFIRM", "1")
SARVAM_BASE_URL = "https://api.sarvam.ai"

# Codes Bulbul (TTS) can speak. Saaras can transcribe more languages than this
# (e.g. as-IN), those fall back to a text reply.
BULBUL_SPEAKABLE_CODES = {
    "bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN",
    "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN",
}

# --- Webhook behaviour --------------------------------------------------------
# 1: process the turn inside the webhook request, as CONNECTING_WHATSAPP.md
#    describes (required on Cloud Run, which can freeze the CPU after the
#    response is sent). 0: ack 200 immediately and run the turn in a
#    background task (used for the local run behind a tunnel).
WEBHOOK_INLINE = _bool("WEBHOOK_INLINE", "0")

CONVERSATION_LOGGING = _bool("CONVERSATION_LOGGING", "1")
FIRESTORE_COLLECTION = os.getenv("FIRESTORE_COLLECTION", "conversations_lenehga").strip() or "conversations_lenehga"
MEDIA_BUCKET = os.getenv("MEDIA_BUCKET", "").strip()
MEDIA_LOCAL_DIR = os.getenv("MEDIA_LOCAL_DIR", "data/media").strip() or "data/media"
GCP_PROJECT = os.getenv("GCP_PROJECT", os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
DASHBOARD_SESSION_SECRET = os.getenv("DASHBOARD_SESSION_SECRET", "").strip()
# memory | firestore | auto. auto uses Firestore when the client can start.
CONVERSATION_STORE = os.getenv("CONVERSATION_STORE", "auto").strip().lower() or "auto"

PORT = _int("PORT", 8080)

# --- Limits --------------------------------------------------------------
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_BYTES = 16 * 1024 * 1024
MAX_WHATSAPP_TEXT_CHARS = 4096
MAX_PRODUCT_IMAGES = 12
MAX_TTS_CHARS = 2400
MAX_TRANSLATE_CHARS = 900
VOICE_PROMPT_TTL_SECONDS = 15 * 60
TRYON_STATE_TTL_SECONDS = 15 * 60

ACCEPTED_IMAGE_MIME_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}


def normalize_image_mime(mime_type: str) -> str:
    mime = (mime_type or "").split(";")[0].strip().lower()
    if mime == "image/jpg":
        return "image/jpeg"
    return mime


def startup_summary() -> str:
    missing = [
        name
        for name, val in (
            ("WHATSAPP_PHONE_NUMBER_ID", WHATSAPP_PHONE_NUMBER_ID),
            ("WHATSAPP_ACCESS_TOKEN", WHATSAPP_ACCESS_TOKEN),
            ("WHATSAPP_VERIFY_TOKEN", WHATSAPP_VERIFY_TOKEN),
            ("META_APP_SECRET", META_APP_SECRET),
            ("AGENT_API_URL", AGENT_API_URL),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")

    voice = "on" if SARVAM_API_KEY else "off"
    romanize = "on" if OPENAI_API_KEY else "off (text replies stay as the agent wrote them)"
    dashboard = "on" if DASHBOARD_PASSWORD else "closed (DASHBOARD_PASSWORD missing)"
    logging_state = "on" if CONVERSATION_LOGGING else "off"
    return (
        f"bridge ready agent={AGENT_API_URL} voice={voice} "
        f"romanize={romanize} dashboard={dashboard} logging={logging_state}"
    )
