
## v0.330 security defaults

- API host binding defaults to `127.0.0.1:8088`; override with `GT_API_BIND_ADDRESS` only when required.
- Session cookies default to `Secure`; use HTTPS. For deliberate plain-HTTP local testing only, set `SESSION_COOKIE_SECURE=false`.
- `PROJECT_DOWNLOAD_ENABLED=false` by default. The image-based deployment does **not** bind-mount the host repository or `.env` into the API container. Enabling admin-only project downloads additionally requires a separate sanitized read-only `/project` mount; without one the endpoint returns 503. See `docs/security-deployment.md`.
- Do not publish port 8088 directly to the Internet. Prefer an HTTPS reverse proxy and firewall rules.

# Deploying GrowTent Backend with prebuilt images

This deployment mode pulls a prebuilt API image from GHCR instead of building the API on the target host. It is intended for Raspberry Pi / ARM systems as well as x86 servers.

## Security model

Only the API is published to the host by default:

- API/UI: `127.0.0.1:8088:8080` by default

The following services stay internal to the Docker Compose network:

- PostgreSQL: `db:5432`, no host port
- go2rtc: `go2rtc:1984` / `go2rtc:8554`, no host port

The Compose files do not ship usable default database credentials. You must provide a deployment-specific `.env` file before starting the stack.

**Proxy setup (v0.414+):** Uvicorn is started with `--no-proxy-headers`. The application accepts `X-Forwarded-For` for login throttling only when the **immediate source IP** belongs to `GT_TRUSTED_PROXY_CIDRS` in `.env`. Leave it empty unless you know the exact source IP/CIDR of your Traefik instance. Do not trust `0.0.0.0/0`, the whole Docker subnet, or arbitrary forwarded headers. This setting is optional for startup; without it, logins are limited per account and immediate TCP peer (which may be Traefik). Confirm real client distinction in your network before assuming per-client rate limiting. The API and go2rtc must still not be published directly to the Internet.

**v0.415 browser and container hardening:** The API now sends an enforced script-hash CSP and other browser-security headers; HSTS is opt-in (`GT_HSTS_MAX_AGE=0` by default), since HTTP-only LAN deployments remain supported. For publicly HTTPS-only CanopyOps, set HSTS on the actual Traefik HTTPS router. API Compose adds capability dropping, `no-new-privileges`, read-only rootfs, and a writable /tmp tmpfs while preserving the bind-mounted `/data` and current user identity. After updating, use `docker compose ... config --quiet`, inspect the API logs for read-only filesystem problems, and test login/2FA, camera fullscreen/HDR and ESP/Shelly. See `docs/security-deployment.md` for details, remaining project-mount risk and an optional nonroot rollout.

## Required `.env` file

Create a `.env` file from the template:

```bash
cp .env.example .env
```

Edit `.env` and replace every `REPLACE_WITH_*` value. Use long random secrets. Do not reuse the examples in production.

Generate example values:

```bash
openssl rand -base64 36
openssl rand -base64 48
```

From v0.413, **also set `GT_DATA_ENCRYPTION_KEY` before upgrading**. It must be a unique Fernet key generated once (see `README.md`, **Environment and secrets**). An existing database will be migrated at API startup; keep a pre-migration database snapshot and an offline copy of the new key. Do not downgrade with encrypted rows.

Required variables:

```text
POSTGRES_DB=...
POSTGRES_USER=...
POSTGRES_PASSWORD=...
DATABASE_URL=postgresql://<db-user>:<url-encoded-db-password>@db:5432/<db-name>
INSTALL_API_TOKEN=<long-random-first-run-token>
GT_DATA_ENCRYPTION_KEY=<fernet-key>
```

Important: if the database password contains special characters, URL-encode it in `DATABASE_URL`.

## Image tags

The image-based Compose file defaults to the moving `latest` API image:

```text
ghcr.io/syschelle/growtent-backend-api:latest
```

For deterministic deployments, pin a version **once its GHCR image has been published**, for example:

```text
ghcr.io/syschelle/growtent-backend-api:v0.415
```

go2rtc is pinned in the Compose files as an immutable reference instead of `latest`:

```text
alexxit/go2rtc:1.9.14@sha256:f0579db234b4f9e8630493777dbf8581630d5d942d27b884ac9186f3d688e7bf
```

Override `GO2RTC_IMAGE` only deliberately for controlled upgrades.

## Server deployment

Use the current release image explicitly:

```bash
GT_API_IMAGE=ghcr.io/syschelle/growtent-backend-api:v0.415 docker compose -f docker-compose.images.yml pull
GT_API_IMAGE=ghcr.io/syschelle/growtent-backend-api:v0.415 docker compose -f docker-compose.images.yml up -d --force-recreate --remove-orphans
```

Or use the image configured in `.env` / Compose:

```bash
docker compose -f docker-compose.images.yml pull
docker compose -f docker-compose.images.yml up -d --force-recreate --remove-orphans
```

If GHCR is private, log in on the server first:

```bash
echo "$CR_PAT" | docker login ghcr.io -u syschelle --password-stdin
```

The token needs `read:packages`.

## First browser access

On a fresh database volume, open the initial install page first:

```text

> **v0.330:** direct `http://<server-ip>:8088` access requires an explicit non-loopback `GT_API_BIND_ADDRESS`. Plain HTTP sessions also require `SESSION_COOKIE_SECURE=false`; HTTPS via reverse proxy is recommended.

http://<server-ip>:8088/install
```

Create the first admin username and password there. The install form asks for the first-run install token from `.env` (`INSTALL_API_TOKEN`). After this step, `/install` and `/api/install` are no longer available and normal access continues through `/auth/login`, `/app`, and `/setup`.

Admin passwords, guest passwords, and 2FA recovery codes are stored as Argon2id hashes. Legacy password hash formats are intentionally not accepted or migrated; use `manage_auth.py set-admin` to reset access after upgrading an older database.

## Verify

```bash
docker compose -f docker-compose.images.yml ps
docker port gt_api
docker port gt_go2rtc
docker port gt_db
curl -i http://127.0.0.1:8088/health
ss -tulpn | grep -E ':8088|:1984|:8554|:5432' || true
```

Expected:

- `gt_api` shows `8080/tcp -> 127.0.0.1:8088` with the secure default bind
- `gt_go2rtc` prints no published ports
- `gt_db` prints no published ports
- `/health` returns HTTP 200
- with the secure default, `8088` listens only on host loopback

## If go2rtc ports are still visible

Docker does not remove port mappings from an already-created container. Recreate the stack:

```bash
docker compose -f docker-compose.images.yml down --remove-orphans
docker rm -f gt_go2rtc gt_api gt_db 2>/dev/null || true
GT_API_IMAGE=ghcr.io/syschelle/growtent-backend-api:v0.356 docker compose -f docker-compose.images.yml up -d --force-recreate --remove-orphans
```

Then verify again with `docker port` and `ss`.

## Optional API DNS override

Leave the deployment command unchanged to use Docker's normal DNS resolution.
If the API container cannot resolve external names, set `GT_DNS_SERVER` in the
local `.env` to a reachable DNS server and include the optional override for
all subsequent Compose commands:

```bash
docker compose -f docker-compose.images.yml -f docker-compose.dns.yml pull api
docker compose -f docker-compose.images.yml -f docker-compose.dns.yml up -d --no-deps --force-recreate api
```

The override also works with `docker-compose.yml` for local builds. Internal
Docker service-name resolution remains available. Do not commit the local `.env`.
