#!/usr/bin/env bash
# Build /etc/autohub/prod.env and /etc/autohub/migrate.env from Secret Manager (run on the VM).
# Needs: gcloud, and the VM service account with roles/secretmanager.secretAccessor.
# Secrets expected: autohub-db-app-password, autohub-db-owner-password, autohub-secret-key,
# autohub-gemini-api-key, autohub-serpapi-key. Non-secret values come from the template.
set -euo pipefail

: "${APP_DOMAIN:?}" "${API_DOMAIN:?}" "${CLOUD_SQL_CONNECTION_NAME:?}" "${DB_NAME:=autohub}"
umask 077
install -d -m 700 /etc/autohub

secret() { gcloud secrets versions access latest --secret="$1"; }
# Passwords are placed in URLs: percent-encode them.
enc() { python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.stdin.read().strip(),safe=""))'; }

app_pw=$(secret autohub-db-app-password | enc)
owner_pw=$(secret autohub-db-owner-password | enc)

cat > /etc/autohub/prod.env <<ENV
ENVIRONMENT=production
APP_DOMAIN=${APP_DOMAIN}
API_DOMAIN=${API_DOMAIN}
CLOUD_SQL_CONNECTION_NAME=${CLOUD_SQL_CONNECTION_NAME}
CORS_ORIGINS=https://${APP_DOMAIN}
DATABASE_URL=postgresql+psycopg2://autohub_app:${app_pw}@cloud-sql-proxy:5432/${DB_NAME}
SECRET_KEY=$(secret autohub-secret-key)
GEMINI_API_KEY=$(secret autohub-gemini-api-key)
SERPAPI_KEY=$(secret autohub-serpapi-key)
GEMINI_USE_VERTEXAI=${GEMINI_USE_VERTEXAI:-false}
ENV

# Schema-owner credentials only for the one-shot migrate service.
cat > /etc/autohub/migrate.env <<ENV
ENVIRONMENT=production
CORS_ORIGINS=https://${APP_DOMAIN}
DATABASE_URL=postgresql+psycopg2://autohub_app:${app_pw}@cloud-sql-proxy:5432/${DB_NAME}
MIGRATION_DATABASE_URL=postgresql+psycopg2://autohub_owner:${owner_pw}@cloud-sql-proxy:5432/${DB_NAME}
SECRET_KEY=$(secret autohub-secret-key)
ENV
echo "wrote /etc/autohub/prod.env and migrate.env (mode 600)"
