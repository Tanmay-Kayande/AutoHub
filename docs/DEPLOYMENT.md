# Deploying AutoHub to Google Cloud

Target: one Compute Engine VM (Docker Compose + Caddy for HTTPS) and Cloud SQL for PostgreSQL. One API instance on purpose: rate limits and anonymous assistant quotas live in process memory (KI-06), so a second instance or worker would double them.

```
Internet -> Caddy (80/443, auto TLS) -> frontend (Next.js)   -> api (private network)
                                     -> api (FastAPI, 1 worker)
worker (scheduler only)  -> Playwright + Gemini + SerpApi
api, worker -> cloud-sql-proxy -> Cloud SQL (private IP, pgvector + pg_trgm)
volume /data: downloaded brochures (content-addressed, re-fetchable)
```

## Approximate cost (verify in the GCP pricing calculator before committing)

| Item | Rough monthly cost |
|---|---|
| VM e2-medium (2 vCPU, 4 GB), 30 GB disk | about ₹2,500 |
| Cloud SQL PostgreSQL, 1 vCPU / 3.75 GB, 10 GB SSD, backups | about ₹4,500 |
| Egress, Secret Manager, logging | under ₹500 |
| **Total** | **about ₹7,500 a month, so ₹30,000 lasts about 4 months** |

Gemini and SerpApi usage is billed separately from this. Set a budget alert on the project (Billing, Budgets) at 50 / 90 / 100 % of the credit, and keep `PIPELINE_MAX_EXTRACTIONS_PER_RUN` and `ASSISTANT_ANONYMOUS_QUESTIONS` low until you've seen real traffic. Check when your credit expires.

## 0. Before anything else: rotate credentials

The keys in your local `.env` were never committed, but they have lived on a development machine. Create **new** Gemini and SerpApi keys for production, revoke nothing until production works, then revoke the old ones. Use a new `SECRET_KEY` (`python -c "import secrets; print(secrets.token_urlsafe(48))"`) and new database passwords. Changing `SECRET_KEY` signs everyone out.

## 1. Project, network, database

```bash
gcloud config set project PROJECT_ID
gcloud services enable compute.googleapis.com sqladmin.googleapis.com secretmanager.googleapis.com servicenetworking.googleapis.com

# Private services access so Cloud SQL gets a private IP in the default VPC
gcloud compute addresses create google-managed-services-default --global --purpose=VPC_PEERING --prefix-length=16 --network=default
gcloud services vpc-peerings connect --service=servicenetworking.googleapis.com --ranges=google-managed-services-default --network=default

gcloud sql instances create autohub-db --database-version=POSTGRES_17 --region=REGION \
  --tier=db-custom-1-3840 --storage-size=10 --storage-auto-increase \
  --network=default --no-assign-ip --availability-type=zonal \
  --backup-start-time=21:00 --enable-point-in-time-recovery --retained-backups-count=7
gcloud sql databases create autohub --instance=autohub-db
gcloud sql users create autohub_owner --instance=autohub-db --password="$(openssl rand -base64 24)"   # schema owner, migrations only
```

Confirm in the console that the instance's database version supports the `vector` extension (Cloud SQL supports pgvector on PostgreSQL 15 and later). `pg_trgm` is a standard extension. The migrations create both, which needs a role with `cloudsqlsuperuser` (users made with `gcloud sql users create` get it).

Store every secret in Secret Manager under these names: `autohub-db-owner-password`, `autohub-db-app-password`, `autohub-secret-key`, `autohub-gemini-api-key`, `autohub-serpapi-key`.

```bash
printf '%s' "VALUE" | gcloud secrets create autohub-secret-key --data-file=-
```

## 2. VM

```bash
gcloud iam service-accounts create autohub-vm
SA=autohub-vm@PROJECT_ID.iam.gserviceaccount.com
gcloud projects add-iam-policy-binding PROJECT_ID --member=serviceAccount:$SA --role=roles/cloudsql.client
gcloud projects add-iam-policy-binding PROJECT_ID --member=serviceAccount:$SA --role=roles/secretmanager.secretAccessor
gcloud projects add-iam-policy-binding PROJECT_ID --member=serviceAccount:$SA --role=roles/logging.logWriter

gcloud compute instances create autohub --zone=ZONE --machine-type=e2-medium \
  --service-account=$SA --scopes=cloud-platform \
  --image-family=debian-12 --image-project=debian-cloud --boot-disk-size=30GB --tags=http-server,https-server
gcloud compute firewall-rules create autohub-web --allow=tcp:80,tcp:443 --target-tags=http-server,https-server
```

Reserve a static external IP, and point two DNS A records at it (`APP_DOMAIN`, `API_DOMAIN`). No domain yet: `<ip-with-dashes>.sslip.io` and `api.<ip-with-dashes>.sslip.io` resolve without buying one, and Caddy gets certificates for them. Don't open port 22 to the world; use `gcloud compute ssh --tunnel-through-iap`.

On the VM: install Docker (the official `get.docker.com` convenience script or the docs' apt repo) and the Compose plugin, then clone this repository.

## 3. First release

```bash
export APP_DOMAIN=... API_DOMAIN=... CLOUD_SQL_CONNECTION_NAME=PROJECT:REGION:autohub-db
sudo -E deploy/gcp/render-env.sh          # writes /etc/autohub/prod.env and migrate.env, mode 600
C="docker compose --env-file /etc/autohub/prod.env -f deploy/gcp/docker-compose.prod.yml"

$C up -d cloud-sql-proxy
$C --profile migrate run --rm migrate      # schema owner applies Alembic migrations
```

Create the app role (row access only) as the schema owner, with the password already stored in Secret Manager:

```bash
$C --profile migrate run --rm -e AUTOHUB_APP_DB_PASSWORD="$(gcloud secrets versions access latest --secret=autohub-db-app-password)" \
   migrate python -m tools.provision_app_role
```

Load the catalogue. Your data is in your local database, so take a `pg_dump` of the catalogue tables and restore it into Cloud SQL (as `autohub_owner`), or run the pipeline and pay for extraction again. Dump and restore is far cheaper. Then:

```bash
$C up -d --build
curl -fsS https://$API_DOMAIN/ready        # database ok, migrations ok
```

Create the first admin with `tools.make_admin` inside the `api` container (`$C exec api python -m tools.make_admin ...`).

## 4. Every later release

```bash
git pull
$C build
$C --profile migrate run --rm migrate      # before the new code serves traffic
$C up -d
```

Migrations must stay backward compatible for one release (add, don't drop or rename), because `api` runs old code between the migrate and `up`. Rollback means redeploying the previous commit; a migration that changed or dropped data is **not** reversible by that, so take an on-demand backup first (`gcloud sql backups create --instance=autohub-db`).

## What `ENVIRONMENT=production` changes

- `/docs`, `/redoc` and `/openapi.json` return 404.
- The API refuses to start unless `CORS_ORIGINS` lists only `https://` origins that aren't localhost.
- `/health` is liveness (the process is up and the database answers). `/ready` also needs the schema at this build's Alembic head and is what an uptime check should call.

## Monitoring (do before you tell anyone the URL)

1. **Uptime check** on `https://API_DOMAIN/ready` with an email alert (Cloud Monitoring).
2. **Budget alerts** on the project, plus Gemini quota/usage alerts in the Google AI Studio or Vertex console, plus the SerpApi dashboard.
3. **Logs**: container logs go to the Docker journal. Install the Ops Agent for logs and host metrics (`curl -sSO https://dl.google.com/cloudagents/add-google-cloud-ops-agent-repo.sh && sudo bash add-google-cloud-ops-agent-repo.sh --also-install`).
4. **Cloud SQL**: confirm automated backups and point-in-time recovery are on, and do one restore into a scratch instance before relying on them.
5. **Error tracking** (Sentry or similar) is not wired in; that needs a dependency decision.

## Known limits

- The anonymous assistant spends money per question. `ASSISTANT_ANONYMOUS_QUESTIONS` and the per-IP rate limit cap it, but a distributed abuser can still run up Gemini costs, so keep the budget alert.
- The admin "run pipeline" action runs inside the `api` process, which is why the backend image carries Chromium and mounts `/data`.
- Tata brochure ingestion is blocked by an expired site certificate (KI-01); it doesn't affect serving.
- Rate limits reset when `api` restarts.
- Not yet exercised end to end: image builds, the compose stack, Cloud SQL extensions and the migration against Cloud SQL. Do a dry run on a scratch project first.
