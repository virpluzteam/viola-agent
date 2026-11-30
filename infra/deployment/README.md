# Deployment (Docker Compose)

## Google Cloud VM

Deployment configuration and scripts live in this directory. Dockerfiles stay
with their owning services to preserve the existing build contexts.

Target: `eco-green-group`, `dev-egg`, zone `asia-east2-c`, user `virpluz`.
The existing VM checkout is `/home/virpluz/egg`.

Install Docker Engine, Buildx and the Compose plugin from Docker's official
Debian/Ubuntu repository (run locally):

```bash
gcloud compute ssh --project=eco-green-group --zone=asia-east2-c virpluz@dev-egg \
  --command='bash -s' < infra/deployment/install_docker.sh
```

The installer uses non-interactive sudo and enables Docker at boot. Reconnect
SSH afterwards for docker-group membership, which grants root-equivalent access.
It does not remove existing conflicting Docker packages or prompt for passwords.

Before the first deployment, configure the VM checkout:

1. Ensure `origin` is the same repository as your local checkout, on the same
  branch, with non-interactive Git read access (for example, a read-only SSH
  deploy key). The script never clones, switches branches, resets, or stashes.
2. On the VM, copy `infra/deployment/.env.example` to `infra/deployment/.env`,
  set permissions to `600`, and replace placeholder secrets. Keep Docker service
  URLs from the example, not `localhost` URLs from your local development env.
  Set stable `JWT_PRIVATE_KEY`/`JWT_PUBLIC_KEY` values to keep signing keys across
  container recreation. Configure LLM, Twilio, and service-to-service keys.
3. For HTTP testing, set `NGINX_SITE_TEMPLATE=../nginx/nginx.http.conf`,
   set `DOMAIN` to the VM's public DNS name or IP and set
  `FRONTEND_PUBLIC_URL` and `BACKEND_URL` to `http://<host>`. For production,
  configure TLS as described below; HTTP does not protect credentials.
4. For GCS, provision a credential JSON in `infra/config/` on the VM and set
  `GCS_CREDENTIALS_FILE=/config/<filename>.json`. Alternatively, explicitly set
  `GCS_CREDENTIALS_FILE=` to use the attached VM service account through ADC;
  it needs the appropriate IAM permissions and access scopes. Do not commit
  secrets, copy local credentials automatically, or bake them into images.
5. Configure Google Cloud firewall rules to allow the intended clients to reach
  TCP 80 (HTTP) and/or 443 (TLS). No firewall rules are changed by these scripts.
  Databases, backend APIs, and the agent API are not publicly published.

From the local repository:

```bash
bash infra/deployment/push_deploy.sh --check
bash infra/deployment/push_deploy.sh "Deploy application updates"
```

Both commands first check the VM checkout, branch, environment-file presence,
Docker access, Compose, and non-interactive Git read access before any local
commit or push. The target branch must already exist on `origin` and on the VM.
`--check` stops after these read-only checks; it does not validate application
settings, certificates, image builds, or runtime health.

The deployment command then shows Git status and asks before staging **all non-ignored changes** with
`git add -A`, committing (when there are staged changes), and pushing the current
branch to `origin`. It reconnects to the VM, rechecks for dirty or mismatched
branches, pulls with `--ff-only`, verifies the exact pushed commit, builds all
images, and starts the entire stack with `--wait`. The VM environment file is
preserved and its permissions set to `600`; the local environment is never copied.
Uploaded files in `infra/certs/` and `infra/config/` do not count as untracked
checkout changes, even if the VM has older ignore rules. Tracked secrets in these
directories or `infra/deployment/.env` are rejected on either machine; local
ignore rules must protect these paths before staging.

Review changes for secrets
before confirming. Use `--yes` only when unattended staging of all changes is
intended. A deployment failure does not undo the local commit or push, and the
script does not perform an automatic rollback.

Optional local overrides: `GCP_PROJECT`, `GCP_ZONE`, `GCP_SSH_TARGET`,
`VM_REPO_DIR`. The defaults target the VM above. `deploy_full.sh` also accepts
`COMPOSE_BUILD_PARALLEL_LIMIT` (default `1`) and `DEPLOY_WAIT_TIMEOUT` (default
`300` seconds) in its environment. Builds run serially because this VM has 4 GB
RAM; heavy builds or the full workload may require a larger VM or administrator-
configured swap. Existing Mongo, Redis, and agent named volumes are retained.

If deployment fails, inspect status and logs on the VM:

```bash
cd /home/virpluz/egg/infra/deployment
docker compose ps
docker compose logs --tail=100
```

## Manual Deployment

Run Compose commands from **`infra/deployment/`** (Compose automatically loads
`docker-compose.yml` and `.env` there):

```bash
cp infra/deployment/.env.example infra/deployment/.env
# Edit secrets, DOMAIN, MongoDB URI, Twilio, LLM keys
cd infra/deployment
docker compose up -d --build --wait

# Or, from the repo root, build serially and wait for health:
# bash infra/deployment/deploy_full.sh
```

Stop the full stack from `infra/deployment/`:

```bash
docker compose down
```

After changing **`.env`** or nginx upstreams, recreate nginx:

```bash
docker compose up -d --force-recreate nginx
```

## Toolchain

- Docker Engine **23+** with BuildKit (`export DOCKER_BUILDKIT=1`)
- Docker Compose **v2.20+** or newer (named build contexts and health-wait options)

Standalone business image (from repo root):

```bash
docker build --build-context contracts=./platform-contracts \
  --build-context redis_runtime=./packages/redis \
  -t business-service:local services/business-service/
```

If build fails with `failed to load named context contracts`, upgrade Docker/Compose or pass `--build-context` as above. Core service images also need `--build-context redis_runtime=./packages/redis` when building outside Compose.

## Image naming (future CI)

```text
ghcr.io/<org>/<repo>/identity-service:<gitsha>
ghcr.io/<org>/<repo>/business-service:<gitsha>
ghcr.io/<org>/<repo>/notification-service:<gitsha>
ghcr.io/<org>/<repo>/web:<gitsha>
```

Local verification uses `*:local` tags.

## Platform contracts in containers

`platform-contracts/` is **baked into the business image** at build time (`PLATFORM_CONTRACTS_DIR=/app/platform-contracts`). A future K8s phase may mount a ConfigMap at the same env var. WhatsApp **template catalog** lives in `platform-contracts/whatsapp_templates.yaml`; Twilio **ContentSid map** stays in `services/notification-service/templates/content_sid_map.json`.

## Architecture

| Service | Internal port | Host port | Notes |
|---------|---------------|-----------|-------|
| `mongo` | 27017 | — | Local MongoDB (override `MONGODB_URI` for Atlas) |
| `redis` | 6379 | 127.0.0.1:6380 | Sessions, rate limits, locks, cache. AOF + `noeviction`. Loopback only. |
| `identity-service` | 8001 | 127.0.0.1:8001 | JWT auth, JWKS |
| `business-service` | 8010 | 127.0.0.1:8010 | hr, org, media, notification, project_management, salary |
| `notification-service` | 8005 | — | Twilio WhatsApp adapter (S2S) |
| `web` | 3000 | — | Next.js ops portal (proxies `/auth`, `/api`, etc.) |
| `nginx` | 80, 8080, 443 | public | Edge proxy → web; `/webhook` → viola webhook |
| `viola-agent` | 8900 | 127.0.0.1:8900 | Viola API |
| `viola-twilio-webhook` | 8800 | 127.0.0.1:8800 | Twilio ingress |

Browser traffic hits **nginx** → **web** (Next.js rewrites to backends). Twilio webhook bypasses Next.js at `/webhook`.

Service images build from `services/<name>/` or `web/`; the agent and webhook use repo-root build context. All services are defined in [`docker-compose.yml`](docker-compose.yml).

## Checks

| Check | Command / URL |
|-------|---------------|
| Identity (loopback) | `curl -sf http://127.0.0.1:8001/api/health` |
| Business (loopback) | `curl -sf http://127.0.0.1:8010/api/health` |
| Portal via nginx | `curl -I http://$DOMAIN:8080/` |
| Edge health | `curl -sf http://$DOMAIN:8080/health` |
| Identity Swagger | `http://127.0.0.1:8001/docs` |
| Business Swagger | `http://127.0.0.1:8010/docs` |
| Viola serve | `curl -sf http://127.0.0.1:8900/health` |
| Twilio webhook (local) | `curl -sf http://127.0.0.1:8800/health` |
| Twilio webhook (public GET) | `curl -sfk https://$DOMAIN/webhook` |
| Twilio webhook (POST) | `curl -sfk -X POST https://$DOMAIN/webhook -d 'From=whatsapp:+10000000000&Body=test'` → `202` |
| Layout guard | `python scripts/check_layout.py` |

## `.env` notes

- **`REDIS_URL`** — Host-run services use local Redis, for example `redis://localhost:6379/0` with Homebrew Redis on macOS. Compose overrides service containers to `redis://redis:6379/0`.
- **`SESSION_ENFORCEMENT_MODE`** — Default `strict` (Redis down or missing `sid` session → 401). Rollback: `permissive`. Logout is immediate at identity; business GET may lag 5–10s when sid-positive cache is on.

- **`DOMAIN`** — nginx `server_name`. Recreate nginx after changes.
- **`MONGODB_URI`** — defaults to `mongodb://mongo:27017` when unset in compose. Set Atlas URI in `.env` to use external MongoDB (local `mongo` container will still start but can be removed).
- **`IDENTITY_SERVICE_INTERNAL_URL` / `BUSINESS_SERVICE_INTERNAL_URL` / `NOTIFICATION_SERVICE_INTERNAL_URL`** — Docker DNS names baked into the **web** image at build time (Next.js rewrites). After changing these, rebuild web from `infra/deployment/`: `docker compose up -d --build web`.
- **`NOTIFICATION_SERVICE_TOKEN`** (business) must match **`SERVICE_TOKEN_NOTIFICATION`** (notification-service).
- **`NGINX_SITE_TEMPLATE`** — `../nginx/nginx.tls.conf` (default, HTTPS) or `../nginx/nginx.http.conf` (HTTP testing, no certs). Path is relative to this directory (`infra/deployment/`). Existing `.env` values override the default.
- **`BUSINESS_SERVICE_INTERNAL_URL`** — Docker-internal URL for Viola MCP tools (`http://business-service:8010`).
- **`BILLING_SERVICE_URL` / `SERVICE_TOKEN_BILLING`** — Viola posts each chat turn's LLM tokens to the company billing-service (`POST /api/v1/billing/usage`) against the sender's identity user id (unregistered WhatsApp clients: `whatsapp:<mobile>`). Fail-open: errors are logged as `billing POST /usage failed` and the chat reply is unaffected. Billing must already have the tenant (`TENANT_INSTANCE_ID`) and a provider key assigned to it (`OPENROUTER_API_KEY_ID`), and allow `MODEL_PROVIDER_DEFAULT` in its `ENABLED_USAGE_PROVIDERS`.
- **`WHATSAPP_WEBHOOK_URL`** for Twilio Console: `https://<DOMAIN>/webhook` (not `:8800`).

## TLS certs

For HTTPS, set `NGINX_SITE_TEMPLATE=../nginx/nginx.tls.conf` and put certs in:

- `infra/certs/fullchain.pem`
- `infra/certs/virpluz.key`

Compose mounts `infra/certs/` read-only at `/etc/nginx/certs`. Set `DOMAIN` to
the certificate's hostname and use HTTPS for `FRONTEND_PUBLIC_URL` and
`BACKEND_URL`. Both `infra/certs/` and `infra/config/` are excluded from Git
and the repo-root Docker build context; provision their contents on the VM
separately. Certificate rotation requires reloading or recreating nginx.

## GCS storage

Keep the local service account JSON under `infra/config/`, which is gitignored. For host-run services on macOS, set `GCS_CREDENTIALS_FILE` to the repo-relative path, for example:

```env
GCS_CREDENTIALS_FILE=infra/config/projectbao-virpluz-ecogreengroup.json
```

When `MEDIA_BACKEND=gcs`, business-service resolves that repo-relative path locally. Compose mounts `infra/config/` read-only at `/config` for both identity and business. `GCS_CREDENTIALS_FILE` controls the container's `GCS_CREDENTIALS_FILE`, defaulting to `/config/projectbao-virpluz-ecogreengroup.json`. After rotating a service-account key, upload the replacement JSON and update `GCS_CREDENTIALS_FILE` if its filename changes. Explicitly set it empty for VM service-account ADC. A JSON file is not needed for fake storage backends.

When `IDENTITY_AVATAR_BACKEND=gcs`, identity-service uses the same credential configuration. Reuse `GCS_BUCKET` for identity avatars. Nginx limits avatar upload bodies to **2 MB** on `/auth/me/avatar`, `/identity/users/*/avatar`, and `/identity/company/avatar` (see [`../nginx/nginx.proxy-locations.conf`](../nginx/nginx.proxy-locations.conf)); the global 256 MB limit remains for business media.

## Nginx and the agent

`/webhook` uses runtime Docker DNS resolution so nginx can start before the webhook is healthy. Requests return **502** until `viola-twilio-webhook` is available.

## Local dev compose (unchanged)

Per-service compose files remain for local development:

- `services/business-service/deployment/docker-compose.yml` — mongo + business only
- `infra/caddy/docker-compose.yml` — Caddy local gateway (backends on host)

`infra/deployment/` is the VM production compose entry. Nginx configs live in [`../nginx/`](../nginx/); Redis config in [`../redis/redis.conf`](../redis/redis.conf).
