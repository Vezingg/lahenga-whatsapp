#!/usr/bin/env bash
# Rotate the WhatsApp access token for lenehga-whatsapp-bridge.
#
# Usage:
#   ./scripts/update_whatsapp_token.sh 'EAAG...'
#
# What it does:
#   1. Checks the token can see phone number 1443279182212773
#   2. Adds a new Secret Manager version
#   3. Rolls Cloud Run so the new token is live
set -euo pipefail

TOKEN="${1:-}"
if [[ -z "$TOKEN" ]]; then
  echo "Usage: $0 'NEW_WHATSAPP_ACCESS_TOKEN'"
  exit 1
fi

PROJECT="${GCP_PROJECT:-keycaco}"
REGION="${GCP_REGION:-asia-south1}"
SERVICE="${SERVICE_NAME:-lenehga-whatsapp-bridge}"
SECRET="lenehga-wa-bridge-access-token"
PHONE_NUMBER_ID="${WHATSAPP_PHONE_NUMBER_ID:-1443279182212773}"

echo "Checking token against phone number ${PHONE_NUMBER_ID} ..."
HTTP_CODE="$(curl -sS -o /tmp/wa_token_check.json -w '%{http_code}' \
  "https://graph.facebook.com/v25.0/${PHONE_NUMBER_ID}?fields=id,display_phone_number,status&access_token=${TOKEN}")"
if [[ "$HTTP_CODE" != "200" ]]; then
  echo "Token check failed with HTTP ${HTTP_CODE}:"
  cat /tmp/wa_token_check.json
  echo
  exit 1
fi
echo "Token can see the test number."

printf '%s' "$TOKEN" | gcloud secrets versions add "$SECRET" \
  --project "$PROJECT" \
  --data-file=-

gcloud run services update "$SERVICE" \
  --project "$PROJECT" \
  --region "$REGION" \
  --update-secrets "WHATSAPP_ACCESS_TOKEN=${SECRET}:latest"

echo "Done. New token is live on ${SERVICE}."
