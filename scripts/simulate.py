#!/usr/bin/env python3
"""Send a correctly-signed test webhook payload to a running bridge.

Does not touch Graph or the agent credentials beyond what's in .env; it
only signs the body the way Meta would, so the bridge's signature check
passes locally.

Usage:
    python scripts/simulate.py text "hi, looking for a red lehenga"
    python scripts/simulate.py image /path/to/photo.jpg "the red one please"
    python scripts/simulate.py audio /path/to/voice.ogg
    python scripts/simulate.py button photo_search
    python scripts/simulate.py button photo_tryon
    python scripts/simulate.py button tryon:0

Requires the bridge to be reachable at BRIDGE_URL (default
http://localhost:8080) and real Graph media/tokens to actually fetch media
and send replies -- this script only fabricates the inbound webhook, the
bridge still calls the real Graph API and the real agent.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time

import httpx
from dotenv import load_dotenv

load_dotenv()

BRIDGE_URL = os.getenv("BRIDGE_URL", "http://localhost:8080")
APP_SECRET = os.getenv("META_APP_SECRET", "")
PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
TEST_FROM = os.getenv("SIMULATE_FROM", "919999999999")


def sign(body: bytes) -> str:
    digest = hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def envelope(message: dict) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "0",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": PHONE_NUMBER_ID,
                            },
                            "contacts": [{"profile": {"name": "Tester"}, "wa_id": TEST_FROM}],
                            "messages": [message],
                        },
                        "field": "messages",
                    }
                ],
            }
        ],
    }


def send(payload: dict) -> None:
    body = json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": sign(body),
    }
    resp = httpx.post(f"{BRIDGE_URL}/webhooks/whatsapp", content=body, headers=headers, timeout=30)
    print(resp.status_code, resp.text)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1

    kind = sys.argv[1]
    msg_id = f"wamid.SIMULATED.{int(time.time() * 1000)}"

    if kind == "text":
        text = sys.argv[2] if len(sys.argv) > 2 else "hi"
        message = {
            "from": TEST_FROM,
            "id": msg_id,
            "timestamp": str(int(time.time())),
            "type": "text",
            "text": {"body": text},
        }
    elif kind == "image":
        # Requires a real media_id uploaded via Graph; this script cannot
        # fabricate one. Pass a media_id you already have, or exercise the
        # image path through an actual WhatsApp message.
        media_id = sys.argv[2] if len(sys.argv) > 2 else ""
        caption = sys.argv[3] if len(sys.argv) > 3 else ""
        if not media_id:
            print("Pass a real Graph media_id as the second argument.")
            return 1
        message = {
            "from": TEST_FROM,
            "id": msg_id,
            "timestamp": str(int(time.time())),
            "type": "image",
            "image": {"id": media_id, "mime_type": "image/jpeg", "caption": caption},
        }
    elif kind == "audio":
        media_id = sys.argv[2] if len(sys.argv) > 2 else ""
        if not media_id:
            print("Pass a real Graph media_id as the second argument.")
            return 1
        message = {
            "from": TEST_FROM,
            "id": msg_id,
            "timestamp": str(int(time.time())),
            "type": "audio",
            "audio": {"id": media_id, "mime_type": "audio/ogg; codecs=opus"},
        }
    elif kind == "button":
        button_id = sys.argv[2] if len(sys.argv) > 2 else ""
        if not button_id:
            print("Pass a button id as the second argument, e.g. photo_search, photo_tryon, tryon:0, tryon:h:handle")
            return 1
        titles = {
            "voice_confirm_yes": "Yes",
            "voice_confirm_no": "No",
            "photo_search": "Search pieces",
            "photo_tryon": "Use for try-on",
        }
        title = titles.get(button_id, "Try on" if button_id.startswith("tryon:") else button_id[:20])
        message = {
            "from": TEST_FROM,
            "id": msg_id,
            "timestamp": str(int(time.time())),
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": button_id, "title": title},
            },
            "context": {"id": sys.argv[3]} if len(sys.argv) > 3 else {},
        }
    elif kind == "bad-signature":
        payload = envelope({
            "from": TEST_FROM,
            "id": msg_id,
            "timestamp": str(int(time.time())),
            "type": "text",
            "text": {"body": "should be rejected"},
        })
        body = json.dumps(payload).encode()
        resp = httpx.post(
            f"{BRIDGE_URL}/webhooks/whatsapp",
            content=body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=deadbeef"},
            timeout=30,
        )
        print(resp.status_code, resp.text)
        return 0
    else:
        print(f"Unknown kind: {kind}")
        return 1

    send(envelope(message))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
