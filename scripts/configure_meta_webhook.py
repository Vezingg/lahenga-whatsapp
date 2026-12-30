#!/usr/bin/env python3
"""Point the Meta app's webhook at this bridge and subscribe the WABA.

Usage:
    python scripts/configure_meta_webhook.py https://<service-url>/webhooks/whatsapp <WABA_ID>

Reads from .env in the repo root (not committed):
    META_APP_ID               the Meta app id (App settings -> Basic)
    WHATSAPP_ACCESS_TOKEN     a token with whatsapp_business_management
    WHATSAPP_VERIFY_TOKEN     must match what the bridge checks on GET
    WHATSAPP_GRAPH_API_VERSION  defaults to v25.0

It prints ids and HTTP statuses only, never the token.
"""
from __future__ import annotations

import sys

import httpx
from dotenv import load_dotenv

load_dotenv()

import os  # noqa: E402

GRAPH_VERSION = os.getenv("WHATSAPP_GRAPH_API_VERSION", "v25.0")
BASE_URL = f"https://graph.facebook.com/{GRAPH_VERSION}"


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 1

    callback_url = sys.argv[1]
    waba_id = sys.argv[2]

    app_id = os.getenv("META_APP_ID")
    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN")
    verify_token = os.getenv("WHATSAPP_VERIFY_TOKEN")

    missing = [n for n, v in (
        ("META_APP_ID", app_id),
        ("WHATSAPP_ACCESS_TOKEN", access_token),
        ("WHATSAPP_VERIFY_TOKEN", verify_token),
    ) if not v]
    if missing:
        print(f"Missing in .env: {', '.join(missing)}")
        return 1

    headers = {"Authorization": f"Bearer {access_token}"}

    print(f"Setting app webhook for app_id={app_id} ...")
    resp = httpx.post(
        f"{BASE_URL}/{app_id}/subscriptions",
        headers=headers,
        data={
            "object": "whatsapp_business_account",
            "callback_url": callback_url,
            "verify_token": verify_token,
            "fields": "messages",
        },
        timeout=30,
    )
    print("app webhook subscription status:", resp.status_code, resp.json() if resp.content else "")

    print(f"Subscribing WABA waba_id={waba_id} to the app ...")
    resp2 = httpx.post(
        f"{BASE_URL}/{waba_id}/subscribed_apps",
        headers=headers,
        timeout=30,
    )
    print("waba subscription status:", resp2.status_code, resp2.json() if resp2.content else "")

    print("Done. Verify in the Meta console that the webhook shows as verified and messages is subscribed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
