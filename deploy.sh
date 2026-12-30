#!/usr/bin/env bash
# Deploy the AB Lehenga House WhatsApp bridge to Cloud Run.
# This does not update or redeploy ablehenga-backend or shopify-whatsapp-bridge.
# Credentials for this service only:
#   lenehga-wa-bridge-phone-number-id, lenehga-wa-bridge-access-token,
#   lenehga-wa-bridge-verify-token, lenehga-wa-bridge-app-secret,
#   lenehga-wa-bridge-openai-api-key, lenehga-wa-bridge-sarvam-api-key,
#   lenehga-wa-bridge-dashboard-password, lenehga-wa-bridge-dashboard-session-secret
set -euo pipefail

PROJECT="${GCP_PROJECT:-keycaco}"
REGION="${GCP_REGION:-asia-south1}"
SERVICE="${SERVICE_NAME:-lenehga-whatsapp-bridge}"
AGENT_API_URL="${AGENT_API_URL:-https://ablehenga-backend-6s4otzr4ka-el.a.run.app}"
GRAPH_VERSION="${WHATSAPP_GRAPH_API_VERSION:-v25.0}"
MEDIA_BUCKET="${MEDIA_BUCKET:-keycaco-lenehga-wa-media}"
FIRESTORE_COLLECTION="${FIRESTORE_COLLECTION:-conversations_lenehga}"
PASSWORD_SECRET="lenehga-wa-bridge-dashboard-password"
SESSION_SECRET="lenehga-wa-bridge-dashboard-session-secret"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

ensure_secret() {
  local name="$1"
  local value="$2"
  if gcloud secrets describe "$name" --project "$PROJECT" >/dev/null 2>&1; then
    return 0
  fi
  printf '%s' "$value" | gcloud secrets create "$name" --project "$PROJECT" --data-file=-
}

GENERATED_PASSWORD=""
if ! gcloud secrets describe "$PASSWORD_SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  GENERATED_PASSWORD="$(openssl rand -base64 18 | tr -d '\n')"
  ensure_secret "$PASSWORD_SECRET" "$GENERATED_PASSWORD"
fi
if ! gcloud secrets describe "$SESSION_SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  ensure_secret "$SESSION_SECRET" "$(openssl rand -hex 32 | tr -d '\n')"
fi

if ! gcloud storage buckets describe "gs://${MEDIA_BUCKET}" --project "$PROJECT" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${MEDIA_BUCKET}" \
    --project "$PROJECT" \
    --location "$REGION" \
    --uniform-bucket-level-access
fi

gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/datastore.user" >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${MEDIA_BUCKET}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/storage.objectAdmin" >/dev/null

for SECRET in \
  lenehga-wa-bridge-phone-number-id \
  lenehga-wa-bridge-access-token \
  lenehga-wa-bridge-verify-token \
  lenehga-wa-bridge-app-secret \
  lenehga-wa-bridge-openai-api-key \
  lenehga-wa-bridge-sarvam-api-key \
  "$PASSWORD_SECRET" \
  "$SESSION_SECRET"
do
  gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROJECT" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
done

gcloud run deploy "$SERVICE" \
  --project "$PROJECT" \
  --region "$REGION" \
  --source . \
  --allow-unauthenticated \
  --timeout 300 \
  --min-instances 0 \
  --max-instances 1 \
  --cpu 1 \
  --memory 512Mi \
  --set-env-vars "AGENT_API_URL=${AGENT_API_URL},WHATSAPP_GRAPH_API_VERSION=${GRAPH_VERSION},AGENT_TIMEOUT_SECONDS=120,TRYON_TIMEOUT_SECONDS=180,CONVERSATION_LOGGING=1,CONVERSATION_STORE=firestore,FIRESTORE_COLLECTION=${FIRESTORE_COLLECTION},MEDIA_BUCKET=${MEDIA_BUCKET},GCP_PROJECT=${PROJECT},WEBHOOK_INLINE=1,VOICE_CONFIRM=1,SARVAM_SPEAKER=shubh_enhi_ads,OPENAI_VISION_MODEL=gpt-4o-mini,OPENAI_TEXT_MODEL=gpt-4o-mini" \
  --set-secrets "WHATSAPP_PHONE_NUMBER_ID=lenehga-wa-bridge-phone-number-id:latest,WHATSAPP_ACCESS_TOKEN=lenehga-wa-bridge-access-token:latest,WHATSAPP_VERIFY_TOKEN=lenehga-wa-bridge-verify-token:latest,META_APP_SECRET=lenehga-wa-bridge-app-secret:latest,OPENAI_API_KEY=lenehga-wa-bridge-openai-api-key:latest,SARVAM_API_KEY=lenehga-wa-bridge-sarvam-api-key:latest,DASHBOARD_PASSWORD=${PASSWORD_SECRET}:latest,DASHBOARD_SESSION_SECRET=${SESSION_SECRET}:latest"

URL="$(gcloud run services describe "$SERVICE" \
  --project "$PROJECT" \
  --region "$REGION" \
  --format='value(status.url)')"

echo "Service URL: ${URL}"
echo "Health:      ${URL}/health"
echo "Webhook URL: ${URL}/webhooks/whatsapp"
echo "Dashboard:   ${URL}/dashboard"
if [[ -n "$GENERATED_PASSWORD" ]]; then
  echo "Dashboard password (save this now): ${GENERATED_PASSWORD}"
else
  echo "Dashboard password: stored in Secret Manager ${PASSWORD_SECRET}"
fi
